"""Task-scoped workspace lifecycle. Access and cleanup are mutually exclusive."""

import math
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Row

from agent.github import parse_repo_url, validate_version
from agent.ports import EnvironmentOperationError
from shared.config import DEFAULTS
from shared.contracts import WorkspaceResult

from .checkout import Checkout, Deadline, VerifiedTree
from .config import WorkspaceConfig
from .diagnostics import Failure, describe, event
from .sandbox.lifecycle import Executions
from .storage import Lease, Storage, _identity


def _validate(task_id: str, url: str, version: str | None) -> str:
    try:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError
        task_id.encode("utf-8")
        name = parse_repo_url(url)
        validate_version(version)
    except (ValueError, TypeError):
        raise Failure("INVALID_INPUT", "invalid task ID, public GitHub URL or SHA") from None
    return "https://github.com/" + name


@dataclass(frozen=True)
class Manifest:
    task_id: str
    workspace_id: str
    commit_id: str
    files: tuple[str, ...]


class _CleanupWindow:
    """One shrinking deadline for optional work, including permission retries."""

    def __init__(self, clock, remaining, task_id):
        self.clock, self.remaining, self.task_id = clock, remaining, task_id
        self.end = clock() + min(20, DEFAULTS.runtime.finalization_reserve_seconds)
        self.left()  # Pin the initial task allowance before recovery or filesystem I/O.

    def left(self):
        observed = self.clock()
        if self.remaining is not None and observed < self.end:
            try:
                seconds = self.remaining(self.task_id)
                if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
                    raise ValueError
                self.end = min(self.end, observed + seconds)
            except Exception:
                self.end = observed
                event(self.task_id, "pending_cleanup",
                      Failure("WORKSPACE_TIMEOUT", "cleanup budget unavailable"))
        return max(0.0, self.end - self.clock())


class WorkspaceManager:
    def __init__(
        self, config: WorkspaceConfig | None = None, *,
        usable_seconds: Callable[[str], float] | None = None,
        remaining_seconds: Callable[[str], float] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.config = config or WorkspaceConfig()
        self._usable = usable_seconds
        self._remaining = remaining_seconds
        self._clock = clock
        self._sleep = sleep
        self._guard = threading.Lock()
        self._busy: set[str] = set()
        self._live: dict[str, Lease] = {}
        self._cancelled: set[str] = set()
        self._manifests: dict[str, Manifest] = {}
        self._verified_trees: dict[str, tuple[Manifest, VerifiedTree]] = {}
        self.exploration = None
        self.catalog = None
        self._unreleased: dict[str, Lease] = {}
        try:
            self.storage = Storage(self.config)
            self.registry = self.storage.registry
            self.executions = Executions(self.registry, self._clock, self._remaining)
            self.startup_check()
        except Exception as exc:
            raise EnvironmentOperationError(describe(exc).summary("startup")) from exc

    @contextmanager
    def _claim(self, task_id: str, *, preparing=False):
        with self._guard:
            if task_id in self._busy:
                code = "DUPLICATE_TASK" if preparing else "FILESYSTEM_ERROR"
                raise Failure(code, "workspace operation in progress")
            self._busy.add(task_id)
        try:
            yield
        finally:
            with self._guard:
                self._busy.remove(task_id)
                self._cancelled.discard(task_id)

    def prepare_workspace(
        self, task_id: str, repo_url: str, requested_version: str | None
    ) -> WorkspaceResult:
        usable = (lambda: self._usable(task_id)) if self._usable else None
        deadline = Deadline(self.config.workspace_timeout_seconds, self._clock, usable)
        stage = "validate"
        checkout = None
        try:
            url = _validate(task_id, repo_url, requested_version)
            stage = "register"
            with self._claim(task_id, preparing=True):
                workspace_id = uuid.uuid4().hex
                path = self.storage.directory(workspace_id) / "repo"
                lease = self.storage.lease(workspace_id, create=True)
                try:
                    row = self.registry.reserve(
                        task_id, url, requested_version, path, min(1, deadline.remaining()),
                        lock_identity=lease.identity,
                    )
                except Exception:
                    lease.close()
                    try:
                        self.storage.remove_lock(workspace_id, lease.identity)
                    except (Failure, OSError) as exc:
                        event(task_id, "unused_lock", describe(exc))
                    raise
                # Only the caller that committed the reservation may recover it.
                self._live[task_id] = lease
                identity = None
                try:
                    stage = "create"
                    deadline.remaining()
                    self.storage.capacity(path.parent, deadline.remaining)
                    identity = self.storage.create(row)
                    row = self.registry.update(row, directory_identity=identity,
                                               timeout=min(1, deadline.remaining()))
                    checkout = Checkout(row, self.storage, deadline, self._sleep)
                    stage = "git"
                    files = checkout.prepare()
                    row = checkout.row
                    stage = "ready"
                    result = WorkspaceResult(
                        task_id=task_id, workspace_path=str(path), commit_id=checkout.actual,
                        resolved_default_branch=checkout.branch, requested_version=requested_version,
                    )
                    row = self.registry.update(
                        row, workspace_status="ready", preparation_status="succeeded",
                        commit_id=checkout.actual, resolved_default_branch=checkout.branch,
                        repo_identity=_identity(path), workspace_size_bytes=checkout.size,
                        preparation_duration_ms=deadline.elapsed_ms(),
                        timeout=min(1, deadline.remaining()),
                    )
                    deadline.remaining()
                    event(task_id, stage, **checkout.facts())
                    with self._guard:
                        if task_id in self._cancelled:
                            raise Failure("FILESYSTEM_ERROR", "preparation cancelled by cleanup")
                        snapshot = Manifest(task_id, workspace_id, checkout.actual, files)
                        self._manifests[task_id] = snapshot
                        if checkout.tree is not None:
                            self._verified_trees[task_id] = (snapshot, checkout.tree)
                    return result
                except Exception as exc:
                    if stage == "git":
                        row = checkout.row
                        stage = checkout.stage
                    self._abort(row, describe(exc).summary(stage), deadline, checkout, identity)
                    raise
        except Exception as exc:
            failure = describe(exc)
            facts = checkout.facts() if checkout else dict(elapsed_ms=deadline.elapsed_ms())
            event(task_id, "prepare_failed", failure, failed_stage=stage, **facts)
            raise EnvironmentOperationError(failure.summary(stage)) from exc

    def _abort(self, row: Row, reason: str, deadline: Deadline, checkout: Checkout | None,
               identity: str | None):
        task_id = row["task_id"]
        window = _CleanupWindow(self._clock, self._remaining, task_id)
        try:
            row = self.registry.update(
                row, workspace_status="failed", preparation_status="failed", error=reason,
                directory_identity=identity,
                preparation_duration_ms=deadline.elapsed_ms(),
                resolved_default_branch=checkout.branch if checkout else None,
                commit_id=checkout.actual if checkout else None,
                workspace_size_bytes=checkout.size if checkout else None,
            )
            if checkout and checkout.discard_error:
                # A refused discard must not be retried as an unconditional abort.
                self.registry.update(row, workspace_status="cleanup_failed",
                                     error=checkout.discard_error.summary("discard_clone"))
            else:
                self._cleanup(row, never_created=row["directory_identity"] is None, window=window)
        except Exception as exc:
            # Preserve the preparation error even if persistence or cleanup fails.
            event(task_id, "abort", describe(exc))
        finally:
            if task_id in self._live:
                self._live.pop(task_id).close()
            self._drain_locks(task_id, row["workspace_id"], window=window)

    @contextmanager
    def use_workspace(self, task_id: str) -> Iterator[Path]:
        """Hold the task while a trusted consumer reads a verified ready directory."""
        with ExitStack() as stack:
            try:
                stack.enter_context(self._claim(task_id))
                # A bounded consumer may have less time than the normal DB wait.
                row = self.registry.get(task_id, timeout=0)
                if (not row or row["workspace_status"] != "ready"
                        or row["retained_for_debug"] or task_id not in self._live):
                    raise Failure("FILESYSTEM_ERROR", "workspace not active")
                try:
                    path = self.storage.check(row, require_repo=True)
                except (OSError, Failure) as exc:
                    self.registry.update(row, workspace_status="cleanup_failed",
                                         error=describe(exc).summary("access"))
                    raise
            except (Failure, OSError, sqlite3.Error) as exc:
                event(task_id, "access", describe(exc))
                raise EnvironmentOperationError(describe(exc).summary("access")) from exc
            yield path

    def manifest(self, task_id: str) -> Manifest:
        snapshot = self._manifests.get(task_id)
        try:
            row = self.registry.get(task_id, timeout=0)
        except sqlite3.Error as exc:
            raise EnvironmentOperationError("DATABASE_ERROR [manifest] no task identity") from exc
        if (not snapshot or snapshot.task_id != task_id or not row or row["workspace_status"] != "ready"
                or row["retained_for_debug"] or task_id not in self._live
                or (row["workspace_id"], row["commit_id"]) != (snapshot.workspace_id, snapshot.commit_id)):
            raise EnvironmentOperationError("INVALID_TASK [manifest] no matching verified workspace")
        try:
            self.storage.check(row, require_repo=True)
        except (OSError, Failure) as exc:
            raise EnvironmentOperationError("INVALID_TASK [manifest] workspace identity changed") from exc
        return snapshot

    def cleanup_workspace(self, task_id: str) -> None:
        # Revoke public plans before attempting physical cleanup, even if Docker is offline.
        if isinstance(task_id, str):
            with self._guard:
                if task_id in self._busy:
                    self._cancelled.add(task_id)
                self._manifests.pop(task_id, None)
                self._verified_trees.pop(task_id, None)
                if self.catalog is not None:
                    self.catalog.discard(task_id)
            # Never wait on a reader while holding the workspace state lock.
            if self.exploration is not None:
                self.exploration.close_task(task_id)
        self._close(task_id, release=False)

    def release_retained(self, task_id: str) -> None:
        """Explicit developer action after reviewing a retained workspace."""
        self._close(task_id, release=True)

    def _close(self, task_id: str, *, release: bool, startup: bool = False):
        try:
            if not isinstance(task_id, str) or not task_id.strip():
                raise Failure("INVALID_INPUT", "invalid task ID")
            with self._claim(task_id):
                window = _CleanupWindow(self._clock, None if startup else self._remaining, task_id)
                row = self.registry.get(task_id)
                if not row:
                    if not startup and self.registry.archived(task_id):
                        self.executions.check_late(task_id)
                        if task_id in self._unreleased:
                            self._release_archived(task_id, self._unreleased[task_id])
                        self._drain_locks(task_id, window=window)
                    return
                if row["retained_for_debug"] and not release:
                    return
                if release and not row["retained_for_debug"]:
                    raise Failure("FILESYSTEM_ERROR", "not a retained workspace")
                if task_id in self._live:
                    if startup:
                        return
                else:
                    # Without the original lease, report the conflict without
                    # mutating a potentially active or legacy registration.
                    lease = self.storage.recover_lease(row)
                    # The previous owner may have finished while we acquired the lock.
                    try:
                        current = self.registry.get(task_id)
                        if not current or dict(current) != dict(row):
                            lease.close()
                            return
                    except Exception:
                        lease.close()
                        raise
                    self._live[task_id] = lease
                try:
                    if row["workspace_status"] == "preparing":
                        row = self.registry.update(
                            row, workspace_status="failed", preparation_status="failed",
                            error="FILESYSTEM_ERROR [startup] interrupted preparation",
                        )
                    self._cleanup(row, release=release, startup=startup, window=window)
                finally:
                    if task_id in self._live:
                        self._live.pop(task_id).close()
                    if not startup:
                        self._drain_locks(task_id, row["workspace_id"], window=window)
        except Exception as exc:
            failure = describe(exc)
            event(task_id, "startup" if startup else "cleanup", failure)
            raise EnvironmentOperationError(failure.summary("cleanup")) from exc

    def _cleanup(self, row: Row, *, release=False, startup=False, never_created=False, window=None):
        task_id = row["task_id"]
        stage = "cleanup"
        start = self._clock()
        if window is None:
            window = _CleanupWindow(self._clock, None if startup else self._remaining, task_id)

        def checkpoint(**progress) -> Row:
            # Keep the current optimistic version even if the next unlink fails.
            nonlocal row
            row = self.registry.update(row, **progress)
            return row

        try:
            self.storage.check_lock(row, self._live[task_id])
            # This runs under the original OS lease, including during __init__.
            # Never release a directory a previous run may still have mounted.
            self.executions.recover(row, startup=startup)
            directory = self.storage.directory(row["workspace_id"])
            if str(directory / "repo") != row["workspace_path"]:
                raise Failure("FILESYSTEM_ERROR", "registered path differs from managed path")
            if row["removed"]:
                if row["workspace_status"] != "cleaning" or os.path.lexists(directory):
                    raise Failure("FILESYSTEM_ERROR", "removal confirmation inconsistent")
            else:
                absent = never_created and not os.path.lexists(directory)
                if not absent:
                    require_repo = (row["preparation_status"] == "succeeded"
                                    and not row["removal_started"])
                    self.storage.check(row, require_repo=require_repo)
                    if (not release and not startup and self.config.keep_workspace
                            and task_id in self.config.trusted_debug_tasks):
                        self.registry.update(row, retained_for_debug=1)
                        event(task_id, "retained")
                        return
                # PR1 still requires a first removal and archive at zero budget.
                # A later close of a failed removal is itself a retry.
                if not absent and dict(row).get("workspace_status") == "cleanup_failed" and not window.left():
                    raise Failure("WORKSPACE_TIMEOUT", "workspace removal deferred")
                row = self.registry.update(row, workspace_status="cleaning", retained_for_debug=0)
                if not absent:
                    try:
                        self.storage.remove(row, checkpoint)
                    except PermissionError as exc:
                        reason = describe(exc)
                        if self._clock() >= window.end:
                            raise
                        row = self.registry.update(row, error=reason.summary(stage))
                        if not window.left():
                            raise
                        try:
                            self.storage.remove(row, checkpoint)
                        finally:
                            event(task_id, "cleanup_retry", reason)
                if os.path.lexists(directory):
                    raise Failure("FILESYSTEM_ERROR", "workspace removal incomplete")
                row = self.registry.update(row, removed=1)
            stage = "archive"
            self.storage.check_lock(row, self._live[task_id])
            self.registry.archive(row, self._live[task_id].identity)
        except Exception as exc:
            reason = describe(exc)
            # A rolled-back archive must remain distinguishable from a lost copy.
            status = "cleaning" if row["removed"] else "cleanup_failed"
            self.registry.update(row, workspace_status=status, error=reason.summary(stage))
            raise
        self._release_archived(task_id, self._live.pop(task_id))
        event(task_id, "cleaned", elapsed_ms=int((self._clock() - start) * 1000))

    def _release_archived(self, task_id: str, lease: Lease) -> None:
        try:
            lease.close()
            if not lease.file.closed:
                raise Failure("FILESYSTEM_ERROR", "workspace lock still open")
        except Exception as exc:
            self._unreleased[task_id] = lease
            failure = Failure("FILESYSTEM_ERROR", "workspace lock release not confirmed")
            event(task_id, "release_lock", failure)
            try:
                self.registry.record_release_error(lease.path.stem, failure.summary("release_lock"))
            except sqlite3.Error as db_error:
                event(task_id, "release_record", describe(db_error))
            raise failure from exc
        self._unreleased.pop(task_id, None)

    def _drain_locks(self, task_id: str | None = None, first: str | None = None,
                     *, window=None) -> None:
        """Bound the entire pass. An in-flight OS call may finish past the deadline."""
        start = self._clock()
        budget = 0.5 if task_id is None else 0.1
        attempted = 0
        try:
            if task_id is not None:
                window = window or _CleanupWindow(self._clock, self._remaining, task_id)
                budget = min(budget, window.left())
            end = start + budget
            if self._clock() >= end:
                return
            for item in self.registry.pending_locks(first, lambda: self._clock() < end):
                if (window is not None and not window.left()) or self._clock() >= end:
                    break
                if item["task_id"] in self._unreleased:
                    continue
                attempted += 1
                error = None
                try:
                    self.storage.remove_lock(item["workspace_id"], item["resource_identity"])
                except (OSError, Failure) as exc:
                    error = describe(exc)
                event(item["task_id"], "lock_cleanup", error,
                      previous_failures=item["retry_count"])
                self.registry.finish_lock_attempt(
                    item, error.summary("lock_cleanup") if error else None
                )
        except Exception as exc:
            # The pending row survives both a busy DB and a crash after unlink.
            event(task_id or "startup", "pending_cleanup", describe(exc))
        finally:
            elapsed = self._clock() - start
            event(task_id or "startup", "lock_cleanup_pass", attempted=attempted,
                  budget_ms=round(budget * 1000, 3), elapsed_ms=round(elapsed * 1000, 3),
                  overrun_ms=round(max(0.0, elapsed - budget) * 1000, 3))

    def startup_check(self) -> None:
        """Recover abandoned registrations only with an exclusive OS lease."""
        self.storage.verify_roots()
        self.executions.check_late()
        rows = self.registry.current()
        known = {row["workspace_id"] for row in rows}
        displaced = self.storage.misplaced_tasks(rows)
        for directory in self.storage.root.iterdir():
            if directory.name not in known:
                event("unknown", "orphan", Failure("FILESYSTEM_ERROR", "unregistered entry"))
        for row in rows:
            if not row["retained_for_debug"] and row["task_id"] not in displaced:
                try:
                    self._close(row["task_id"], release=False, startup=True)
                except EnvironmentOperationError:
                    continue  # already diagnosed; preserve the evidence and other tasks
        self._drain_locks()
