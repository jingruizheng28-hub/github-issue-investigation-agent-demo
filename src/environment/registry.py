"""Short SQLite transactions. Never hold a database lock across Git or deletion."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .diagnostics import Failure

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    task_id TEXT PRIMARY KEY NOT NULL,
    repo_url TEXT NOT NULL,
    workspace_id TEXT NOT NULL UNIQUE,
    workspace_path TEXT NOT NULL UNIQUE,
    lock_identity TEXT NOT NULL,
    directory_identity TEXT,
    repo_identity TEXT,
    requested_version TEXT,
    commit_id TEXT,
    resolved_default_branch TEXT,
    workspace_status TEXT NOT NULL CHECK (workspace_status IN
        ('preparing','ready','failed','cleaning','cleanup_failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    preparation_status TEXT CHECK (preparation_status IN ('succeeded','failed')),
    preparation_duration_ms INTEGER CHECK (preparation_duration_ms >= 0),
    workspace_size_bytes INTEGER CHECK (workspace_size_bytes >= 0),
    error_message TEXT,
    retained_for_debug INTEGER NOT NULL DEFAULT 0 CHECK (retained_for_debug IN (0,1)),
    removal_started INTEGER NOT NULL DEFAULT 0,
    repo_removed INTEGER NOT NULL DEFAULT 0 CHECK (repo_removed IN (0,1)),
    removed INTEGER NOT NULL DEFAULT 0,
    CHECK (workspace_status != 'ready' OR
        (preparation_status IS 'succeeded' AND directory_identity IS NOT NULL
         AND repo_identity IS NOT NULL AND commit_id IS NOT NULL
         AND length(commit_id) = 40 AND commit_id NOT GLOB '*[^a-fA-F0-9]*'
         AND resolved_default_branch IS NOT NULL AND length(resolved_default_branch) > 0))
);
CREATE TABLE IF NOT EXISTS workspace_history (
    task_id TEXT PRIMARY KEY NOT NULL,
    repo_url TEXT NOT NULL,
    requested_version TEXT,
    commit_id TEXT,
    resolved_default_branch TEXT,
    created_at TEXT NOT NULL,
    cleaned_at TEXT NOT NULL,
    preparation_status TEXT NOT NULL CHECK (preparation_status IN ('succeeded','failed')),
    cleanup_status TEXT NOT NULL CHECK (cleanup_status = 'cleaned'),
    duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0),
    preparation_duration_ms INTEGER,
    workspace_size_bytes INTEGER,
    error_message TEXT
);
CREATE TABLE IF NOT EXISTS pending_cleanup (
    workspace_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    resource_type TEXT NOT NULL CHECK (resource_type = 'lock'),
    resource_identity TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    last_attempt_at TEXT,
    error_message TEXT,
    PRIMARY KEY (workspace_id, resource_type)
);
CREATE INDEX IF NOT EXISTS pending_by_attempt ON pending_cleanup
    (coalesce(last_attempt_at, registered_at), registered_at);
CREATE TABLE IF NOT EXISTS sandbox_executions (
    execution_id TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    commit_id TEXT NOT NULL,
    engine_id TEXT NOT NULL,
    image_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('DISCOVER', 'RUN_TESTS', 'EXPLORE')),
    group_id TEXT,
    container_id TEXT,
    create_pending INTEGER NOT NULL DEFAULT 0 CHECK (create_pending IN (0,1)),
    phase TEXT NOT NULL CHECK (phase IN ('creating', 'created', 'starting', 'running', 'finished')),
    registered_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT CHECK (status IN ('completed','timed_out','rejected','error')),
    started INTEGER CHECK (started IN (0,1)),
    exit_code INTEGER,
    error_code TEXT,
    failure_stage TEXT,
    verification TEXT,
    checked_at TEXT,
    cleanup_error TEXT,
    released_at TEXT,
    CHECK (operation != 'EXPLORE' OR group_id IS NULL)
);
CREATE INDEX IF NOT EXISTS sandbox_by_task ON sandbox_executions(task_id);
CREATE UNIQUE INDEX IF NOT EXISTS sandbox_single_slot ON sandbox_executions((1))
    WHERE released_at IS NULL;
"""


def now() -> str:
    return datetime.now(UTC).isoformat()


class Registry:
    def __init__(self, path: Path):
        self.path = path
        with self.transaction() as db:
            db.executescript(_SCHEMA)
        # Serialize inspection and ALTER across managers upgrading the same DB.
        # A legacy lock cannot be authenticated from the file currently at its path.
        with self.transaction(write=True) as db:
            # Only new databases know about the B-only reader. Never rebuild
            # or relax an older execution table to enable it.
            sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                             "AND name='sandbox_executions'").fetchone()[0]
            self.supports_exploration = (
                "CHECK (operation IN ('DISCOVER', 'RUN_TESTS', 'EXPLORE'))" in sql
                and "CHECK (operation != 'EXPLORE' OR group_id IS NULL)" in sql
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(workspaces)")}
            if "lock_identity" not in columns:
                db.execute("ALTER TABLE workspaces ADD COLUMN lock_identity TEXT")
            if "repo_removed" not in columns:
                db.execute("ALTER TABLE workspaces ADD COLUMN repo_removed "
                           "INTEGER NOT NULL DEFAULT 0 CHECK (repo_removed IN (0,1))")

            columns = {row["name"] for row in db.execute("PRAGMA table_info(sandbox_executions)")}
            if "create_pending" not in columns:
                db.execute("ALTER TABLE sandbox_executions ADD COLUMN create_pending "
                           "INTEGER NOT NULL DEFAULT 0 CHECK (create_pending IN (0,1))")
                db.execute("""
                    UPDATE sandbox_executions SET create_pending=1 WHERE container_id IS NULL
                    AND (phase='creating' OR cleanup_error='CREATE_UNCONFIRMED'
                         OR (failure_stage IN ('create', 'creating')
                             AND error_code NOT IN ('SANDBOX_BUSY','INVALID_MOUNT')))
                """)

    @contextmanager
    def transaction(self, *, write=False, timeout=1.0):
        db = sqlite3.connect(self.path, timeout=timeout)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def reserve(self, task_id: str, url: str, version: str | None, path: Path,
                timeout: float, *, lock_identity: str) -> sqlite3.Row:
        if not lock_identity:
            raise Failure("FILESYSTEM_ERROR", "missing original lock identity")
        with self.transaction(write=True, timeout=timeout) as db:
            found = db.execute("""
                SELECT 1 FROM workspaces WHERE task_id = ?
                UNION ALL SELECT 1 FROM workspace_history WHERE task_id = ?
            """, (task_id, task_id)).fetchone()
            if found:
                raise Failure("DUPLICATE_TASK", "task already registered")
            stamp = now()
            db.execute("""
                INSERT INTO workspaces (task_id, repo_url, workspace_id, workspace_path,
                    lock_identity, requested_version, workspace_status, created_at, updated_at)
                VALUES (?,?,?,?,?,?,'preparing',?,?)
            """, (task_id, url, path.parent.name, str(path), lock_identity, version, stamp, stamp))
            return db.execute("SELECT * FROM workspaces WHERE task_id=?", (task_id,)).fetchone()

    def get(self, task_id: str, *, timeout=1.0) -> sqlite3.Row | None:
        with self.transaction(timeout=timeout) as db:
            return db.execute("SELECT * FROM workspaces WHERE task_id=?", (task_id,)).fetchone()

    def archived(self, task_id: str) -> bool:
        with self.transaction(timeout=0) as db:
            return db.execute("SELECT 1 FROM workspace_history WHERE task_id=?",
                              (task_id,)).fetchone() is not None

    def current(self, *, timeout=1.0) -> list[sqlite3.Row]:
        with self.transaction(timeout=timeout) as db:
            return db.execute("SELECT * FROM workspaces").fetchall()

    def pending_execution(self, row: sqlite3.Row) -> sqlite3.Row | None:
        with self.transaction(timeout=0) as db:
            return db.execute("""
                SELECT * FROM sandbox_executions WHERE released_at IS NULL
                AND (task_id=? OR workspace_id=?)
            """, (row["task_id"], row["workspace_id"])).fetchone()

    def other_owners(self, target: sqlite3.Row, *, timeout=1.0) -> dict[str, sqlite3.Row]:
        """Map filesystem IDs, including misplaced repos, independently of path names."""
        owners = {}
        for row in self.current(timeout=timeout):
            if row["task_id"] == target["task_id"]:
                continue
            for key in ("directory_identity", "repo_identity"):
                identity = row[key]
                if identity:
                    if identity in owners or identity in (
                        target["directory_identity"], target["repo_identity"]
                    ):
                        raise Failure("FILESYSTEM_ERROR", "ambiguous workspace ownership")
                    owners[identity] = row
        return owners

    def update(self, row: sqlite3.Row, *, error: str | None = None, timeout=1.0,
               **fields) -> sqlite3.Row:
        # Only private, literal column names from the lifecycle operations below.
        fields["updated_at"] = now()
        if error:
            previous = row["error_message"]
            if not previous or error not in previous:
                fields["error_message"] = f"{previous} | {error}" if previous else error
        assignments = ", ".join(f"{name}=?" for name in fields)
        with self.transaction(write=True, timeout=timeout) as db:
            updated = db.execute(f"""
                UPDATE workspaces SET {assignments}
                WHERE task_id=? AND workspace_id=? AND workspace_path=? AND updated_at=?
                RETURNING *
            """, (*fields.values(), row["task_id"], row["workspace_id"],
                  row["workspace_path"], row["updated_at"])).fetchone()
            if updated is None:
                raise Failure("DATABASE_ERROR", "workspace registration changed")
            return updated

    def archive(self, row: sqlite3.Row, lock_identity: str) -> None:
        if not row["lock_identity"] or row["lock_identity"] != lock_identity:
            raise Failure("FILESYSTEM_ERROR", "original lock identity not confirmed")
        if row["repo_identity"] and not row["repo_removed"]:
            raise Failure("FILESYSTEM_ERROR", "repository removal not confirmed")
        stamp = now()
        elapsed = datetime.fromisoformat(stamp) - datetime.fromisoformat(row["created_at"])
        duration = max(row["preparation_duration_ms"] or 0, int(elapsed.total_seconds() * 1000))
        with self.transaction(write=True) as db:
            inserted = db.execute("""
                INSERT INTO workspace_history
                SELECT task_id, repo_url, requested_version, commit_id, resolved_default_branch,
                       created_at, ?, preparation_status, 'cleaned', ?, preparation_duration_ms,
                       workspace_size_bytes, error_message
                FROM workspaces WHERE task_id=? AND workspace_id=? AND updated_at=?
                    AND lock_identity=? AND workspace_status='cleaning' AND removed=1
                    AND NOT EXISTS (SELECT 1 FROM sandbox_executions s
                        WHERE s.released_at IS NULL AND (s.task_id=workspaces.task_id
                        OR s.workspace_id=workspaces.workspace_id))
            """, (stamp, duration, row["task_id"], row["workspace_id"], row["updated_at"],
                  lock_identity))
            if inserted.rowcount != 1:
                raise Failure("DATABASE_ERROR", "missing removal confirmation")
            removed = db.execute("DELETE FROM workspaces WHERE task_id=?", (row["task_id"],))
            if removed.rowcount != 1:
                raise Failure("DATABASE_ERROR", "archive did not remove the current row")
            registered = db.execute("""
                INSERT INTO pending_cleanup
                    (workspace_id, task_id, resource_type, resource_identity, registered_at)
                VALUES (?, ?, 'lock', ?, ?)
            """, (row["workspace_id"], row["task_id"], row["lock_identity"], stamp))
            if registered.rowcount != 1:
                raise Failure("DATABASE_ERROR", "missing lock cleanup registration")

    def pending_locks(self, first: str | None, has_time: Callable[[], bool]
                      ) -> Iterator[sqlite3.Row]:
        # Materialize a page before yielding so no SQLite read lock spans an
        # unlink. Paging bounds memory, only the caller's deadline bounds work.
        eligible = """
            SELECT p.*, p.rowid, coalesce(p.last_attempt_at,p.registered_at) AS priority
            FROM pending_cleanup AS p
            JOIN workspace_history AS h ON h.task_id=p.task_id
            WHERE h.cleanup_status='cleaned' AND p.resource_type='lock'
              AND NOT EXISTS (
                SELECT 1 FROM workspaces w
                WHERE w.workspace_id=p.workspace_id OR w.task_id=p.task_id
              )
        """
        seen = set()
        with self.transaction(timeout=0) as db:
            if first and has_time():
                item = db.execute(eligible + " AND p.workspace_id=?", (first,)).fetchone()
                if item:
                    seen.add(first)
                    yield item
            cursor = ("", "", 0)
            while has_time():
                page = db.execute(eligible + """
                    AND (coalesce(p.last_attempt_at,p.registered_at),p.registered_at,p.rowid)
                        > (?,?,?)
                    ORDER BY priority,p.registered_at,p.rowid LIMIT 32
                """, cursor).fetchall()
                if not page:
                    return
                for item in page:
                    cursor = (item["priority"], item["registered_at"], item["rowid"])
                    if item["workspace_id"] not in seen:
                        seen.add(item["workspace_id"])
                        yield item

    def finish_lock_attempt(self, item: sqlite3.Row, error: str | None) -> None:
        key = (item["workspace_id"], item["task_id"], item["resource_identity"])
        with self.transaction(write=True, timeout=0) as db:
            if error is None:
                db.execute("""
                    DELETE FROM pending_cleanup WHERE resource_type='lock'
                    AND workspace_id=? AND task_id=? AND resource_identity=?
                """, key)
            else:
                db.execute("""
                    UPDATE pending_cleanup
                    SET retry_count=retry_count+1, last_attempt_at=?, error_message=?
                    WHERE resource_type='lock' AND workspace_id=?
                    AND task_id=? AND resource_identity=?
                """, (now(), error, *key))

    def record_release_error(self, workspace_id: str, error: str) -> None:
        with self.transaction(write=True, timeout=0) as db:
            db.execute("""
                UPDATE pending_cleanup SET error_message=?
                WHERE workspace_id=? AND resource_type='lock'
            """, (error, workspace_id))
