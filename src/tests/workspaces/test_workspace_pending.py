"""R3. Verify the archive/lock boundary, ownership and bounded recovery."""

import os
import sqlite3
import time
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from tests.fakes import REPO

from environment.diagnostics import Failure
from environment.storage import Storage
from .support import Clock, WorkspaceCase, note


class PendingLocks(WorkspaceCase):
    def pending(self):
        with self.db.transaction() as db:
            return {r["task_id"]: dict(r) for r in db.execute("SELECT * FROM pending_cleanup")}

    def enqueue(self, task):
        """Simulate exit just after a failed preparation's archive committed."""
        key = uuid.uuid4().hex
        lease = self.manager.storage.lease(key, create=True)
        try:
            row = self.db.reserve(task, REPO, None, self.root / key / "repo", 1,
                                  lock_identity=lease.identity)
            row = self.db.update(row, workspace_status="cleaning", preparation_status="failed",
                                 removal_started=1, removed=1)
            self.db.archive(row, lease.identity)
            return lease.path
        finally:
            lease.close()

    def test_R3_occupied_lock_and_repeat(self):
        self.versions()
        repo = Path(self.prepare().workspace_path)
        lease = self.manager._live["task"]
        lock = lease.path
        occupied = (lock.open("rb") if os.name == "nt" else
                    patch.object(self.manager.storage, "remove_lock", side_effect=PermissionError()))
        with occupied:
            self.manager.cleanup_workspace("task")
            self.assertFalse(repo.parent.exists())
            self.assertTrue(lock.exists())
            self.assertTrue(lease.file.closed)
            history = dict(self.archived())
            item = self.pending()["task"]
            self.assertEqual(item["retry_count"], 1)
            self.assertEqual(item["resource_type"], "lock")
            self.assertEqual(item["workspace_id"], lock.stem)
            self.assertIn("FILESYSTEM_ERROR", item["error_message"])
            self.assertTrue(item["last_attempt_at"])
            self.assertNotIn(str(self.tmp), str(item))
            self.manager.cleanup_workspace("task")
            self.assertEqual(self.pending()["task"]["retry_count"], 2)
        self.manager.cleanup_workspace("task")
        self.manager.cleanup_workspace("task")
        self.assertEqual(history, dict(self.history()))
        self.assertFalse(lock.exists())
        self.assertFalse(self.pending())
        note(real_handle=os.name == "nt", first_failures=1, second_failures=2, pending_after=0)

    def test_R3_replaced_lock_before_and_after_archive(self):
        self.versions()
        manager = self.new_manager(remaining_seconds=lambda _: 0)
        repos, locks, originals = {}, {}, {}
        for task in ("before", "after"):
            repos[task] = Path(self.prepare(task, manager=manager).workspace_path)
            lease = manager._live[task]
            self.assertEqual(self.db.get(task)["lock_identity"], lease.identity)
            if task == "before":
                manager._live.pop(task).close()
            else:
                manager.cleanup_workspace(task)
                self.assertEqual(self.pending()[task]["resource_identity"], lease.identity)
            locks[task] = lease.path
            originals[task] = lease.path.rename(self.tmp / task)
            lease.path.write_bytes(b"unrelated")

        current = dict(self.db.get("before"))
        history = dict(self.archived("after"))
        unlink = Path.unlink
        calls = []

        def intercept(path, *args, **kwargs):
            if path in locks.values():
                calls.append(path)
                raise PermissionError("unrelated file")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", intercept):
            restarted = self.new_manager()
            with self.fails("FILESYSTEM_ERROR"):
                restarted.cleanup_workspace("before")
            restarted.cleanup_workspace("after")
        self.assertEqual(calls, [])
        for task, path in locks.items():
            self.assertEqual(path.read_bytes(), b"unrelated")
            self.assertTrue(originals[task].is_file())
        self.assertEqual(dict(self.db.get("before")), current)
        self.assertIsNone(self.history("before"))
        self.assertEqual((repos["before"] / "version.txt").read_text(), "V2")
        self.assertFalse(repos["after"].parent.exists())
        self.assertEqual(dict(self.history("after")), history)
        self.assertEqual(set(self.pending()), {"after"})
        self.assertIn("identity mismatch", self.pending()["after"]["error_message"])
        self.assertTrue(any(e["stage"] == "startup" and e["task_id"] == "before"
                            and "identity mismatch" in e["reason"] for e in self.events))
        note(before_unlinks=0, after_unlinks=0, current="before", archived_task="after")

    def test_R3_missing_lock_and_original_lock_restart(self):
        self.versions()
        for task in ("missing", "original"):
            self.prepare(task)
        missing = self.manager._live["missing"].path
        original = self.manager._live["original"].path
        self.close_leases(self.manager)
        missing.unlink()
        before = dict(self.db.get("missing"))
        restarted = self.new_manager()
        self.assertEqual(dict(self.db.get("missing")), before)
        self.assertIsNone(self.history("missing"))
        self.assertTrue(Path(before["workspace_path"]).is_dir())
        with self.fails("FILESYSTEM_ERROR"):
            restarted.cleanup_workspace("missing")
        self.assertTrue(any(e.get("reason") == "original lock file missing" for e in self.events))
        self.archived("original")
        self.assertFalse(original.exists())
        self.assertFalse(self.pending())

    def test_R3_live_handle_must_match_registration(self):
        self.versions()
        repo = Path(self.prepare().workspace_path)
        lease = self.manager._live["task"]
        self.db.update(self.db.get("task"), lock_identity="mismatch")
        with self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("task")
        self.assertTrue(lease.path.exists())
        self.assertEqual((repo / "version.txt").read_text(), "V2")
        self.assertIn("held lock", self.db.get("task")["error_message"])
        self.assertIsNone(self.history())
        self.db.update(self.db.get("task"), lock_identity=lease.identity)
        self.manager.cleanup_workspace("task")
        self.archived()
        self.assertFalse(lease.path.exists())

    def test_R3_legacy_rows_do_not_adopt_same_named_lock(self):
        self.versions()
        self.prepare("done")
        self.manager.cleanup_workspace("done")
        history = dict(self.archived("done"))
        repo = Path(self.prepare("legacy").workspace_path)
        lock = self.manager._live.pop("legacy")
        lock.close()
        # Recreate the previous schema with a populated current and history table.
        with self.db.transaction() as db:
            db.execute("ALTER TABLE workspaces DROP COLUMN lock_identity")
            db.execute("ALTER TABLE workspaces DROP COLUMN repo_removed")
        before = dict(self.db.get("legacy"))
        restarted = self.new_manager()
        restarted.startup_check()
        with self.fails("FILESYSTEM_ERROR"):
            restarted.cleanup_workspace("legacy")
        after = dict(self.db.get("legacy"))
        self.assertIsNone(after.pop("lock_identity"))
        self.assertEqual(after.pop("repo_removed"), 0)
        self.assertEqual(after, before)
        self.assertEqual(dict(self.history("done")), history)
        self.assertIsNone(self.history("legacy"))
        self.assertEqual((repo / "version.txt").read_text(), "V2")
        self.assertTrue(lock.path.exists())
        self.assertTrue(any(e.get("reason") == "original lock identity unavailable"
                            for e in self.events))
        self.prepare("new", manager=restarted)
        self.assertTrue(self.db.get("new")["lock_identity"])
        restarted.cleanup_workspace("new")
        self.archived("new")
        self.assertFalse(self.pending())

    def test_R3_transaction_interruption_and_missing_file(self):
        self.versions()
        self.prepare()
        lease = self.manager._live["task"]
        with self.db.transaction() as db:
            db.execute("""
                CREATE TRIGGER refuse_pending BEFORE INSERT ON pending_cleanup
                BEGIN SELECT RAISE(ABORT,'interrupt'); END
            """)
        with self.fails("DATABASE_ERROR"):
            self.manager.cleanup_workspace("task")
        self.assertFalse(self.pending())
        self.assertIsNone(self.history())
        self.assertEqual(self.db.get("task")["workspace_status"], "cleaning")
        self.assertTrue(lease.path.exists())
        with self.db.transaction() as db:
            db.execute("DROP TRIGGER refuse_pending")
        archive = self.db.archive

        def held(row, identity):
            with self.assertRaises(Failure):
                self.manager.storage.lease(row["workspace_id"])
            archive(row, identity)
            self.assertEqual(self.pending()["task"]["retry_count"], 0)

        with patch.object(self.db, "archive", held), patch.object(
                self.db, "finish_lock_attempt", side_effect=sqlite3.OperationalError("busy")):
            self.manager.cleanup_workspace("task")
        self.assertFalse(lease.path.exists())
        self.assertEqual(self.pending()["task"]["retry_count"], 0)
        before = dict(self.archived())
        self.new_manager()
        self.assertEqual(before, dict(self.history()))
        self.assertFalse(self.pending())

    def test_R3_unconfirmed_release_is_reported(self):
        self.versions()
        self.prepare()
        lease = self.manager._live["task"]
        self.addCleanup(lease.close)
        with patch.object(lease, "close"), self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("task")
        self.assertFalse(lease.file.closed)
        self.assertTrue(lease.path.exists())
        item = self.pending()["task"]
        self.assertIn("release not confirmed", item["error_message"])
        self.assertEqual(item["retry_count"], 0)
        self.manager.startup_check()
        self.assertEqual(self.pending()["task"], item)
        self.manager.cleanup_workspace("task")
        self.assertTrue(lease.file.closed)
        self.assertFalse(lease.path.exists())
        self.assertFalse(self.pending())
        self.archived()

    def test_R3_restart_occupied_replaced_and_active(self):
        self.versions()
        self.prepare("live")
        live = self.manager._live["live"].path
        lock = self.enqueue("old")
        other = self.enqueue("another")
        before = dict(self.history("old"))
        original = lock.rename(self.tmp / "saved-lock")
        lock.write_text("unrelated")
        with self.db.transaction() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO pending_cleanup SELECT * FROM pending_cleanup")
        probe = self.manager.storage.lease(other.stem)
        try:
            restarted = self.new_manager()
            self.assertTrue(other.exists())
            self.assertTrue(live.exists())
            self.assertEqual(self.db.get("live")["workspace_status"], "ready")
            self.assertEqual(lock.read_text(), "unrelated")
            self.assertEqual(set(self.pending()), {"old", "another"})
            for item in self.pending().values():
                self.assertEqual(item["retry_count"], 1)
        finally:
            probe.close()
        lock.unlink()
        original.rename(lock)
        restarted.startup_check()
        self.assertFalse(lock.exists())
        self.assertFalse(other.exists())
        self.assertFalse(self.pending())
        self.assertTrue(live.exists())
        self.assertEqual(before, dict(self.history("old")))
        self.manager.cleanup_workspace("live")

    def test_R3_finish_budget_and_oldest_first(self):
        clock = Clock()
        usable = Mock(return_value=0)
        remaining = Mock(return_value=0)
        manager = self.new_manager(clock=clock, usable_seconds=usable, remaining_seconds=remaining)
        locks = [self.enqueue(f"old{i}") for i in range(4)]
        self.assertEqual(len(self.pending()), 4)
        attempts = []

        def slow(key, identity):
            attempts.append(key)
            clock.seconds += 0.06
            raise PermissionError("private-lock-path")

        with patch.object(manager.storage, "remove_lock", slow):
            manager.cleanup_workspace("old0")
            self.assertFalse(attempts)
            self.assertTrue(all(p["retry_count"] == 0 for p in self.pending().values()))
            remaining.return_value = 0.04
            manager.cleanup_workspace("old0")
            self.assertEqual(attempts, [locks[0].stem])
            remaining.return_value = 10
            manager.cleanup_workspace("old0")
            self.assertEqual(attempts, [p.stem for p in locks[:3]])
        usable.assert_not_called()
        remaining.assert_called_with("old0")
        rows = self.pending()
        self.assertEqual([rows[f"old{i}"]["retry_count"] for i in range(4)], [1, 1, 1, 0])
        self.assertNotIn("private-lock-path", str(rows))
        data = [e for e in self.events if e["stage"] == "lock_cleanup_pass"
                and e["task_id"] == "old0"]
        self.assertEqual([r["budget_ms"] for r in data], [0, 40, 100])
        self.assertEqual([r["overrun_ms"] for r in data], [0, 20, 20])
        manager.startup_check()
        self.assertFalse(self.pending())

    def test_R3_zero_remaining_defers_first_attempt(self):
        self.versions()
        manager = self.new_manager(remaining_seconds=lambda _: 0)
        self.prepare(manager=manager)
        lock = manager._live["task"].path
        manager.cleanup_workspace("task")
        self.archived()
        item = self.pending()["task"]
        self.assertEqual(item["retry_count"], 0)
        self.assertIsNone(item["last_attempt_at"])
        self.assertTrue(lock.exists())
        self.new_manager()
        self.assertFalse(self.pending())
        self.assertFalse(lock.exists())

    def test_R3_new_archive_precedes_backlog_once(self):
        self.versions()
        self.prepare()
        old = [self.enqueue(f"previous{i}") for i in range(3)]
        current = self.manager._live["task"].path
        with patch.object(self.manager.storage, "remove_lock",
                          side_effect=PermissionError("busy")) as remove:
            self.manager.cleanup_workspace("task")
        order = [call.args[0] for call in remove.call_args_list]
        self.assertEqual(order, [current.stem, *(p.stem for p in old)])
        self.assertEqual(len(self.pending()), 4)
        self.assertTrue(all(p["retry_count"] == 1 for p in self.pending().values()))
        note(first_current=True, attempts=len(order), distinct=len(set(order)))
        self.manager.startup_check()
        self.assertFalse(self.pending())
        self.archived()

    def test_R3_startup_budget_and_nonblocking_database(self):
        clock = Clock()
        for i in range(5):
            self.enqueue(str(i))

        def slow(*args):
            clock.seconds += 0.26
            raise PermissionError("occupied")

        with patch.object(Storage, "remove_lock", slow):
            self.new_manager(clock=clock)
        self.assertEqual([self.pending()[str(i)]["retry_count"] for i in range(5)],
                         [1, 1, 0, 0, 0])
        data = self.events[-1]
        self.assertEqual((data["budget_ms"], data["elapsed_ms"], data["overrun_ms"]),
                         (500, 520, 20))
        before = self.pending()
        with self.db.transaction() as conn:
            conn.execute("BEGIN EXCLUSIVE")
            started = time.monotonic()
            self.manager._drain_locks("0")
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.25)
        self.assertEqual(before, self.pending())
        note(busy_ms=round(elapsed*1000, 3), untouched=len(before))
        self.manager.startup_check()
        self.assertFalse(self.pending())

    def test_R3_no_count_cap_or_repeat_across_pages(self):
        clock = Clock()
        manager = self.new_manager(clock=clock)
        for i in range(37):
            self.enqueue(f"batch{i}")
        with patch.object(manager.storage, "remove_lock", side_effect=PermissionError()) as fail:
            manager.startup_check()
        self.assertEqual(fail.call_count, 37)
        self.assertEqual(len(self.pending()), 37)
        self.assertTrue(all(item["retry_count"] == 1 for item in self.pending().values()))
        manager.startup_check()
        self.assertFalse(self.pending())
        note(batch=37, first_attempts=fail.call_count, pending_after=0)
