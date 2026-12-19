import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tests.fakes import REPO

from environment import WorkspaceConfig
from environment.checkout import Checkout, _environment, parse_head
from environment.diagnostics import Failure
from environment.registry import Registry
from environment.storage import tree_bytes
from .support import WorkspaceCase, note


class Units(WorkspaceCase):
    def test_U01_invalid_inputs_and_local_config(self):
        bad_urls = [
            "http://github.com/example/parser", "file:///C:/example", str(self.source),
            "https://user:secret@github.com/example/parser", REPO + "?token=secret",
            REPO + "#ref", REPO + "/issues/1", REPO + "/../other",
            "https://github.com.example.net/a/b", "https://github.com/a/..", None,
        ]
        with patch("environment.checkout.run_process") as run:
            for url in bad_urls:
                with self.subTest(url=url), self.fails("INVALID_INPUT"):
                    self.manager.prepare_workspace("task", url, None)
            for version in ("", "HEAD", "v2.0", "a" * 7, "g" * 40, "a" * 41, 1):
                with self.subTest(version=version), self.fails("INVALID_INPUT"):
                    self.prepare(version=version)
            for task in ("", "  ", None, [], 2):
                with self.subTest(task=task), self.fails("INVALID_INPUT"):
                    self.prepare(task)
            run.assert_not_called()
        self.assertFalse(self.db.current())
        self.assertFalse(list(self.root.iterdir()))
        with self.assertRaises(ValueError):
            WorkspaceConfig(self.tmp, keep_workspace=True, trusted_debug_tasks="task")
        with patch.dict(os.environ, GITHUB_TOKEN="test-only", GIT_ASKPASS="unused",
                        GIT_CONFIG_COUNT="4", GIT_DIR="unused", HTTP_PROXY="unused"):
            env = _environment(self.tmp, "https")
            self.assertTrue({"GITHUB_TOKEN", "GIT_ASKPASS", "GIT_CONFIG_COUNT", "GIT_DIR",
                             "HTTP_PROXY"}.isdisjoint(env))
            self.assertEqual(env["HOME"], str(self.tmp))
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        with patch("environment.config._LOCAL", self.tmp / "no-settings"), patch.dict(
                os.environ, {"LOCALAPPDATA": str(self.tmp)}, clear=True):
            self.assertEqual(WorkspaceConfig().data_dir, self.tmp / "IssueAgent")
            os.environ["ISSUE_AGENT_DATA_DIR"] = str(self.guard)
            with self.fails("FILESYSTEM_ERROR"):
                self.new_manager(WorkspaceConfig())
            self.assertFalse((self.tmp / "IssueAgent").exists())

    def test_U02_independent_path_and_external_marker(self):
        self.versions()
        task = "../same:task/甲"
        result = self.prepare(task)
        path = Path(result.workspace_path)
        self.assertEqual(path.parent.parent, self.root)
        self.assertRegex(path.parent.name, "^[a-f0-9]{32}$")
        self.assertEqual(path.name, "repo")
        row = self.db.get(task)
        marker = json.loads((path.parent / ".workspace.json").read_bytes())
        self.assertEqual(marker, dict(task_id=task, workspace_id=path.parent.name,
                                      created_by="issue-agent", created_at=row["created_at"]))
        self.assertFalse((path / ".workspace.json").exists())
        self.manager.cleanup_workspace(task)

    def test_U03_schema_and_repeat_initialization(self):
        self.versions()
        self.prepare()
        saved = dict(self.db.get("task"))
        other = Registry(self.db.path)
        self.assertEqual(saved, dict(other.get("task")))
        self.assertEqual(self.db.path, self.config.data_dir / "database" / "agent.db")
        with other.transaction() as conn:
            for table in ("workspaces", "workspace_history"):
                columns = {c["name"]: c for c in conn.execute(f"PRAGMA table_info({table})")}
                self.assertTrue(columns["task_id"]["pk"])
                self.assertTrue(columns["repo_url"]["notnull"])
            for field in ["commit_id=NULL", "commit_id='abc'", "resolved_default_branch=''",
                          "workspace_status='cleaned'", "workspace_size_bytes=-1"]:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE workspaces SET " + field)
        self.manager.cleanup_workspace("task")
        Registry(self.db.path)
        self.archived()

    def test_U04_preparing_then_ready(self):
        _, sha = self.versions()
        prepare = Checkout.prepare

        def observe(checkout):
            row = self.db.get("task")
            self.assertEqual(row["workspace_status"], "preparing")
            self.assertIsNone(row["commit_id"])
            self.assertIsNone(row["preparation_status"])
            note(state="preparing", commit=row["commit_id"])
            prepare(checkout)

        with patch.object(Checkout, "prepare", observe):
            result = self.prepare()
        self.verified(result, sha)
        self.manager.cleanup_workspace("task")

    def test_U05_concurrent_and_archived_duplicates(self):
        self.versions()
        other = self.new_manager()
        prepare = Checkout.prepare
        registered, proceed = threading.Event(), threading.Event()
        results = []

        def pause(checkout):
            registered.set()
            self.assertTrue(proceed.wait(5))
            prepare(checkout)

        with patch.object(Checkout, "prepare", pause):
            thread = threading.Thread(target=lambda: results.append(self.prepare()))
            thread.start()
            try:
                self.assertTrue(registered.wait(5))
                before = dict(self.db.get("task"))
                with self.fails("DUPLICATE_TASK"):
                    self.prepare(manager=other)
                self.assertEqual(before, dict(self.db.get("task")))
            finally:
                proceed.set()
                thread.join(25)
        self.assertEqual(len(results), 1)
        path = Path(results[0].workspace_path)
        before = dict(self.db.get("task"))
        with self.fails("DUPLICATE_TASK"):
            self.prepare()
        self.assertEqual(before, dict(self.db.get("task")))
        self.assertTrue(path.is_dir())
        self.manager.cleanup_workspace("task")
        history = dict(self.archived())
        with self.fails("DUPLICATE_TASK"):
            self.prepare(manager=other)
        self.assertEqual(history, dict(self.history()))
        self.assertFalse(list(self.root.iterdir()))

    def test_U06_default_branch_requires_both_head_facts(self):
        sha = "a" * 40
        branch = b"ref: refs/heads/develop\tHEAD\n"
        head = f"{sha}\tHEAD\n".encode()
        self.assertEqual(parse_head(branch + head), ("develop", sha))
        for data in (b"", branch, head, branch + head + head, branch + branch + head,
                     b"ref: refs/tags/v1\tHEAD\n" + head, branch + b"deadbee\tHEAD\n"):
            with self.assertRaisesRegex(Failure, "HEAD"):
                parse_head(data)

    def test_U07_case_insensitive_sha_and_head_mismatch(self):
        first, second = self.versions()
        result = self.prepare("good", first.upper())
        self.verified(result, first)
        self.assertEqual(result.requested_version, first.upper())
        real = Checkout._run

        def mismatch(checkout, stage, args, timeout):
            actual = real(checkout, stage, args, timeout)
            return first if stage == "verify" else actual

        with patch.object(Checkout, "_run", mismatch), self.fails("VERSION_ERROR"):
            self.prepare()
        self.assertNotIn("ready", self.stages())
        self.assertEqual(self.archived(status="failed")["commit_id"], first)
        self.assertNotEqual(first, second)
        self.manager.cleanup_workspace("good")

    def test_U08_active_access_and_state_transitions(self):
        self.versions()
        changes = []
        real = self.db.update

        def observe(*args, **kwargs):
            updated = real(*args, **kwargs)
            changes.append(updated["workspace_status"])
            return updated

        with patch.object(self.db, "update", observe):
            result = self.prepare()
            with self.manager.use_workspace("task") as path:
                self.assertEqual(str(path), result.workspace_path)
                with self.fails("FILESYSTEM_ERROR"):
                    self.manager.cleanup_workspace("task")
                self.assertTrue(path.is_dir())
            with self.assertRaisesRegex(PermissionError, "reader"):
                with self.manager.use_workspace("task"):
                    raise PermissionError("reader")
            self.manager.cleanup_workspace("task")
            with self.fails("FILESYSTEM_ERROR"):
                with self.manager.use_workspace("task"):
                    self.fail("closed workspace")
            with self.fails("VERSION_ERROR"):
                self.prepare("bad", "b" * 40)
        self.assertIn("ready", changes)
        self.assertIn("failed", changes)
        self.assertIn("cleaning", changes)
        self.archived("bad", "failed")
        note(transitions=changes)

    def test_U09_history_metadata(self):
        first, _ = self.versions()
        result = self.prepare(version=first)
        current = self.db.get("task")
        size = tree_bytes(Path(result.workspace_path).parent)
        self.manager.cleanup_workspace("task")
        history = self.archived()
        for field in ("task_id", "commit_id", "requested_version", "resolved_default_branch",
                      "repo_url", "created_at", "preparation_duration_ms", "workspace_size_bytes"):
            self.assertEqual(history[field], current[field])
        self.assertNotIn("workspace_path", history.keys())
        self.assertEqual(history["workspace_size_bytes"], size)
        start, end = (datetime.fromisoformat(history[f]) for f in ("created_at", "cleaned_at"))
        self.assertEqual(start.utcoffset(), timedelta())
        self.assertEqual(end.utcoffset(), timedelta())
        self.assertGreaterEqual(end, start)
        self.assertGreaterEqual(history["duration_ms"], history["preparation_duration_ms"])
        self.assertNotIn(str(self.tmp), str(dict(history)))

    def test_U10_repeated_and_unknown_cleanup(self):
        self.versions()
        self.prepare()
        for _ in range(3):
            self.manager.cleanup_workspace("task")
        self.manager.cleanup_workspace(str(self.guard))
        self.archived()
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM workspace_history").fetchone()[0], 1)
        self.check_guard()
