"""R1. Real copies under an isolated root, including deliberate directory moves."""

import hashlib
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from environment.checkout import run_process
from environment.diagnostics import Failure
from .support import Clock, WorkspaceCase, note


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


class Ownership(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.first, self.latest = self.versions()

    def pair(self, *, stopped=False):
        a = Path(self.prepare("a", self.first).workspace_path)
        b = Path(self.prepare("b").workspace_path)
        (a.parent / "control").write_bytes(b"not deleted before checks")
        if stopped:
            self.manager._live.pop("b").close()  # model a stopped process with intact evidence
        return a, b

    def assert_refused(self, reason):
        expected = snapshot(self.root)
        original = dict(self.db.get("b"))
        with patch("environment.storage._unlink") as unlink:
            with self.fails("FILESYSTEM_ERROR"):
                self.manager.cleanup_workspace("a")
            unlink.assert_not_called()
        self.assertEqual(snapshot(self.root), expected)
        self.assertEqual(self.db.get("a")["workspace_status"], "cleanup_failed")
        self.assertEqual(dict(self.db.get("b")), original)
        self.assertIsNone(self.history("b"))
        self.assertIsNone(self.history("a"))
        self.check_guard()
        note(refused=reason, untouched_files=len(expected), deletions=0)

    def test_R1_live_reader_and_moved_repo(self):
        a, b = self.pair()
        for source, misplaced in [(b.parent, a / "nested"), (b, a.parent / "unexpected"),
                                  (b.parent, a.parent / "misplaced")]:
            with self.manager.use_workspace("b") as active:
                source.rename(misplaced)
                try:
                    self.assert_refused("live reader")
                finally:
                    misplaced.rename(source)
                self.assertEqual((active / "version.txt").read_text(), "V2")
        self.manager.cleanup_workspace("a")
        self.archived("a")
        self.manager.cleanup_workspace("b")

    def refuse_then_restore(self, a, b):
        with self.manager.use_workspace("b"):
            moved = b.parent.rename(a / "misplaced")
            try:
                self.assert_refused("live owner during preflight")
            finally:
                moved.rename(b.parent)
        row = self.db.get("a")
        self.assertFalse(row["removal_started"])
        self.assertFalse(row["repo_removed"])

    def test_R1_retry_intact_after_refusal(self):
        a, b = self.pair()
        saved = snapshot(b.parent)
        self.refuse_then_restore(a, b)
        self.manager.cleanup_workspace("a")
        self.assertFalse(a.parent.exists())
        self.archived("a")
        self.assertEqual(snapshot(b.parent), saved)
        self.manager.cleanup_workspace("b")

    def test_R1_missing_repo_direct_and_after_refusal(self):
        a, b = self.pair()
        self.refuse_then_restore(a, b)
        for task, repo in (("a", a), ("direct", Path(self.prepare("direct").workspace_path))):
            with self.subTest(task=task):
                moved = repo.rename(self.tmp / task)
                files = snapshot(moved)
                with self.fails("FILESYSTEM_ERROR"):
                    self.manager.cleanup_workspace(task)
                row = self.db.get(task)
                self.assertEqual(row["workspace_status"], "cleanup_failed")
                self.assertIn("missing", row["error_message"])
                self.assertFalse(row["repo_removed"])
                self.assertIsNone(self.history(task))
                self.assertEqual(snapshot(moved), files)
                self.assertTrue((repo.parent / ".workspace.json").is_file())
                moved.rename(repo)
                self.manager.cleanup_workspace(task)
                self.archived(task)
        self.assertEqual((b / "version.txt").read_text(), "V2")
        self.manager.cleanup_workspace("b")

    def test_R1_started_is_not_proof_of_removal(self):
        a = Path(self.prepare("a").workspace_path)
        with patch("environment.storage._remove_tree", side_effect=PermissionError()), \
                self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("a")
        self.assertTrue(self.db.get("a")["removal_started"])
        moved = a.rename(self.tmp / "missing")
        with self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("a")
        self.assertFalse(self.db.get("a")["repo_removed"])
        self.assertIsNone(self.history("a"))
        self.assertEqual((moved / "version.txt").read_text(), "V2")
        moved.rename(a)
        self.manager.cleanup_workspace("a")
        self.archived("a")

    def test_R1_retry_after_confirmed_repo_removal(self):
        repo = Path(self.prepare().workspace_path)
        marker = repo.parent / ".workspace.json"
        unlink = Path.unlink

        def hold_marker(path, *args, **kwargs):
            if path == marker:
                raise PermissionError("marker occupied")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", hold_marker), self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("task")
        row = self.db.get("task")
        self.assertTrue(row["repo_removed"])
        self.assertFalse(row["removed"])
        self.assertFalse(repo.exists())
        self.assertTrue(marker.is_file())
        # An unexpected replacement invalidates even a confirmed deletion.
        repo.mkdir()
        (repo / "control").write_bytes(b"unrelated")
        with self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("task")
        self.assertIsNone(self.history())
        self.assertEqual((repo / "control").read_bytes(), b"unrelated")
        repo.rename(self.tmp / "saved")
        self.new_manager()
        self.archived()
        self.assertFalse(repo.parent.exists())

    def test_R1_recovery_refuses_foreign_replacement_lock(self):
        a, b = self.pair()
        lock = self.manager._live.pop("b")
        lock.close()
        original = lock.path.rename(self.tmp / "original-lock")
        lock.path.write_bytes(b"unrelated")
        moved = b.parent.rename(a / "misplaced")
        with patch("environment.storage._move_exclusive") as move:
            self.assert_refused("foreign lock replaced")
            move.assert_not_called()
        self.assertIn("lock identity mismatch", self.db.get("a")["error_message"])
        self.assertEqual(lock.path.read_bytes(), b"unrelated")
        self.assertTrue(original.exists())
        self.assertEqual((moved / "repo" / "version.txt").read_text(), "V2")
        moved.rename(b.parent)
        self.manager.cleanup_workspace("a")
        self.archived("a")

    def test_R1_restore_workspace_and_repo(self):
        a, b = self.pair(stopped=True)
        before = dict(self.db.get("b"))
        files = snapshot(b.parent)
        for task, source in [("a", b.parent), ("c", b)]:
            if task == "c":
                a = Path(self.prepare(task).workspace_path)
            source.rename(a / "arbitrary-name")
            self.manager.cleanup_workspace(task)
            self.assertFalse(a.parent.exists())
            self.assertEqual(snapshot(b.parent), files)
            self.assertEqual(dict(self.db.get("b")), before)
            self.assertIsNone(self.history("b"))
            self.archived(task)
            note(recovered="repo" if source == b else "workspace", intact_files=len(files))
        self.assertEqual(self.stages("b").count("restored"), 2)
        self.manager.cleanup_workspace("b")

    def test_R1_occupied_destination_and_move_error(self):
        a, b = self.pair(stopped=True)
        for source in (b.parent, b):
            misplaced = source.rename(a / "displaced")
            source.mkdir()
            control = source / "existing"
            control.write_text("occupied")
            self.assert_refused("occupied destination")
            self.assertEqual(control.read_text(), "occupied")
            control.unlink()
            source.rmdir()
            with patch("environment.storage._move_exclusive", side_effect=PermissionError()):
                self.assert_refused("move error")
            self.assertTrue(misplaced.is_dir())
            misplaced.rename(source)
        self.manager.cleanup_workspace("a")
        self.manager.cleanup_workspace("b")

    def test_R1_ambiguous_or_unverified_owner(self):
        a, b = self.pair(stopped=True)
        displaced = b.parent.rename(a.parent / "nested")
        marker = displaced / ".workspace.json"
        data = marker.read_bytes()
        marker.write_bytes(b"{}")
        self.assert_refused("wrong marker")
        marker.write_bytes(data)
        self.db.update(self.db.get("b"), workspace_status="preparing")
        self.assert_refused("unknown state")
        self.db.update(self.db.get("b"), workspace_status="ready")
        original = self.manager.storage.check

        def reject_recheck(row, **kwargs):
            if row["task_id"] == "b":
                raise Failure("FILESYSTEM_ERROR", "injected post-move conflict")
            return original(row, **kwargs)

        files = snapshot(displaced)
        with patch.object(self.manager.storage, "check", reject_recheck), patch(
                "environment.storage._unlink") as unlink, self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("a")
        unlink.assert_not_called()
        self.assertEqual(snapshot(b.parent), files)
        self.assertTrue((a.parent / "control").is_file())
        self.assertEqual(self.db.get("a")["workspace_status"], "cleanup_failed")
        self.manager.cleanup_workspace("a")
        self.manager.cleanup_workspace("b")

    def test_R1_discard_uses_the_same_preflight(self):
        b = Path(self.prepare("b").workspace_path)
        expected = snapshot(b.parent)
        clock = Clock()
        manager = self.new_manager(clock=clock, sleep=clock.sleep)
        for operation, code in [("clone", "NETWORK_ERROR"), ("fetch", "VERSION_ERROR")]:
            moved = []

            def intercept(args, cwd, env, remaining, sample):
                if operation not in args:
                    return run_process(args, cwd, env, remaining, sample)
                if operation == "clone":
                    cwd = cwd / "repo"
                    cwd.mkdir(exist_ok=True)
                    feedback = b"connection reset by peer"
                else:
                    feedback = b"Server does not allow request for unadvertised object"
                (cwd / "control").write_text("intact")
                moved.append(b.rename(cwd / "other"))
                return CompletedProcess(args, 128, b"", feedback)

            with self.subTest(operation=operation), patch(
                    "environment.checkout.run_process", intercept), patch(
                    "environment.storage._unlink") as unlink, self.fails(code):
                self.prepare(operation, self.first, manager=manager)
            unlink.assert_not_called()
            row = self.db.get(operation)
            self.assertEqual(row["workspace_status"], "cleanup_failed")
            self.assertTrue(row["error_message"].startswith(code))
            self.assertIn("FILESYSTEM_ERROR [discard_clone]", row["error_message"])
            self.assertEqual((moved[0].parent / "control").read_text(), "intact")
            self.assertNotIn("full_clone", self.stages(operation))
            moved[0].rename(b)
            self.assertEqual(snapshot(b.parent), expected)
            manager.cleanup_workspace(operation)
            self.archived(operation, "failed")
        self.manager.cleanup_workspace("b")

    def test_R1_recursive_descent_rechecks_directory(self):
        a, b = self.pair()
        before = snapshot(b)
        inspected = self.manager.storage._inspect

        def swap(row, root):
            checked = inspected(row, root)
            b.rename(a / "appeared-late")
            return checked

        with patch.object(self.manager.storage, "_inspect", swap), self.fails("FILESYSTEM_ERROR"):
            self.manager.cleanup_workspace("a")
        (a / "appeared-late").rename(b)
        self.assertEqual(snapshot(b), before)
        self.manager.cleanup_workspace("a")
        self.manager.cleanup_workspace("b")

    def test_R1_preparing_repo_is_protected(self):
        a = Path(self.prepare("a").workspace_path)

        def during_clone(args, cwd, env, remaining, sample):
            if "clone" in args:
                self.assertEqual(self.db.get("b")["workspace_status"], "preparing")
                self.assertTrue(self.db.get("b")["repo_identity"])
                moved = (cwd / "repo").rename(a / "still-preparing")
                (moved / "partial").write_bytes(b"in progress")
                self.assert_refused("preparing repo")
                moved.rename(cwd / "repo")
                (cwd / "repo" / "partial").unlink()
            return run_process(args, cwd, env, remaining, sample)

        with patch("environment.checkout.run_process", during_clone):
            result = self.prepare("b")
        self.manager.cleanup_workspace("a")
        self.verified(result, self.latest, "V2")
        self.manager.cleanup_workspace("b")

    def test_R1_startup_does_not_archive_restored_owner(self):
        # Register B first so startup would encounter its missing home before A.
        b = Path(self.prepare("b").workspace_path)
        a = Path(self.prepare("a").workspace_path)
        saved = dict(self.db.get("b"))
        files = snapshot(b.parent)
        self.close_leases(self.manager)
        b.parent.rename(a / "misplaced")
        restarted = self.new_manager()
        self.archived("a")
        self.assertEqual(snapshot(b.parent), files)
        self.assertEqual(dict(self.db.get("b")), saved)
        self.assertIsNone(self.history("b"))
        restarted.cleanup_workspace("b")
