"""Reproducible fixed file snapshots. No Git mutation, remote, or Issue fetch."""
import hashlib
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from shared.contracts import IssueInfo

from environment.checkout import Checkout

REPOSITORY = "issue-agent-examples/exploration"
URL = "https://github.com/" + REPOSITORY
ISSUE_URL = URL + "/issues/6"
PAGINATION = Path(__file__).resolve().parents[2] / "cases" / "pagination" / "repo"


def issue(title="", body=""):
    return IssueInfo(REPOSITORY, 6, title, body, ISSUE_URL)


def pagination():
    return {name: (PAGINATION / name).read_bytes().replace(b"\r\n", b"\n")
            for name in ("catalog_client.py", "catalog_service.py", "check_pagination.py")}


def oid(kind, data):
    return hashlib.sha1(kind + b" " + str(len(data)).encode() + b"\0" + data,
                        usedforsecurity=False).digest()


def tree(directory):
    entries = []
    for name, data in directory.items():
        if type(data) is dict:
            entries.append((name + "/", b"40000", tree(data)))
        else:
            entries.append((name, b"100644", oid(b"blob", data)))
    return oid(b"tree", b"".join(mode + b" " + name.rstrip("/").encode() + b"\0" + digest
                                 for name, mode, digest in sorted(entries)))


class Snapshot:
    """Compute canonical Git object IDs in memory. Emulate transport only.

    The controlled filesystem contains a detached HEAD identity marker, no
    Git database or remotes. Existing checkout validation, leases, registration,
    container reads and physical cleanup are real.
    """
    def __init__(self, files):
        self.files = {name: data.encode() if type(data) is str else data for name, data in files.items()}
        root, records = {}, []
        for name, data in sorted(self.files.items()):
            folder = root
            *parts, leaf = name.split("/")
            if any(not part or part in (".", "..", ".git") or ":" in part or "\\" in part
                   for part in [*parts, leaf]):
                raise ValueError("Unsafe fixture path")
            for part in parts:
                folder = folder.setdefault(part, {})
            folder[leaf] = data
            records.append(f"100644 blob {oid(b'blob', data).hex()}\t{name}\0")
        self.manifest = "".join(records)
        self.manifest_hash = hashlib.sha256(self.manifest.encode()).hexdigest()
        self.tree = tree(root).hex()
        author = "B Fixture <fixture@example.test> 1797465600 +0000"
        self.commit = (f"tree {self.tree}\nauthor {author}\ncommitter {author}\n\n"
                       "Controlled read-only fixture\n").encode()
        self.sha = oid(b"commit", self.commit).hex()

    @contextmanager
    def transport(self, repository=URL):
        def step(checkout, stage, args, timeout):
            checkout.stage = stage
            if checkout.row["repo_url"] != repository:
                raise AssertionError("Unapproved fixture URL")
            if stage == "remote":
                return f"ref: refs/heads/fixture\tHEAD\n{self.sha}\tHEAD"
            if stage == "clone":
                checkout.row = checkout.storage.begin_clone(checkout.row, 1)
                (checkout.repo / ".git").mkdir()
                return ""
            if stage == "object":
                return "commit"
            if stage == "checkout":
                if checkout.expected != self.sha:
                    raise AssertionError("Unexpected snapshot")
                (checkout.repo / ".git" / "HEAD").write_bytes((self.sha + "\n").encode())
                for name, data in self.files.items():
                    path = checkout.repo / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as stream:
                        stream.write(data)
                return ""
            if stage == "verify":
                return self.sha
            if stage == "manifest":
                return self.manifest
            if stage == "status":
                return f"# branch.oid {self.sha}\n# branch.head (detached)\n"
            raise AssertionError("Unexpected checkout stage")
        with patch.object(Checkout, "_run", step):
            yield

    def prepare(self, manager, task):
        with self.transport():
            result = manager.prepare_workspace(task, URL, self.sha)
        assert result.commit_id == self.sha
        return Path(result.workspace_path)
