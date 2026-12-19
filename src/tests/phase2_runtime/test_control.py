"""Offline admission, release and denial tests. Never enter the real model path."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from agent import GitHubIssueError
from tests.fakes import FakeIssueClient, ISSUE, REPO, SHA

from phase2_runtime.__main__ import main
from phase2_runtime.admission import (Target, _manifest, authorization, check_origins, preflight)
from phase2_runtime.runner import CheckedIssue, _record, _terminal
from phase2_runtime.safety import (Blocked, decode, encode, excerpt, plain, public, put,
                                   read, safe_path, same, signals, unsafe)
from phase2_runtime.verification import verify
from .support import Boundary, CONTROL, GROUP, RID, TID, policy, temporary


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(temporary()))

    def file(self, obj, name="control.json"):
        put(self.folder, name, encode(obj))
        return self.folder / name

    def test_control_is_separate_from_request(self):
        grant = authorization(self.file(policy()))
        self.assertEqual(grant, CONTROL)
        grant.check(Target(REPO, ISSUE))
        self.assertFalse(Target(REPO, ISSUE).allow_tests)
        with self.assertRaises(Blocked):
            replace(grant, tests_permitted=False).check(Target(REPO, ISSUE, SHA, True))
        for value in (1, "yes", {}, None):
            with self.assertRaises(Blocked):
                grant.check(Target(REPO, ISSUE, SHA, value))

    def test_operator_denials(self):
        for i, (field, value) in enumerate(dict(scope="external", provider="other",
                    environment_permitted=False, transfer_permitted=False, charges_permitted=1,
                    tests_permitted="yes", batch_id="forbidden", scenario="forbidden",
                    issue_number=True, images=[], model="invalid/path", commit_id="short",
                    pr6="unreviewed").items()):
            with self.subTest(field=field), self.assertRaises(Blocked):
                authorization(self.file(dict(policy(), **{field: value}), f"bad{i}.json"))

    def test_unsupported_target(self):
        for repo, issue, sha in ((REPO, ISSUE.replace("parser", "other"), SHA),
                                 (REPO, ISSUE + "?x", SHA), (REPO + "/../other", ISSUE, SHA),
                                 (REPO, ISSUE, "main"), (REPO, ISSUE, "a"*40),
                                 (REPO, ISSUE.replace("7", "8"), SHA)):
            with self.assertRaises(Blocked):
                CONTROL.check(Target(repo, issue, sha))

    def test_issue_source_must_be_bound_and_unchanged(self):
        source = FakeIssueClient()
        checked = CheckedIssue(source, CONTROL)
        actual = checked.fetch_issue(ISSUE, timeout=5)
        self.assertTrue(checked.verified)
        self.assertEqual(source.calls, [(ISSUE, 5)])
        for data in (dict(body="modified"), dict(title="other"), dict(issue_number=2),
                     dict(html_url=ISSUE[:-1]+"2"), dict(repository_full_name="other/project")):
            with self.assertRaises(Blocked):
                CONTROL.check_issue(replace(actual, **data))

    def test_github_failure_code_only(self):
        client = FakeIssueClient()
        client.error = GitHubIssueError("UNIT_CANARY")
        client.error.status_code = 429
        issues = CheckedIssue(client, CONTROL)
        with self.assertRaises(GitHubIssueError):
            issues.fetch_issue(ISSUE, timeout=1)
        self.assertFalse(issues.verified)
        self.assertEqual(issues.status_code, 429)

    def test_controlled_file_names_and_scopes(self):
        text = "f"*64 + "  "
        for i, names in enumerate([["agent/runtime.py"], ["../outside"], ["config/defaults.toml"],
                                   ["phase2_runtime/x.py", "phase2_runtime/X.py"],
                                   ["environment/other.py"]]):
            d = self.folder / str(i)
            d.mkdir()
            put(d, "files.sha256", "".join(text + name + "\n" for name in names).encode())
            with self.assertRaises(Blocked):
                _manifest(d/"files.sha256", "pr7")
        put(self.folder, "files.sha256", (text+"phase2_runtime/lifecycle.py\n").encode())
        _, files = _manifest(self.folder/"files.sha256", "pr7")
        self.assertEqual(list(files), ["phase2_runtime/lifecycle.py"])

    def test_wrong_baseline_before_import(self):
        meta = self.file({"files": {}}, "INITIAL-COMBINED.json")
        result = preflight(meta, meta, meta)
        self.assertIn("baseline_changed", result["gaps"])
        self.assertEqual(result["step_4b_external"], "closed")

    def test_foreign_module_path(self):
        fake = Mock(__file__=str(self.folder / "runtime.py"))
        with patch.dict(sys.modules, {"agent.runtime": fake}), self.assertRaises(Blocked):
            check_origins()
        check_origins()

    def test_help_and_flags_are_inert_and_never_echo_invalid_values(self):
        for args in (["--help"], ["check", "--help"], ["run", "--help"], ["verify", "--help"],
                     ["compare-import", "--help"], ["run", "--bad", "UNIT_CANARY"]):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out), self.assertRaises(SystemExit) as e:
                main(args)
            self.assertEqual(e.exception.code, 0 if "--help" in args else 2)
            self.assertNotIn("UNIT_CANARY", out.getvalue())

    def test_check_is_offline_and_blocked_without_manifests(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["check"]), 2)
        self.assertIn("pr6_manifest_required", json.loads(out.getvalue())["gaps"])

    def test_run_cannot_reach_services_with_missing_inputs(self):
        ctl = self.file(dict(policy(), charges_permitted=False))
        args = ["run", "--repo-url", REPO, "--issue-url", ISSUE, "--output", str(self.folder),
                "--data-dir", str(self.folder), "--baseline", "INITIAL-COMBINED.json",
                "--pr6-manifest", "files.sha256", "--pr7-manifest", "files.sha256",
                "--control", str(ctl)]
        out = io.StringIO()
        with redirect_stdout(out), patch("phase2_runtime.runner._services") as service:
            self.assertEqual(main(args), 2)
        self.assertEqual(json.loads(out.getvalue())["reason"], "missing_charges_permitted")
        service.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [ctl])

    def test_no_overwrite_or_traversal_and_no_duplicate_keys(self):
        path = self.file({"count": 1})
        with self.assertRaises(FileExistsError):
            self.file({"count": 2})
        self.assertEqual(decode(read(path)), {"count": 1})
        with self.assertRaises(Blocked):
            plain(self.folder / ".." / "bad")
        with self.assertRaises(Blocked):
            read(path, 1)
        for bad in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}'):
            with self.assertRaises(Blocked):
                decode(bad)
        self.assertFalse(same(0, False))

    def test_synthetic_sensitive_values(self):
        for text in ("api_key=UNIT_CANARY", "Authorization: Bearer UNIT_CANARY",
                     "-----BEGIN PRIVATE KEY-----\nUNIT_CANARY", "TOKEN = UNIT_CANARY",
                     "C:\\private\\value", "/home/developer/UNIT_CANARY",
                     "https://name:UNIT_CANARY@site.invalid", "sample@site.invalid"):
            self.assertTrue(unsafe(text))
            self.assertNotIn("UNIT_CANARY", excerpt(text))
            with self.assertRaises(Blocked):
                public({"rows": [{"text": text}]})
        self.assertEqual(signals("tests_run=422, duration_ms=422"), [])
        self.assertEqual(signals("HTTP 422 (missing) HTTP 422 HTTP/1.1 200"), ["200", "422"])
        self.assertFalse(safe_path(".env.json"))


class Shutdown(unittest.TestCase):
    def test_switch_cannot_get_new_fifteen_seconds(self):
        b = Boundary()
        t = b.create()
        b.repo.before_test.side_effect = lambda _: setattr(b, "now", b.now + 2.375)
        left = []
        def run(tid, test_id, seconds):
            left.append(b.link.work_seconds(tid))
            return b.env.run_result
        b.env.run_tests = run
        b.rt.run_registered_test(t, GROUP)
        self.assertEqual(left, [12.625])
        self.assertGreater(b.link.work_seconds(TID), 90)
        b.port.finish()

    def test_switch_exhausts_window_no_dispatch(self):
        b = Boundary()
        t = b.create()
        b.repo.before_test.side_effect = lambda _: setattr(b, "now", b.now + 15)
        b.rt.run_registered_test(t, GROUP)
        self.assertFalse(b.port.tests[0]["dispatched"])
        self.assertEqual(t.budget.consumed_test_runs, 0)
        b.port.finish()

    def test_shared_cleanup_deadline_and_idempotent_close(self):
        b = Boundary()
        b.create()
        b.repo.close_task.side_effect = lambda _: setattr(b, "now", b.now + 6.125)
        remaining = []
        b.env.cleanup_workspace = lambda tid: remaining.append(b.link.cleanup_seconds(tid))
        b.port.cleanup_workspace(TID)
        b.port.cleanup_workspace(TID)
        b.port.finish()
        self.assertEqual(remaining, [13.875])
        self.assertEqual(b.port.cleanup["elapsed_ms"], 6125)
        b.repo.close_task.assert_called_once()

    def test_close_cancellation_and_database_failure(self):
        for exc in (asyncio.CancelledError(), KeyboardInterrupt(), RuntimeError()):
            b = Boundary()
            b.create()
            b.repo.close_task.side_effect = exc
            b.ledger.finish.side_effect = OSError()
            b.port.finish()
            self.assertFalse(b.link.active)
            self.assertTrue(b.port.cleanup["pending"])
            self.assertFalse(b.env.cleanup_calls)

    def test_early_failure_still_sealed_without_report(self):
        b = Boundary(False)
        b.issues.error = GitHubIssueError("UNIT_CANARY")
        with self.assertRaises(Exception):
            b.create()
        b.port.finish()
        with temporary() as root:
            folder = Path(root)/RID
            folder.mkdir()
            start = dict(run_id=RID, task_id=TID, schema_version=1, issue_number=7,
                         approved_commit=SHA, allow_tests=False)
            put(folder, "started.json", encode(start))
            result = _record(folder, start, b.target, CONTROL, preflight()["versions"], b.link,
                             None, None, b.port, [], [], [], None, None, {}, "fetch_issue", None)
            self.assertNotEqual(result["outcome"], "consistent")
            self.assertFalse((folder / "report.json").exists())
            self.assertIsNone(verify(folder)["report_valid"])
            self.assertNotIn(b"UNIT_CANARY", b"".join(p.read_bytes() for p in folder.iterdir()))

    def test_deadline_terminal_state(self):
        b = Boundary()
        t = b.create()
        b.remaining(0)
        _terminal(t, None, "interrupted")
        self.assertEqual(t.status.value, "timed_out")
        b.port.finish()
