"""Trusted input construction. Files under the temporary remote are only data here."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "cases/pagination/repo"
FILES = ("check_pagination.py", "catalog_client.py", "catalog_service.py")
REPO = "https://github.com/phase1-local/controlled"
ISSUE = REPO + "/issues/1"
PAGE = "pagination_repro"
METHODS = ["check_pagination.CatalogPaginationTests.test_" + p + "_page"
           for p in ("first", "second")]
MARK = "PR5_SYNTHETIC_VALUE_71642"


def digest(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def pagination(kind):
    sources = {name: (SOURCE / name).read_bytes() for name in FILES}
    if kind in ("fixed", "wrong"):
        old = b'"page_size": page_size'
        assert sources[FILES[1]].count(old) == 1
        sources[FILES[1]] = sources[FILES[1]].replace(old, b'"limit": page_size')
    if kind == "wrong":
        old = b"start = (page - 1) * limit"
        assert sources[FILES[2]].count(old) == 1
        sources[FILES[2]] = sources[FILES[2]].replace(old, b"start = 0")
    return sources


def module(body):
    return ("import unittest\nimport time\nimport os\nimport sys\n\n"
            "class Probe(unittest.TestCase):\n" + body + "\n").encode()


SLEEP = """        if os.fork() == 0:
            time.sleep(45)
            os._exit(0)
        time.sleep(45)"""
FIRST = """    def test_a(self):
        self.assertEqual(13, 17, "first difference")

    def test_b(self):
"""
EXTRA = {
    "stable": module("    def test_ok(self):\n        self.assertEqual(3 + 5, 8)"),
    "zero": module("""    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("class unavailable")

    def test_zero(self):
        self.fail("unreachable")"""),
    "timeout": module('    def test_wait(self):\n        print("AssertionError", flush=True)\n' + SLEEP),
    "error": module("    def test_exit(self):\n        os._exit(23)"),
    "after_error": module(FIRST + "        os._exit(23)"),
    "after_timeout": module(FIRST + SLEEP),
    "upstream": module(f"""    def test_long(self):
        print("Authorization: Bearer {MARK}")
        print("v" * 1100000)
        self.fail("important difference 13 != 17")"""),
}


def volume(count):
    return {"test_volume.py": module(f"""    def test_volume(self):
        print("字" * {count // 2})
        print("t" * {count - count // 2}, file=sys.stderr)""")}


class Remote:
    """A new remote under a private directory. Never use an ambient Git index."""

    def __init__(self, private):
        self.home = Path(private).resolve(strict=True)
        self.repo = self.home / "remote"
        self.repo.mkdir()
        self.binary = shutil.which("git.exe" if os.name == "nt" else "git")
        if not self.binary:
            raise RuntimeError("git unavailable")
        self.env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
        self.env.update(
            HOME=str(self.home), USERPROFILE=str(self.home), XDG_CONFIG_HOME=str(self.home),
            TEMP=str(self.home), TMP=str(self.home), TMPDIR=str(self.home),
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file", GIT_NO_REPLACE_OBJECTS="1",
            GIT_CEILING_DIRECTORIES=str(self.home), GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
            GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
        )
        self.git("init", "--template=", "-b", "acceptance")
        self.versions = {}
        self.hashes = {}
        # Separate small trees keep discovery of unrelated groups out of the timed path.
        self.commit("empty", {"empty.py": b"VALUE = 1\n"})
        for kind in ("broken", "fixed", "wrong"):
            self.commit(kind, pagination(kind))
        self.commit("controls", {f"test_{k}.py": v for k, v in EXTRA.items()})
        self.move("broken")

    def git(self, *args):
        if self.repo.resolve(strict=True) != self.home / "remote":
            raise RuntimeError("unsafe remote")
        cmd = [self.binary, "-c", "user.name=Phase One", "-c", "user.email=fixture@example.test",
               "-c", "core.autocrlf=false", "-c", f"core.hooksPath={os.devnull}",
               "-c", "gc.auto=0", "-c", "credential.helper=", *args]
        result = subprocess.run(cmd, cwd=self.repo, env=self.env, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=10, check=False)
        if result.returncode:
            raise RuntimeError("fixture Git operation failed")
        return result.stdout.decode("utf-8", "replace").strip()

    def commit(self, label, sources):
        # Build the private index from scratch, without removing files from the checkout.
        self.git("read-tree", "--empty")
        for name, data in sources.items():
            path = self.repo / name
            if path.parent != self.repo or path.is_symlink() or not name.endswith(".py"):
                raise ValueError("invalid fixture name")
            path.write_bytes(data)
        self.git("add", "--", *sources)
        from tests.local_objects import snapshot
        snapshot(self.repo,self.git,label)
        sha = self.git("rev-parse", "--verify", "HEAD")
        self.versions[label] = sha
        self.hashes[sha] = {name: digest(data) for name, data in sources.items()}
        # Retain pins as advertised objects even after moving the default branch.
        self.git("update-ref", "refs/heads/sample-" + label, sha)
        return sha

    def move(self, label):
        self.git("update-ref", "refs/heads/acceptance", self.versions[label])
        return self.git("rev-parse", "HEAD")


@contextmanager
def local_remote(parent):
    with tempfile.TemporaryDirectory(dir=parent, prefix="pr5-") as private:
        yield Remote(private)
