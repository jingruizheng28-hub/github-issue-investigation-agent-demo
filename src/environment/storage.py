"""Filesystem boundaries and process lifetime locks for workspace ownership."""

import json
import os
import re
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path
from sqlite3 import Row

from .config import MB, WorkspaceConfig
from .diagnostics import Failure, event
from .registry import Registry

_MARKER = ".workspace.json"


class CapacityExceeded(Failure):
    def __init__(self, size: int, total: int, *, single: bool):
        scope, amount = ("workspace", size) if single else ("total", total)
        super().__init__("RESOURCE_ERROR", f"{scope} limit exceeded ({amount} bytes)")
        self.size = size
        self.total = total


def _unsafe(reason: str) -> Failure:
    return Failure("FILESYSTEM_ERROR", reason)


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _identity(path: Path) -> str:
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise _unsafe("untrusted directory or reparse point")
    return f"{info.st_dev}:{info.st_ino}"


def _directory(path: Path) -> str:
    path.mkdir(exist_ok=True)
    return _identity(path)


def _file_identity(info: os.stat_result) -> str:
    if not info.st_ino:
        raise _unsafe("lock identity unavailable")
    created = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return f"{info.st_dev}:{info.st_ino}:{created}"


def _plain_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _linked(info) or info.st_nlink != 1:
        raise _unsafe("untrusted metadata file")
    return info


def _marker(row: Row) -> dict:
    return dict(task_id=row["task_id"], workspace_id=row["workspace_id"],
                created_by="issue-agent", created_at=row["created_at"])


def _write_marker(directory: Path, row: Row) -> None:
    marker = directory / _MARKER
    data = json.dumps(_marker(row)).encode()
    with marker.open("xb", buffering=0) as file:
        if file.write(data) != len(data):
            raise _unsafe("incomplete ownership marker")


def _entries(directory: Path):
    with os.scandir(directory) as children:
        for child in children:
            try:
                info = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue  # Git may just have renamed a temporary file.
            yield Path(child.path), info


def tree_bytes(directory: Path, *, strict: bool = False,
               check_time: Callable[[], float] | None = None) -> int:
    """Count logical file sizes, including hidden and temporary files, without links."""
    pending = [directory]
    total = 0
    while pending:
        path = pending.pop()
        try:
            if check_time:
                check_time()
            _identity(path)
            for index, (entry, info) in enumerate(_entries(path), start=1):
                if check_time and index % 128 == 0:
                    check_time()
                if _linked(info):
                    if strict:
                        raise _unsafe("link or reparse point inside workspace")
                elif stat.S_ISDIR(info.st_mode):
                    pending.append(entry)
                else:
                    total += info.st_size
        except FileNotFoundError:
            if strict or path == directory:
                raise
    return total


def _move_exclusive(source: Path, destination: Path) -> None:
    """Do not replace even an empty directory created during recovery."""
    if os.name == "nt":
        source.rename(destination)  # Windows rename never replaces an existing entry.
    elif sys.platform == "linux":
        import ctypes
        rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        if not rename:
            raise _unsafe("exclusive rename unavailable")
        # AT_FDCWD, RENAME_NOREPLACE. Both paths are absolute and on the managed volume.
        if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
            raise OSError(ctypes.get_errno(), "exclusive rename failed")
    else:
        raise _unsafe("exclusive rename unavailable")


def _remove_tree(directory: Path, checked: dict[str, str]) -> None:
    if _identity(directory) != checked.get(str(directory)):
        raise _unsafe("directory changed after inspection")
    for child, info in _entries(directory):
        if _linked(info):
            raise _unsafe("refusing to traverse a link")
        if stat.S_ISDIR(info.st_mode):
            _remove_tree(child, checked)
        else:
            _unlink(child)
    directory.rmdir()


def _unlink(path: Path) -> None:
    if os.name == "nt":
        # Pack/index files in .git are commonly read-only on Windows.
        info = path.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            _plain_file(path)
            path.chmod(stat.S_IWRITE)
    path.unlink()


class Lease:
    """Held from registration through READY. The OS drops it on process exit."""

    def __init__(self, path: Path, *, create: bool):
        self.path = path
        if not create:
            _plain_file(path)
        self.file = path.open("x+b" if create else "r+b")
        try:
            self.identity = _file_identity(os.fstat(self.file.fileno()))
            if self.identity != _file_identity(_plain_file(path)):
                raise _unsafe("lock file changed while opening")
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, Failure) as exc:
            self.file.close()
            raise _unsafe("workspace active or ownership lock unavailable") from exc

    def close(self) -> None:
        self.file.close()
        if not self.file.closed:
            raise _unsafe("workspace lock release not confirmed")


class Storage:
    def __init__(self, config: WorkspaceConfig):
        self.config = config
        data = config.data_dir
        self.root = data / "workspaces"
        self.database = data / "database"
        self.locks = self.database / "locks"
        # Never create a descendant before inspecting its parent.
        for parent in reversed(data.parents):
            _directory(parent)
        self._roots = {p: _directory(p) for p in (data, self.root, self.database, self.locks)}
        self.db_path = self.database / "agent.db"
        if os.path.lexists(self.db_path):
            _plain_file(self.db_path)
        self.registry = Registry(self.db_path)

    def verify_roots(self) -> None:
        for path, identity in self._roots.items():
            if _identity(path) != identity:
                raise _unsafe("managed root identity changed")

    def directory(self, workspace_id: str) -> Path:
        self.verify_roots()
        if not re.fullmatch("[0-9a-f]{32}", workspace_id):
            raise _unsafe("invalid workspace identity")
        return self.root / workspace_id

    def lease(self, workspace_id: str, *, create: bool = False) -> Lease:
        directory = self.directory(workspace_id)
        return Lease(self.locks / (directory.name + ".lock"), create=create)

    def check_lock(self, row: Row, lease: Lease | None = None) -> None:
        expected = row["lock_identity"]
        if not expected:
            raise _unsafe("original lock identity unavailable")
        path = self.locks / (self.directory(row["workspace_id"]).name + ".lock")
        if lease and (lease.file.closed or lease.path != path or lease.identity != expected):
            raise _unsafe("held lock differs from original lock")
        try:
            actual = _file_identity(_plain_file(path))
        except FileNotFoundError as exc:
            raise _unsafe("original lock file missing") from exc
        if actual != expected:
            raise _unsafe("original lock identity mismatch")

    def recover_lease(self, row: Row) -> Lease:
        # Reject a replacement before opening it, then check the acquired handle too.
        self.check_lock(row)
        lease = self.lease(row["workspace_id"])
        try:
            self.check_lock(row, lease)
        except Exception:
            lease.close()
            raise
        return lease

    def remove_lock(self, workspace_id: str, identity: str) -> None:
        """Only the archived lock object, never a replacement at the same name."""
        path = self.locks / (self.directory(workspace_id).name + ".lock")
        try:
            actual = _file_identity(_plain_file(path))
        except FileNotFoundError:
            return  # previous unlink succeeded before the DB acknowledgement
        if actual != identity:
            raise _unsafe("lock identity mismatch")
        probe = self.lease(workspace_id)
        try:
            if probe.identity != identity:
                raise _unsafe("lock replaced during cleanup")
            if os.name != "nt":
                path.unlink()
        finally:
            probe.close()
        if os.name == "nt":
            # Windows refuses unlink while a non-delete-sharing handle is open.
            self.verify_roots()
            if _file_identity(_plain_file(path)) != identity:
                raise _unsafe("lock changed before deletion")
            path.unlink()

    def create(self, row: Row) -> str:
        directory = self.directory(row["workspace_id"])
        directory.mkdir()
        identity = _identity(directory)
        try:
            _write_marker(directory, row)
        except OSError:
            # If metadata creation failed, remove only an empty directory we
            # just made. Never recurse without valid ownership evidence.
            if _identity(directory) == identity and not any(directory.iterdir()):
                directory.rmdir()
            raise
        return identity

    def check(self, row: Row, *, require_repo: bool = False) -> Path:
        directory = self.directory(row["workspace_id"])
        repo = directory / "repo"
        if str(repo) != row["workspace_path"]:
            raise _unsafe("registered path differs from managed path")
        self._check_directory(row, directory)
        if row["repo_removed"]:
            if require_repo or os.path.lexists(repo):
                raise _unsafe("repository removal confirmation inconsistent")
        elif require_repo or row["repo_identity"] or os.path.lexists(repo):
            # A partial cleanup may have deleted .git. It never proves that the
            # registered repo directory itself was removed by this task.
            self._check_repo(row, repo, require_repo)
        return repo

    @staticmethod
    def _check_directory(row: Row, directory: Path) -> None:
        if _identity(directory) != row["directory_identity"]:
            raise _unsafe("workspace identity mismatch")
        marker = directory / _MARKER
        _plain_file(marker)
        with marker.open("rb") as file:
            expected = json.dumps(_marker(row)).encode()
            if file.read(len(expected) + 1) != expected:
                raise _unsafe("workspace marker mismatch")

    @staticmethod
    def _check_repo(row: Row, repo: Path, require_git: bool) -> None:
        actual = _identity(repo)
        if row["repo_identity"] and actual != row["repo_identity"]:
            raise _unsafe("repository identity mismatch")
        if require_git:
            _identity(repo / ".git")

    def capacity(self, directory: Path,
                 check_time: Callable[[], float] | None = None) -> tuple[int, int]:
        self.verify_roots()
        size = total = 0
        for path, info in _entries(self.root):
            if check_time:
                check_time()
            if _linked(info):
                continue
            try:
                amount = (tree_bytes(path, check_time=check_time)
                          if stat.S_ISDIR(info.st_mode) else info.st_size)
            except FileNotFoundError:
                if path == directory:
                    raise
                continue
            if path == directory:
                size = amount
            total += amount
        if size > self.config.max_workspace_size_mb * MB:
            raise CapacityExceeded(size, total, single=True)
        if total > self.config.max_total_workspace_size_mb * MB:
            raise CapacityExceeded(size, total, single=False)
        return size, total

    def begin_clone(self, row: Row, timeout: float) -> Row:
        # Protect the repo even while clone is still writing it. Git accepts an
        # existing empty destination. Every retry or fallback gets a new identity.
        repo = self.check(row)
        repo.mkdir()
        return self.registry.update(row, repo_identity=_identity(repo), timeout=timeout)

    def misplaced_tasks(self, rows: list[Row]) -> set[str]:
        """Keep startup from also closing an owner restored by another cleanup."""
        missing = {}
        for row in rows:
            try:
                self.check(row, require_repo=bool(row["repo_identity"]))
            except (Failure, OSError):
                for key in ("directory_identity", "repo_identity"):
                    if row[key]:
                        missing[row[key]] = row["task_id"]
        if not missing:
            return set()

        displaced = set()
        for row in rows:
            try:
                home = self.directory(row["workspace_id"])
                if _identity(home) != row["directory_identity"]:
                    continue
                pending = [home]
                while pending:
                    path = pending.pop()
                    foreign = missing.get(_identity(path))
                    if foreign and foreign != row["task_id"]:
                        displaced.add(foreign)
                    pending.extend(child for child, info in _entries(path)
                                   if stat.S_ISDIR(info.st_mode) and not _linked(info))
            except (Failure, OSError):
                continue  # normal startup checks will diagnose inaccessible records
        return displaced

    def check_mount(self, task_id: str, repo: Path, remaining: Callable[[], float], *, tree=None) -> Row:
        """A bind exposes more than the planned module. Reject foreign entries anywhere."""
        row = self.registry.get(task_id, timeout=remaining())
        if not row or str(repo) != row["workspace_path"] or repo.parent.name != row["workspace_id"]:
            raise _unsafe("unregistered mount")
        self.check_lock(row)
        if _identity(repo) != row["repo_identity"]:
            raise _unsafe("mount identity changed")
        _, misplaced = self._inspect(row, repo, mount_budget=remaining, tree=tree)
        if misplaced:
            raise _unsafe("another workspace inside mount")
        return row

    def _inspect(self, row: Row, root: Path, *, mount_budget=None, tree=None):
        """Check ownership before exposing or destructively modifying a tree."""
        owners = self.registry.other_owners(row, timeout=mount_budget() if mount_budget else 1.0)
        checked = {}
        misplaced = {}
        pending = [root]
        files = directories = 0
        if tree is not None:
            from .checkout import file_stamp
        while pending:
            if mount_budget:
                mount_budget()
            path = pending.pop()
            identity = _identity(path)
            if tree is not None:
                prefix = "" if path == root else path.relative_to(root).as_posix() + "/"
                if identity != tree.directories.get(prefix):
                    raise _unsafe("Checkout directory changed")
                directories += 1
            if not mount_budget:
                checked[str(path)] = identity
            owner = owners.get(identity)
            if owner is not None:
                misplaced[owner["task_id"]] = owner
            for index, (child, info) in enumerate(_entries(path)):
                if mount_budget and index % 128 == 0:
                    mount_budget()
                if _linked(info):
                    raise _unsafe("link or reparse point inside workspace")
                if stat.S_ISDIR(info.st_mode):
                    # The Docker mount masks only the repository's own .git.
                    if not (mount_budget and path == root and child.name == ".git"):
                        pending.append(child)
                elif mount_budget:
                    plain = _plain_file(child)
                    if tree is not None:
                        name = prefix + child.name
                        if (not plain.st_ino or name not in tree.blobs
                                or file_stamp(plain) != tree.stamps.get(name)):
                            raise _unsafe("Checkout file changed")
                        files += 1
        if tree is not None and (files != len(tree.stamps) or files != len(tree.blobs)
                                 or directories + 1 != len(tree.directories)):
            raise _unsafe("Incomplete checkout")
        return checked, misplaced

    def _recovery_move(self, owner: Row, locations: dict[str, Path]) -> tuple[Path, Path]:
        if self.registry.pending_execution(owner):
            raise _unsafe("embedded workspace still associated with a container")
        if (owner["workspace_status"] not in ("ready", "cleanup_failed")
                or owner["preparation_status"] != "succeeded" or owner["removal_started"]
                or owner["removed"] or not owner["repo_identity"]):
            raise _unsafe("cannot establish state of embedded workspace")
        home = self.directory(owner["workspace_id"])
        if str(home / "repo") != owner["workspace_path"]:
            raise _unsafe("invalid recovery destination")
        source = locations.get(owner["directory_identity"])
        if source is not None:
            destination = home
            self._check_directory(owner, source)
            self._check_repo(owner, source / "repo", True)
        else:
            source = locations[owner["repo_identity"]]
            destination = home / "repo"
            self._check_directory(owner, home)
            self._check_repo(owner, source, True)
        if os.path.lexists(destination):
            raise _unsafe("recovery destination occupied")
        return source, destination

    @contextmanager
    def _deletion(self, row: Row, root: Path):
        self.check_lock(row)
        if self.registry.pending_execution(row):
            raise _unsafe("sandbox release not confirmed")
        checked, misplaced = self._inspect(row, root)
        with ExitStack() as locks:
            if misplaced:
                locations = {identity: Path(path) for path, identity in checked.items()}
                moves = []
                try:
                    for task_id, owner in sorted(misplaced.items()):
                        locks.callback(self.recover_lease(owner).close)
                        current = self.registry.get(task_id)
                        if current is None or dict(current) != dict(owner):
                            raise _unsafe("embedded registration changed")
                        source, dest = self._recovery_move(owner, locations)
                        if any(src in source.parents or source in src.parents
                               for _, src, _ in moves):
                            raise _unsafe("overlapping embedded workspaces")
                        moves.append((owner, source, dest))
                    for owner, source, dest in moves:
                        self.check_lock(owner)
                        self._recovery_move(owner, locations)
                        _move_exclusive(source, dest)
                        self.check(owner, require_repo=True)
                        event(owner["task_id"], "restored")
                except OSError as exc:
                    raise _unsafe("embedded workspace recovery failed") from exc
                self.check(row)
                checked, remaining = self._inspect(row, root)
                if remaining:
                    raise _unsafe("another workspace found after recovery")
            self.check(row)
            if _identity(root) != checked[str(root)]:
                raise _unsafe("deletion target changed")
            yield checked

    def discard_clone(self, row: Row) -> Row:
        repo = self.check(row)
        if os.path.lexists(repo):
            with self._deletion(row, repo) as checked:
                _remove_tree(repo, checked)
            return self.registry.update(row, repo_identity=None)
        return row

    def remove(self, row: Row, checkpoint: Callable[..., Row]) -> None:
        repo = self.check(row)
        directory = repo.parent
        with self._deletion(row, directory) as checked:
            if not row["removal_started"]:
                row = checkpoint(removal_started=1)
            for child, info in _entries(directory):
                if child.name == _MARKER:
                    continue
                if _linked(info):
                    raise _unsafe("link appeared during cleanup")
                if child == repo:
                    if row["repo_removed"] or not stat.S_ISDIR(info.st_mode):
                        raise _unsafe("repository changed during removal")
                    _remove_tree(child, checked)
                    # Only a successful rmdir of the inspected repo authorizes
                    # retrying a later marker/root failure without that repo.
                    row = checkpoint(repo_removed=1)
                elif stat.S_ISDIR(info.st_mode):
                    _remove_tree(child, checked)
                else:
                    _unlink(child)
            # Keep ownership evidence through any partial deletion or retry.
            self.check(row)
            (directory / _MARKER).unlink()
            try:
                directory.rmdir()
            except OSError:
                if _identity(directory) == row["directory_identity"]:
                    _write_marker(directory, row)
                raise
