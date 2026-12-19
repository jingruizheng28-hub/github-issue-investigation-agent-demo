"""Crash-safe execution ownership. No transaction spans a Docker call."""
import math
import sqlite3
import uuid
from sqlite3 import Row

from shared.config import DEFAULTS

from ..diagnostics import Failure, event
from ..registry import Registry, now
from .docker import DockerEngine
from .model import DISCOVER, RUN_TESTS, IMAGE_ID, Deadline, Fault

EXPLORE = "EXPLORE"


class Executions:
    def __init__(self, registry: Registry, clock, remaining_seconds):
        self.registry = registry
        self.clock = clock
        self.remaining = remaining_seconds
        # Constructing a workspace manager must not require a running engine.
        self.engine = DockerEngine()
        self._deferred = {}

    def register(self, workspace, operation, image_id, group_id, engine_id, deadline) -> Row:
        if operation not in (DISCOVER, RUN_TESTS):
            raise Fault("INVALID_OPERATION", "Not a test operation", rejected=True)
        return self._register(workspace, operation, image_id, group_id, engine_id, deadline)

    def register_reader(self, workspace, image_id, engine_id, deadline, owner) -> Row:
        if (not self.registry.supports_exploration or owner.workspaces.executions is not self
                or owner.workspaces.exploration is not owner or not IMAGE_ID.fullmatch(image_id)
                or not owner.authorized(workspace, image_id)):
            raise Fault("READER_DISABLED", "Reader not registered", rejected=True)
        return self._register(workspace, EXPLORE, image_id, None, engine_id, deadline)

    def _register(self, workspace, operation, image_id, group_id, engine_id, deadline) -> Row:
        task_id = workspace["task_id"]
        with self.registry.transaction(write=True, timeout=deadline.remaining()) as db:
            row = db.execute("""
                SELECT * FROM workspaces WHERE task_id=? AND workspace_status='ready'
                    AND retained_for_debug=0 AND removed=0
            """, (task_id,)).fetchone()
            if not row or any(row[k] != workspace[k] for k in (
                "workspace_id", "workspace_path", "repo_identity", "commit_id", "lock_identity"
            )):
                raise Fault("INVALID_TASK", "No active workspace", rejected=True)
            busy = db.execute("SELECT 1 FROM sandbox_executions WHERE released_at IS NULL")
            if busy.fetchone():
                raise Fault("SANDBOX_BUSY", "Previous container release pending", rejected=True)
            pinned = db.execute("""
                SELECT image_id FROM sandbox_executions WHERE task_id=? LIMIT 1
            """, (task_id,)).fetchone()
            if pinned and pinned["image_id"] != image_id:
                raise Fault("IMAGE_CHANGED", "Task already pinned to another image", rejected=True)
            deadline.check()
            return db.execute("""
                INSERT INTO sandbox_executions
                  (execution_id, task_id, workspace_id, commit_id, engine_id, image_id,
                   operation, group_id, phase, registered_at, started, create_pending)
                VALUES (?,?,?,?,?,?,?,?,'creating',?,0,1) RETURNING *
            """, (uuid.uuid4().hex, task_id, row["workspace_id"], row["commit_id"],
                  engine_id, image_id, operation, group_id, now())).fetchone()

    def defer(self, execution: Row, terminal: dict):
        # The unreleased slot remains locked until a write including these facts commits.
        self._deferred[execution["execution_id"]] = terminal

    def update(self, execution: Row, **fields) -> Row:
        key = execution["execution_id"]
        fields = {**self._deferred.get(key, {}), **fields}
        # Columns are private constants; every external value is a bound parameter.
        values = ", ".join(f"{name}=?" for name in fields)
        # A stale handle must never update an execution whose identity changed.
        identity = ("execution_id", "task_id", "workspace_id", "commit_id",
                    "engine_id", "image_id", "operation")
        match = " AND ".join(f"{name}=?" for name in identity)
        with self.registry.transaction(write=True, timeout=0) as db:
            row = db.execute(f"""
                UPDATE sandbox_executions SET {values}
                WHERE {match} AND released_at IS NULL
                RETURNING *
            """, (*fields.values(), *(execution[k] for k in identity))).fetchone()
            if not row:
                raise Fault("REGISTRATION_CHANGED", "Execution registration lost")
        self._deferred.pop(key, None)
        return row

    def _deadline(self, task_id, startup, start):
        end = start + DEFAULTS.sandbox.cleanup_timeout_seconds
        if not startup and self.remaining is not None:
            observed = self.clock()
            left = self.remaining(task_id)
            if type(left) not in (int, float) or not math.isfinite(left) or left < 0:
                raise Fault("TIME_LIMIT", "Invalid task remaining time")
            end = min(end, observed + max(0, left))
        return Deadline(end, self.clock)

    def release(self, execution: Row, *, startup=False, data=None, start=None) -> str | None:
        """Called with exclusive workspace ownership. An unreleased row is a guard."""
        task = execution["task_id"]
        try:
            deadline = self._deadline(task, startup, self.clock() if start is None else start)
            if data is not None:
                data["cleanup_budget_ms"] = max(0, round((deadline.end - self.clock()) * 1000))
            deadline.check()
            if self.engine.identity(deadline) != execution["engine_id"]:
                raise Fault("ENGINE_CHANGED", "Original engine unavailable")
            facts = {**execution, **self._deferred.get(execution["execution_id"], {})}
            info = self.engine.locate(facts, deadline)
            late = info is None and facts["create_pending"] and not facts["container_id"]
            if info is not None:
                if data is not None:
                    data.update(container_id=info["Id"], container_created=True)
                # A lost create reply can leave the label as our only handle.
                # Persist the verified ID before removing an unstarted container.
                # Never put a database write ahead of stopping a possible worker.
                if facts["started"] == 0 and not execution["container_id"]:
                    execution = self.update(execution, container_id=info["Id"])
                self.engine.remove(info["Id"], deadline)
            elif late and (data is not None or execution["operation"] == EXPLORE):
                raise Fault("CREATE_UNCONFIRMED", "Create outcome not yet known")
            # Only a create with no start request can enter the late watch.
            # Release the lease on close, but keep checking the original nonce.
            if late and facts["started"] != 0:
                raise Fault("OWNERSHIP_UNKNOWN", "Cannot release a potentially active worker")
            self.update(execution, released_at=now(), checked_at=now(),
                        container_id=info["Id"] if info else facts["container_id"],
                        create_pending=bool(late), cleanup_error="CREATE_UNCONFIRMED" if late else None)
            event(task, "sandbox_late_watch" if late else "sandbox_released",
                  execution_id=execution["execution_id"])
            return None
        except Exception as exc:
            code = exc.code if isinstance(exc, Fault) else "CLEANUP_UNCONFIRMED"
            try:
                self.update(execution, cleanup_error=code, checked_at=now())
            except Exception:
                # The original row is still pending even if the DB is busy.
                code = "CLEANUP_UNCONFIRMED"
            event(task, "sandbox_pending", Failure(code, "container release pending"),
                  execution_id=execution["execution_id"])
            return code

    def recover(self, row: Row, *, startup: bool):
        pending = self.registry.pending_execution(row)
        if pending is None:
            return
        if any(row[k] != pending[k] for k in ("task_id", "workspace_id", "commit_id")):
            raise Failure("FILESYSTEM_ERROR", "pending sandbox ownership mismatch")
        if pending["phase"] != "finished" and pending["execution_id"] not in self._deferred:
            unknown = pending["phase"] == "starting" and pending["started"] is None
            pending = self.update(
                pending, phase="finished", status="error", finished_at=now(),
                error_code="STARTUP_STATE_UNKNOWN" if unknown else "INTERRUPTED",
                failure_stage="start" if unknown else pending["phase"],
                verification=pending["verification"] or "recovery_only",
            )
        warning = self.release(pending, startup=startup)
        if warning:
            raise Failure("FILESYSTEM_ERROR", "sandbox still protected: " + warning)

    def _write_watch(self, row: Row, code: str | None, *, verified_id=None) -> Row | None:
        """Only released, never-started watches may defer a busy write."""
        try:
            with self.registry.transaction(write=True, timeout=0) as db:
                return db.execute("""
                    UPDATE sandbox_executions SET checked_at=?, cleanup_error=?,
                        container_id=coalesce(container_id, ?), create_pending=?
                    WHERE execution_id=? AND create_pending=1 AND released_at IS NOT NULL
                        AND started=0 AND container_id IS ?
                    RETURNING *
                """, (now(), code, verified_id, code is not None, row["execution_id"],
                      row["container_id"])).fetchone()
        except sqlite3.OperationalError as exc:
            # Match SQLite primary codes, including their extended busy variants.
            primary = getattr(exc, "sqlite_errorcode", 0) & 0xff
            if primary not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            event(row["task_id"], "sandbox_late_deferred",
                  Failure(exc.sqlite_errorname, "Historical container check deferred"),
                  execution_id=row["execution_id"])
            return None

    def check_late(self, task_id=None):
        """A lost create can finish even after an unstarted task was archived."""
        with self.registry.transaction(timeout=0) as db:
            watches = db.execute("""
                SELECT * FROM sandbox_executions WHERE create_pending=1
                    AND released_at IS NOT NULL AND started=0
                    AND (? IS NULL OR task_id=?) ORDER BY checked_at
            """, (task_id, task_id)).fetchall()
        if not watches:
            return
        deadline = self._deadline(task_id, task_id is None, self.clock())
        for row in watches:
            if self.clock() >= deadline.end:
                break
            code = "CREATE_UNCONFIRMED"
            try:
                if self.engine.identity(deadline) != row["engine_id"]:
                    raise Fault("ENGINE_CHANGED", "Original engine unavailable")
                info = self.engine.locate(row, deadline)
                if info is not None:
                    if row["container_id"] is None:
                        row = self._write_watch(row, "CLEANUP_UNCONFIRMED", verified_id=info["Id"])
                        if row is None:
                            continue  # Busy or changed: do not remove without a durable ID.
                    self.engine.remove(row["container_id"], deadline)
                if row["container_id"]:
                    # A previously identified container can be confirmed absent
                    # by ID even when its removal acknowledgement was lost.
                    code = None
            except sqlite3.Error:
                raise
            except Exception as exc:
                code = exc.code if isinstance(exc, Fault) else "CLEANUP_UNCONFIRMED"
            if self._write_watch(row, code) is not None:
                event(row["task_id"], "sandbox_late_check", execution_id=row["execution_id"],
                      outcome=code or "removed")
