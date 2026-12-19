import os
import stat
import sqlite3
import subprocess
import sys
import uuid
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from tests.fakes import REPO

from environment.diagnostics import Failure
from environment.storage import _linked, tree_bytes
from .support import WorkspaceCase, note


class Recovery(WorkspaceCase):
    def test_F07_occupied_then_release(self):
        self.versions()
        remove = self.manager.storage.remove
        attempts = []

        def transient(row, checkpoint):
            attempts.append(row["task_id"])
            if len(attempts) == 1:
                raise PermissionError("in use")
            remove(row, checkpoint)

        self.prepare("transient")
        with patch.object(self.manager.storage, "remove", transient):
            self.manager.cleanup_workspace("transient")
        self.assertEqual(len(attempts), 2)
        self.assertIn("file in use", self.archived("transient")["error_message"])

        path = Path(self.prepare().workspace_path)
        # A real Windows open file denies delete sharing. POSIX permits unlink.
        handle = (path / "version.txt").open("rb") if os.name == "nt" else nullcontext()
        operation = remove if os.name == "nt" else PermissionError("busy")
        with handle, patch.object(self.manager.storage, "remove", side_effect=operation) as mocked:
            with self.fails("FILESYSTEM_ERROR"):
                self.manager.cleanup_workspace("task")
            self.assertEqual(mocked.call_count, 2)
        row = self.db.get("task")
        self.assertEqual(row["workspace_status"], "cleanup_failed")
        self.assertEqual(row["preparation_status"], "succeeded")
        self.assertTrue((path.parent / ".workspace.json").exists())
        self.assertIsNone(self.history())
        self.manager.cleanup_workspace("task")
        self.assertIn("file in use", self.archived()["error_message"])
        self.assertFalse(path.parent.exists())
        note(real_open_file=os.name == "nt", attempts=2)

    def test_F08_archive_rollback_and_restart(self):
        update = self.db.update
        calls = []

        def fail_initial_write(row, **fields):
            if not calls:
                calls.append(row["workspace_id"])
                raise sqlite3.OperationalError("injected first update failure")
            return update(row, **fields)

        with patch.object(self.db, "update", fail_initial_write), self.fails("DATABASE_ERROR"):
            self.prepare("partial")
        self.assertFalse((self.root / calls[0]).exists())
        self.archived("partial", "failed")

        self.versions()
        path = Path(self.prepare().workspace_path)
        with self.db.transaction() as conn:
            conn.execute("""
                CREATE TRIGGER stop_archive BEFORE DELETE ON workspaces
                WHEN EXISTS (SELECT 1 FROM workspace_history WHERE task_id=OLD.task_id)
                BEGIN SELECT RAISE(ABORT, 'interrupt'); END
            """)
        with self.fails("DATABASE_ERROR"):
            self.manager.cleanup_workspace("task")
        self.assertFalse(path.parent.exists())
        self.assertIsNone(self.history())
        row = self.db.get("task")
        self.assertEqual(row["workspace_status"], "cleaning")
        self.assertTrue(row["removed"])
        with self.db.transaction() as conn:
            conn.execute("DROP TRIGGER stop_archive")
            conn.execute("""
                CREATE TRIGGER ignore_delete BEFORE DELETE ON workspaces
                BEGIN SELECT RAISE(IGNORE); END
            """)
        with self.fails("DATABASE_ERROR"):
            self.manager.cleanup_workspace("task")
        self.assertIsNone(self.history())
        self.assertEqual(self.db.get("task")["workspace_status"], "cleaning")
        with self.db.transaction() as conn:
            conn.execute("DROP TRIGGER ignore_delete")
        note(rollback=True, status=row["workspace_status"], removed=row["removed"])
        restarted = self.new_manager()
        restarted.cleanup_workspace("task")
        self.assertIn("DATABASE_ERROR", self.archived()["error_message"])
        self.assertFalse(list(self.root.iterdir()))

    def test_F09_ready_missing_is_never_assumed_clean(self):
        self.versions()
        path = Path(self.prepare().workspace_path)
        path.parent.rename(self.tmp / "lost")
        with self.fails("FILESYSTEM_ERROR"):
            with self.manager.use_workspace("task"):
                self.fail("missing repo")
        with self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("task")
        self.new_manager()
        row = self.db.get("task")
        self.assertIn("missing", row["error_message"])
        self.assertEqual(row["workspace_status"], "cleanup_failed")
        self.assertFalse(row["removed"])
        self.assertIsNone(self.history())
        self.assertEqual(self.stages().count("remote"), 1)
        self.assertFalse(path.parent.exists())

    def test_F10_orphan_is_diagnosed_only(self):
        orphan = self.root / uuid.uuid4().hex
        orphan.mkdir()
        data = orphan / ".workspace.json"
        data.write_text('{"task_id":"orphan","created_by":"issue-agent"}')
        before = data.read_bytes()
        self.new_manager()
        self.assertTrue(any(e["stage"] == "orphan" and e["code"] == "FILESYSTEM_ERROR"
                            for e in self.events))
        self.manager.cleanup_workspace("orphan")
        self.assertEqual(data.read_bytes(), before)
        self.assertFalse(self.db.current())
        self.check_guard()

    def test_F11_process_interruption_and_live_lease(self):
        self.versions()
        live = Path(self.prepare("live").workspace_path)
        debug = self.retained_manager("debug")
        saved = Path(self.prepare("debug", manager=debug).workspace_path)
        debug.cleanup_workspace("debug")
        # Abrupt exit after real registration and marker write, before the first Git call.
        program = """
import os, sys
from pathlib import Path
from environment import WorkspaceConfig, WorkspaceManager
from environment.checkout import Checkout
Checkout.prepare = lambda self: os._exit(17)
manager = WorkspaceManager(WorkspaceConfig(Path(sys.argv[1])))
manager.prepare_workspace('interrupted', sys.argv[2], None)
"""
        proc = subprocess.run([sys.executable, "-B", "-c", program,
                               str(self.config.data_dir), REPO], timeout=10)
        self.assertEqual(proc.returncode, 17)
        row = self.db.get("interrupted")
        self.assertEqual(row["workspace_status"], "preparing")
        interrupted = Path(row["workspace_path"]).parent
        self.assertTrue(interrupted.exists())
        other = self.new_manager()
        self.assertFalse(interrupted.exists())
        self.assertIn("interrupted", self.archived("interrupted", "failed")["error_message"])
        with self.fails("FILESYSTEM_ERROR"):
            other.cleanup_workspace("live")
        self.assertEqual((live / "version.txt").read_text(), "V2")
        self.assertEqual(self.db.get("live")["workspace_status"], "ready")
        self.assertTrue(saved.is_dir())
        other.release_retained("debug")
        self.manager.cleanup_workspace("live")
        note(crash_exit=proc.returncode, live_protected=True, retained_protected=True)

    def test_F12_boundary_marker_identity_and_links(self):
        _, sha = self.versions()
        path = Path(self.prepare().workspace_path)
        other = self.prepare("other")
        record = dict(self.db.get("other"))
        marker = path.parent / ".workspace.json"
        original = marker.read_bytes()

        def refused(case):
            with self.subTest(case=case), self.fails("FILESYSTEM_ERROR"):
                self.manager.cleanup_workspace("task")
            self.assertEqual(record, dict(self.db.get("other")))
            self.assertIsNone(self.history())
            self.assertTrue(self.root.exists())
            self.check_guard()
            note(refused=case, outside=self.guard.read_text())

        # The DB disallows an exact duplicate. Independently test the filesystem gate.
        row = dict(self.db.get("task"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.update(row, workspace_path=other.workspace_path)
        with self.assertRaises(Failure):
            self.manager.storage.remove(dict(row, workspace_path=other.workspace_path), self.fail)
        for case, target in [("root", str(self.root)), ("outside", str(self.guard.parent / "repo")),
                             ("other task", other.workspace_path + os.sep),
                             ("noncanonical", str(path / ".." / "repo"))]:
            self.db.update(self.db.get("task"), workspace_path=target)
            refused(case)
        self.db.update(self.db.get("task"), workspace_path=str(path))
        marker.write_text('{"task_id":"forged"}')
        refused("forged marker")
        marker.write_bytes(original)
        moved = self.tmp / "original"
        path.parent.rename(moved)
        path.parent.mkdir()
        marker.write_bytes(original)
        refused("exact marker on replacement directory")
        marker.unlink()
        path.parent.rmdir()
        moved.rename(path.parent)

        outside = self.tmp / "outside"
        outside.mkdir()
        guard = outside / "control"
        guard.write_bytes(b"untouched")
        link = path / "escape"
        before = tree_bytes(path)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
            self.assertTrue(link.is_junction())
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.assertEqual(tree_bytes(path), before)
        refused("junction" if os.name == "nt" else "symlink")
        self.assertEqual(guard.read_bytes(), b"untouched")
        if os.name == "nt":
            link.rmdir()
            try:
                link.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                if exc.winerror != 1314:
                    raise
                self.assertTrue(_linked(os.stat_result((stat.S_IFLNK,) + (0,) * 9)))
                note(windows_symlink="unavailable", winerror=exc.winerror)
            else:
                refused("symlink")
                self.assertEqual(guard.read_bytes(), b"untouched")
                link.unlink()
        else:
            link.unlink()
        self.assertEqual((path / "version.txt").read_text(), "V2")
        self.manager.cleanup_workspace("task")
        self.verified(other, sha, "V2")
        self.manager.cleanup_workspace("other")
        self.assertEqual(guard.read_bytes(), b"untouched")
