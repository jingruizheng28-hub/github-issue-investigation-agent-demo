"""Resolve HEAD once, acquire the pinned object, and independently verify checkout."""

import math
import os
import re
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Row
from types import MappingProxyType

from .diagnostics import Failure, describe, event
from .process import run_process
from .storage import CapacityExceeded, Storage, _identity, _linked, _plain_file

_SHA = re.compile(r"[0-9a-fA-F]{40}")


def file_stamp(info: os.stat_result) -> tuple[int, ...]:
    """Host metadata only. The reader verifies the actual blob inside Docker."""
    created = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, created


@dataclass(frozen=True)
class VerifiedTree:
    blobs: MappingProxyType
    directories: MappingProxyType
    stamps: MappingProxyType
    head: tuple[int, ...]
    preparation_started: float


class Deadline:
    def __init__(self, seconds: float, clock: Callable[[], float],
                 usable: Callable[[], float] | None):
        self.clock = clock
        self.start = clock()
        self.end = self.start + seconds
        self.usable = usable

    def remaining(self, step_end: float | None = None) -> float:
        now = self.clock()
        if self.usable:
            # Runtime has already deducted its finalization reserve.
            left = self.usable()
            if type(left) not in (int, float) or not math.isfinite(left) or left < 0:
                raise Failure("WORKSPACE_TIMEOUT", "invalid task time")
            self.end = min(self.end, now + left)
            now = self.clock()
        limit = self.end if step_end is None else min(step_end, self.end)
        if limit <= now:
            reason = "preparation time exhausted" if now >= self.end else "Git step timed out"
            raise Failure("WORKSPACE_TIMEOUT", reason)
        return limit - now

    def elapsed_ms(self) -> int:
        return int((self.clock() - self.start) * 1000)


def parse_head(output: bytes) -> tuple[str, str]:
    try:
        lines = output.decode("utf-8").splitlines()
    except UnicodeError:
        raise Failure("VERSION_ERROR", "invalid HEAD encoding") from None
    refs = [line.removeprefix("ref: refs/heads/")[:-5] for line in lines
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD")]
    shas = [line[:-5] for line in lines if line.endswith("\tHEAD") and _SHA.fullmatch(line[:-5])]
    if (len(refs) != 1 or len(shas) != 1 or not refs[0] or "\ufffd" in refs[0]
            or re.search(r"[\x00-\x20\x7f~^:?*\\\[]|\.\.|@\{|//", refs[0])
            or refs[0].endswith(("/", ".")) or refs[0].startswith(("/", "-"))
            or any(p.startswith(".") or p.endswith(".lock") for p in refs[0].split("/"))):
        raise Failure("VERSION_ERROR", "missing or ambiguous default branch and HEAD")
    return refs[0], shas[0].lower()


class _FetchRestricted(Failure):
    """Only an explicit shallow/unadvertised object policy permits a full clone."""


def _error(stage: str, stderr: bytes, status: int) -> Failure:
    # Match facts rather than trying to redact arbitrary server output.
    message = stderr.lower()
    http = re.search(rb"\b(?:http(?:/\d(?:\.\d)?)?|error:|status:?)\s+(401|403|404)\b",
                     message)

    def matches(*terms):
        return any(term in message for term in terms)

    if matches(b"no space left", b"disk full", b"not enough space", b"disk quota exceeded"):
        code, reason = "RESOURCE_ERROR", "no space left on device"
    elif matches(b"cannot spawn", b"cannot fork", b"unable to fork", b"failed to start",
                 b"cannot run ", b"cannot exec ", b"ntcreatedirectoryobject"):
        code, reason = "GIT_ERROR", "Git helper failed to start"
    elif matches(b"connection reset", b"connection was reset", b"early eof",
                 b"temporary failure in name resolution", b"connection timed out",
                 b"could not resolve host", b"failed to connect", b"remote end hung up"):
        code, reason = "NETWORK_ERROR", "temporary network failure"
        if b"reset" in message:
            reason = "connection reset"
    elif http or matches(b"repository not found", b"authentication failed",
                         b"could not read username", b"repository access",
                         b"permission denied (publickey)"):
        code, reason = "REPOSITORY_ERROR", "repository inaccessible"
        if http:
            reason += " (HTTP " + http[1].decode() + ")"
        if b"repository not found" in message:
            reason += " (server reported repository not found)"
    elif stage == "fetch" and matches(
        b"does not allow request for unadvertised object", b"unadvertised object not allowed",
        b"shallow capabilities are not supported", b"shallow update not allowed",
    ):
        return _FetchRestricted("VERSION_ERROR", "targeted fetch restricted", exit_code=status)
    elif matches(b"not our ref", b"couldn't find remote ref", b"reference is not a tree",
                 b"not a valid object", b"bad object"):
        code, reason = "VERSION_ERROR", "target object unavailable"
    elif matches(b"permission denied", b"access is denied", b"being used by another process"):
        code, reason = "FILESYSTEM_ERROR", "access denied or file in use"
    else:
        code, reason = "GIT_ERROR", "unknown Git failure"
    return Failure(code, reason, exit_code=status)


def _environment(directory: Path, protocol: str) -> dict[str, str]:
    # Do not inherit GIT_*, proxies, tokens, credential helpers or a private home.
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PATH") if key in os.environ}
    env.update(
        HOME=str(directory), USERPROFILE=str(directory), XDG_CONFIG_HOME=str(directory),
        TMPDIR=str(directory), TEMP=str(directory), TMP=str(directory), LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL=protocol, GIT_LFS_SKIP_SMUDGE="1",
        GIT_CEILING_DIRECTORIES=str(directory.parent), GIT_NO_REPLACE_OBJECTS="1",
    )
    return env


class Checkout:
    def __init__(self, row: Row, storage: Storage, deadline: Deadline,
                 sleep: Callable[[float], None] = time.sleep):
        self.row = row
        self.storage = storage
        self.deadline = deadline
        self.sleep = sleep
        self.repo = storage.check(row)
        self.url, self.protocol = self._origin(row["repo_url"])
        self.retries = 0
        self.fallbacks = 0
        self.discard_error = None
        self.stage = "capacity"
        self.branch = self.expected = self.actual = None
        self.size = self.total = None
        self.tree: VerifiedTree | None = None

    @staticmethod
    def _origin(url: str) -> tuple[str, str]:
        return url, "https"

    def facts(self) -> dict:
        return dict(
            retries=self.retries, fallbacks=self.fallbacks,
            expected=self.expected, actual=self.actual, size_bytes=self.size,
            total_bytes=self.total, elapsed_ms=self.deadline.elapsed_ms(),
            remaining_ms=max(0, int((self.deadline.end - self.deadline.clock()) * 1000)),
        )

    def sample(self, step_end: float | None = None) -> None:
        try:
            self.size, self.total = self.storage.capacity(
                self.repo.parent, lambda: self.deadline.remaining(step_end)
            )
        except CapacityExceeded as exc:
            self.size, self.total = exc.size, exc.total
            raise

    def _run(self, stage: str, args: list[str], timeout: float) -> str:
        self.stage = stage
        self.deadline.remaining()
        self.storage.check(self.row)
        if stage in ("clone", "full_clone"):
            self.row = self.storage.begin_clone(self.row, min(1, self.deadline.remaining()))
        self.sample()
        limit = min(timeout, self.deadline.remaining())
        start = self.deadline.clock()
        cwd = self.repo.parent if stage in ("remote", "clone", "full_clone") else self.repo
        result = None
        failure = None
        try:
            git = shutil.which("git.exe" if os.name == "nt" else "git")
            if not git:
                raise Failure("GIT_ERROR", "Git executable unavailable")
            command = [
                git, "-c", "credential.helper=", "-c", f"core.hooksPath={os.devnull}",
                "-c", "core.symlinks=false", "-c", "http.followRedirects=false",
                "-c", "submodule.recurse=false", "-c", "gc.auto=0", *args,
            ]
            result = run_process(
                command, cwd, _environment(self.repo.parent, self.protocol),
                lambda: self.deadline.remaining(start + limit), lambda: self.sample(start + limit),
            )
            self.deadline.remaining(start + limit)
            self.sample()
            self.deadline.remaining()
            if result.returncode:
                if (stage == "object" and
                        b"could not get object info" in result.stderr.lower()):
                    return "missing"
                raise _error(stage, result.stderr, result.returncode)
            if stage == "manifest":
                try:
                    return result.stdout.decode("utf-8")
                except UnicodeDecodeError:
                    raise Failure("VERSION_ERROR", "unsupported Git path encoding") from None
            if stage == "status":
                return result.stdout.decode("utf-8", "replace")
            return result.stdout.decode("utf-8", "replace").strip()
        except Failure as exc:
            failure = exc
            raise
        finally:
            event(self.row["task_id"], stage, failure, **self.facts(),
                  exit_code=result.returncode if result else None,
                  step_ms=int((self.deadline.clock() - start) * 1000),
                  limit_ms=int(limit * 1000))

    def _discard(self, original: Failure) -> None:
        try:
            self.row = self.storage.discard_clone(self.row)
        except Exception as exc:
            self.discard_error = describe(exc)
            event(self.row["task_id"], "discard_clone", self.discard_error)
            raise original from exc

    def _transfer(self, stage: str, args: list[str], timeout: float) -> str:
        try:
            return self._run(stage, args, timeout)
        except Failure as exc:
            if exc.code != "NETWORK_ERROR" or self.retries or self.deadline.remaining() <= 1:
                raise
            original = exc
        self.stage = "retry_wait"
        event(self.row["task_id"], self.stage, wait_ms=1000, **self.facts())
        self.sleep(1)
        self.deadline.remaining()
        if stage == "clone":
            self.stage = stage
            self._discard(original)
        self.retries += 1
        return self._run(stage, args, timeout)

    def _verify_files(self, listing: str) -> tuple[str, ...]:
        # ls-tree -z preserves leading/trailing spaces, tabs and newlines.
        # Compare literal relative names, never Windows Path equality or exists().
        expected = set()
        files = []
        blobs, directories, stamps = {}, {}, {}
        if listing and not listing.endswith("\0"):
            raise Failure("VERSION_ERROR", "incomplete Git manifest")
        for record in listing.split("\0")[:-1]:
            self.deadline.remaining()
            header, _, name = record.partition("\t")
            if (not re.fullmatch(r"100(?:644|755) blob [0-9a-f]{40}", header)
                    or any(p in ("", ".", "..") for p in name.split("/"))
                    or name in expected):
                raise Failure("VERSION_ERROR", "unsupported or duplicate Git entry")
            expected.add(name)
            files.append(name)
            blobs[name] = header[-40:]
            parent = name.rpartition("/")[0]
            while parent and parent + "/" not in expected:
                expected.add(parent + "/")
                parent = parent.rpartition("/")[0]

        pending = [(self.repo, "")]
        while pending:
            directory, prefix = pending.pop()
            directories[prefix] = _identity(directory)
            with os.scandir(directory) as entries:
                for entry in entries:
                    self.deadline.remaining()
                    if not prefix and entry.name == ".git":
                        continue
                    info = entry.stat(follow_symlinks=False)
                    path = prefix + entry.name
                    if _linked(info):
                        raise Failure("VERSION_ERROR", "link in checked out files")
                    if stat.S_ISDIR(info.st_mode):
                        path += "/"
                        pending.append((Path(entry.path), path))
                    elif not stat.S_ISREG(info.st_mode):
                        raise Failure("VERSION_ERROR", "unsupported filesystem entry")
                    if path not in expected:
                        raise Failure("VERSION_ERROR", "unexpected or mis-cased checkout path")
                    if path in blobs:
                        # DirEntry.stat on Windows can omit the file index.
                        stamps[path] = file_stamp(Path(entry.path).lstat())
                    expected.remove(path)
        if expected:
            raise Failure("VERSION_ERROR", "missing checkout paths")
        directories[".git/"] = _identity(self.repo / ".git")
        self.tree = VerifiedTree(MappingProxyType(blobs), MappingProxyType(directories),
                                 MappingProxyType(stamps),
                                 file_stamp(_plain_file(self.repo / ".git" / "HEAD")),
                                 self.deadline.start)
        return tuple(files)

    def _verify_status(self, output: str) -> None:
        # A clean worktree can belong to a different commit than the one we
        # observed before walking the manifest. Read both facts from one status.
        lines = output.splitlines()
        oids = [line.removeprefix("# branch.oid ") for line in lines
                if line.startswith("# branch.oid")]
        if len(oids) != 1 or not _SHA.fullmatch(oids[0]):
            raise Failure("VERSION_ERROR", "missing or ambiguous final HEAD")
        self.actual = oids[0].lower()
        if self.actual != self.expected:
            raise Failure("VERSION_ERROR", "final HEAD differs from selected commit")
        if any(not line.startswith("# ") for line in lines):
            raise Failure("VERSION_ERROR", "index or tracked files differ from selected commit")

    def prepare(self) -> tuple[str, ...]:
        config = self.storage.config
        probe = config.git_checkout_timeout_seconds
        response = self._transfer("remote", ["ls-remote", "--symref", "--", self.url, "HEAD"],
                                  config.remote_query_timeout_seconds)
        self.branch, initial = parse_head(response.encode())
        self.expected = (self.row["requested_version"] or initial).lower()
        event(self.row["task_id"], "selected", remote_head=initial, **self.facts())

        clone = ["clone", "--quiet", "--template=", "--no-checkout", "--no-recurse-submodules"]
        destination = ["--", self.url, "repo"]
        self._transfer("clone", [*clone, "--depth", "1", *destination],
                       config.git_clone_timeout_seconds)
        inspect = ["cat-file", "-t", self.expected]
        kind = self._run("object", inspect, probe)
        if kind == "missing":
            shallow = self._run("shallow", ["rev-parse", "--is-shallow-repository"], probe)
            if shallow != "true":
                raise Failure("VERSION_ERROR", "target missing from complete repository")
            try:
                self._transfer("fetch", ["fetch", "--quiet", "--depth", "1", "--no-tags",
                                         "--no-recurse-submodules", "origin", self.expected],
                               config.git_fetch_timeout_seconds)
            except _FetchRestricted as exc:
                self.deadline.remaining()
                self.sample()
                self._discard(exc)
                self.deadline.remaining()
                self.fallbacks += 1
                self._run("full_clone", clone + destination, config.git_clone_timeout_seconds)
            kind = self._run("object", inspect, probe)
        if kind != "commit":
            raise Failure("VERSION_ERROR", "target is not a commit")
        self._run("checkout", ["checkout", "--quiet", "--detach", self.expected], probe)
        head = self._run("verify", ["rev-parse", "--verify", "HEAD"], probe)
        self.actual = head.lower() if _SHA.fullmatch(head) else None
        if self.actual != self.expected:
            raise Failure("VERSION_ERROR", "checked out HEAD differs from selected commit")
        listing = self._run("manifest", ["ls-tree", "-r", "-z", self.expected], probe)
        files = self._verify_files(listing)
        status = self._run("status", ["status", "--porcelain=v2", "--branch",
                                      "--untracked-files=no"], probe)
        self._verify_status(status)
        self.storage.check(self.row, require_repo=True)
        self.sample()
        self.deadline.remaining()
        return files
