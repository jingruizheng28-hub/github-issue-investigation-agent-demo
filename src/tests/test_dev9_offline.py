import hashlib
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from environment.exploration import scope
from environment.sandbox import service
from phase2_runtime import resources
from phase2_benchmark.native import _native_diagnostic


class Mount(unittest.TestCase):
    def setUp(self):
        owner = next(c for c in vars(service).values() if isinstance(c, type)
                     and c.__module__ == service.__name__ and "_mount" in vars(c))
        self.worker = w = object.__new__(owner)
        self.repo = Path("repo")
        self.entry = "test_sample.py"
        self.stamps = {self.entry: (1, 2, 3), "dep.py": (2, 3, 4)}
        tree = NS(stamps=self.stamps.copy())
        snapshot = NS(task_id="one", commit_id="a"*40)
        w.workspaces = NS(_verified_trees={"one": (snapshot, tree)}, storage=Mock())
        w.data, w.report, w.engine, w.ledger, w.call = {}, Mock(), Mock(), Mock(), None
        w.execution = dict(task_id="one", execution_id="id", operation="RUN_TESTS", image_id="img")
        w.ledger.update.return_value = w.execution
        w._stage = w._authorize = Mock()
        self.deadline = service.Deadline(10, lambda: 0)
        self.enterContext(patch.object(scope, "verify_workspace", return_value=({}, self.repo)))
        self.enterContext(patch.object(scope, "_plain_file", side_effect=lambda p: self.stamps[p.name]))
        self.enterContext(patch.object(scope, "file_stamp", side_effect=lambda s: s))
        self.enterContext(patch.object(service, "check_modules"))
        self.open = self.enterContext(patch.object(Path, "open", return_value=io.BytesIO(b"")))

        def check(task, repo, remaining, **options):
            remaining()
            if options["tree"].stamps != self.stamps:
                raise OSError
            return {}
        self.mount = w.workspaces.storage.check_mount
        self.mount.side_effect = check

    def launch(self):
        w = self.worker
        workspace = w._mount("one", self.repo, self.deadline, self.entry)
        plan = NS(relative_path=self.entry, scoped=False, source_hash=hashlib.sha256(b"").hexdigest())
        w._run(self.repo, workspace, plan, self.deadline, self.deadline, Mock())

    def test_entry(self):
        self.stamps[self.entry] = (1, 9, 8)
        with self.assertRaises(service.Fault) as caught:
            self.launch()
        self.assertEqual(caught.exception.code, "SOURCE_CHANGED")
        self.assertIs(caught.exception.rejected, True)
        self.open.assert_not_called()
        self.worker.engine.create.assert_not_called()

    def test_dependency_mtime(self):
        self.stamps["dep.py"] = (2, 3, 5)
        with self.assertRaises(OSError):
            self.launch()
        self.worker.engine.create.assert_not_called()
        self.open.assert_not_called()

    def test_after_create(self):
        self.worker.engine.create.side_effect = lambda *args: self.stamps.update({"dep.py": (2, 3, 5)})
        with self.assertRaises(service.Fault) as caught:
            self.launch()
        self.assertEqual(caught.exception.code, "INVALID_MOUNT")
        self.assertEqual(self.mount.call_count, 2)
        self.worker.engine.start.assert_not_called()

    def test_clean(self):
        self.worker.entered = 0
        self.worker.report.configure_mock(started=True, started_at=1, final_at=2, exited_at=3,
                                          facts={"scope_verified": True})
        self.launch()
        self.assertEqual(self.mount.call_count, 2)
        self.open.assert_called_once()
        self.worker.engine.start.assert_called_once()

    def test_deadline(self):
        self.deadline = service.Deadline(0, lambda: 0)
        with self.assertRaises(service.Fault) as caught:
            self.launch()
        self.assertEqual(caught.exception.code, "TIME_LIMIT")


class Pages(unittest.TestCase):
    def setUp(self):
        self.names = ["test_first_page", "test_second_page"]
        self.group = g = "pagination_repro"
        self.card = dict(registration=dict(entry="check_pagination", id=g, required=self.names))
        self.groups = {g: dict(entry="check_pagination", cases=self.names)}
        self.test = NS(test_id=g, started=True, execution_status=NS(value="completed"),
                       test_outcome=NS(value="failed"), tests_run=2, exit_code=1,
                       truncated=False, citation_truncated=False)
        self.body = f"{g}　completed / failed　登记 2 例，运行 2 例。"
        rows = {}
        for i, name in enumerate(self.names):
            reason = (f"test check_pagination.py:24 GET https://catalog.test/items?page={i+1}&page_size={i+2}"
                      ' -> HTTP 422: {"missing":"limit"}')
            rows[i] = dict(test=name, category="failures", assertion_at=1.25+i,
                           terminal_at=1.5+i, sub_pass=0, sub_skip=0, reason=reason)
            self.body += f"\n失败　#{i+1} {name} {reason}"
        self.data = dict(task_id="one", execution_id="a"*32, commit_id="b"*40, workspace_id="ws",
                         operation="RUN_TESTS", image_id="img", group_id=g, start_source="supervisor.exec",
                         case_results=rows, scope_verified=True, ran_case_ids=self.names,
                         counts_complete=True, final_ran=2)

    def make(self, **changes):
        sandbox = Mock()
        sandbox.workspaces.manifest.return_value = NS(workspace_id="ws")
        sandbox.execute.return_value = NS(data=self.data | changes, started=True, duration_ms=3,
                                          status="completed", exit_code=1)
        link = Mock(closing=False, budget=NS(reserved_test_slots=1, model_calls=1), test_end=10)
        link.work_seconds.return_value = 5
        control = NS(tests_permitted=True, images=["img"], commit_id="b"*40)
        recorder = resources.Receipts(sandbox, link, control, allow_tests=True)
        with patch.object(resources, "plan_view", return_value=dict(selected=self.names)):
            recorder.execute("one", "RUN_TESTS", "img", NS(group_id=self.group), 3)
        return recorder.snapshot()[0]

    def facts(self, event, **payload):
        return _native_diagnostic("api", self.card, self.groups, self.test, event,
                                  json.dumps({"text": self.body} | payload))

    def test_new(self):
        event = self.make()
        self.assertIs(event["diagnostics_truncated"], False)
        self.assertNotIn("diagnostics_truncated", self.data)
        self.assertEqual(self.facts(event), {"two_422"})
        event["cases"][0]["assertion_at"] = 0
        self.assertEqual(self.facts(event), {"two_422"})

    def test_incomplete(self):
        for change in (dict(counts_complete=False), dict(scope_verified=False),
                       dict(start_source=None), dict(task_id="other"), dict(case_results={})):
            self.assertIsNot(self.make(**change).get("diagnostics_truncated"), False)

    def test_old_and_malformed(self):
        event = self.make(diagnostics_truncated=False)
        for key in ("diagnostics_truncated", "plan", "started", "final_cases"):
            self.assertFalse(self.facts({k: v for k, v in event.items() if k != key}))
        for flag in (None, True, 0, "", [], {}):
            self.assertFalse(self.facts(event | dict(diagnostics_truncated=flag)))
            self.assertFalse(self.facts(self.make(diagnostics_truncated=flag)))

    def test_stamps(self):
        event = self.make(diagnostics_truncated=False)
        row = event["cases"][0]
        for value in (True, False, -1, -0.1, None, "1", float("nan"), float("inf"), -float("inf")):
            row["assertion_at"] = value
            self.assertFalse(self.facts(event))
        del row["assertion_at"]
        self.assertFalse(self.facts(event))

    def test_unconfirmed(self):
        event = self.make(diagnostics_truncated=False)
        self.assertFalse(self.facts(event, text=self.body.splitlines()[0]))
        for key in ("truncated", "citation_truncated"):
            self.assertFalse(self.facts(event, **{key: True}))
            setattr(self.test, key, True)
            self.assertFalse(self.facts(event))
            setattr(self.test, key, False)
