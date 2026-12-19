"""Protocol, complete-scope grouping and task handoff fault injection."""
import base64
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from environment.discovery import groups, scan
from environment.discovery.events import Events
from environment.sandbox import DISCOVER, ExecutionPlan, Sandbox, SandboxResult
from environment.sandbox.model import Fault
from environment.sandbox.protocol import Transcript

from .catalog_support import CatalogManager, EnvironmentOperationError, GOOD, issue
from .support import SandboxCase, note
from .test_sandbox_execution import IMAGES


def root(name, directory="."):
    path = ("" if directory == "." else directory + "/") + name + ".py"
    return dict(start_dir=directory, top_level_dir=directory, pattern="test*.py",
                modules=[dict(path=path, name=name, import_root=directory, method="discover")])


def ready(module, *methods):
    return dict(path=module["path"], status="ready", stage="complete", sha256="1" * 64,
                cases=[module["name"] + ".Checks." + name for name in methods], count=len(methods))


def discovery_plan(roots):
    payload = json.dumps(dict(roots=roots, adapters=[], fallback=[], adapter_seconds=1)).encode()
    return ExecutionPlan((), discovery=payload)


OWNER = "1" * 32
OPEN = dict(seq=1, owner=OWNER, kind="open", at_us=0, budget_us={"repository": 6000000, "adapter": 980000})
START = dict(seq=2, owner=OWNER, kind="start", at_us=10, branch="repository", job=0, pid=11,
             grant_us=6000000, remaining=1, scheduled_us=0, retry=[])
RECORD = dict(seq=3, owner=OWNER, kind="record", at_us=200, branch="repository", job=0, pid=11,
              item=ready(root("test_x")["modules"][0], "test_ok"))


class EventChecks(unittest.TestCase):
    def test_D07_remaining_quota_example_and_no_unjustified_retry(self):
        payload = discovery_plan([root("test_1"), root("test_2"), root("test_3")]).discovery
        stream = Events(payload, OWNER)
        stream.consume(OPEN)
        stream.consume(dict(START, remaining=3, grant_us=2000000))
        stream.consume(dict(seq=3, owner=OWNER, kind="end", at_us=400000, branch="repository",
                            job=0, pid=11, stopped=True, status="timeout"))
        stream.consume(dict(START, seq=4, job=1, pid=12, scheduled_us=400000,
                            at_us=400001, grant_us=2800000, remaining=2))
        note(controlled_timeline=stream.timeline)
        with self.assertRaises(ValueError):
            stream.consume(dict(START, seq=5, job=0, at_us=400002, retry=["test_1.py"]))
        self.assertTrue(stream.invalid)

    def test_D09_invalid_attribution_order_shape_and_conflicts(self):
        plan = discovery_plan([root("test_x")])
        faults = [
            dict(seq=4), dict(pid=22), dict(owner="0" * 32), dict(job=1), dict(branch="adapter"),
            dict(at_us=6000005), dict(extra="field"), dict(item=dict(RECORD["item"], path="../test_x.py")),
            dict(item=dict(RECORD["item"], count=True)), dict(item=dict(RECORD["item"], count=2)),
            dict(item=dict(RECORD["item"], sha256="x")),
            dict(item=dict(RECORD["item"], cases=["test_other.Suite.test_any"])),
            dict(item=dict(RECORD["item"], cases=["test_x.Suite.test_" + "x" * 513])),
            dict(item=dict(RECORD["item"], stage="import")),
        ]
        for changes in faults:
            stream = Events(plan.discovery, OWNER)
            stream.consume(OPEN)
            stream.consume(START)
            with self.assertRaises(ValueError):
                stream.consume(dict(RECORD, **changes))
            self.assertFalse(stream.records)
        for conflict in (RECORD, dict(RECORD, seq=4, item=dict(RECORD["item"], sha256="2" * 64))):
            stream = Events(plan.discovery, OWNER)
            for e in (OPEN, START, RECORD):
                stream.consume(e)
            self.assertEqual(len(stream.records), 1)
            with self.assertRaises(ValueError):
                stream.consume(conflict)
            self.assertFalse(stream.records)
        note(malformed_rejected=len(faults), duplicate_rejected=True, conflict_revoked=True)

    def test_D09_half_record_fake_log_and_abrupt_channel(self):
        report = Transcript(DISCOVER)
        report.arguments(discovery_plan([root("test_x")]), OWNER)
        report.consume(b"B\n", 1)

        def line(event, tag=b"F", tail=b"\n"):
            return tag + base64.b64encode(json.dumps(event).encode() + tail) + b"\n"

        report.consume(line(OPEN), 2)
        report.consume(line(START), 3)
        report.consume(line(RECORD, tag=b"O"), 4)
        self.assertFalse(report.events.records)
        report.consume(line(RECORD, tail=b""), 5)
        self.assertFalse(report.events.records)
        report.consume(b"FCg==\n", 6)
        self.assertEqual(len(report.events.records), 1)
        report.consume(b"Few==\n", 7)
        with self.assertRaises(Fault):
            report.verify()
        summary = report.events.summary("error")
        self.assertEqual(summary["discovery_status"], "partial")
        note(abrupt=summary, half_accepted=False, forged_log_accepted=False)

    def test_D14_D15_only_exact_plans_merge_and_ids_are_order_independent(self):
        roots = [root("test_same", "one"), root("test_same", "two"), root("test_z", "z")]
        info = scan.PreScanResult("task", "w", "c", discovery_roots=roots)
        for r in roots:
            path = r["modules"][0]["path"]
            info.candidates[path] = scan.Candidate(path, ("standard",), 2, 0)
        records = [dict(branch="repository", seq=i + 1, job=index, retry=False,
                        item=ready(roots[index]["modules"][0], *ids))
                   for i, (index, ids) in enumerate(((0, ("test_a", "test_b")), (0, ("test_a", "test_b")),
                                                    (0, ("test_a", "test_c")), (1, ("test_a", "test_b")),
                                                    (2, ("test_invoices", "test_loans"))))]
        relevance = scan.Relevance(issue("test_invoices"))
        role = IMAGES["general"].image_id
        a, skipped = groups.groups(info, records, role, relevance)
        b, _ = groups.groups(info, reversed(records), role, relevance)
        self.assertFalse(skipped)
        self.assertEqual(len(a), 4)
        self.assertEqual([g.plan for g in a.values()], [g.plan for g in b.values()])
        self.assertNotEqual(a["repo_001"].plan.selected_case_ids, a["repo_002"].plan.selected_case_ids)
        self.assertNotEqual(a["repo_001"].plan.relative_path, a["repo_003"].plan.relative_path)
        self.assertIn("test_invoices", a["repo_004"].description)
        self.assertNotIn("test_loans", a["repo_004"].description)
        self.assertEqual(a["repo_004"].relevance, 3)
        note(input_groups=len(records), merged=len(a), order=[(i, g.description) for i, g in a.items()],
             reversed_equal=True)


class HandoffChecks(SandboxCase):
    def setUp(self):
        super().setUp()
        with patch("environment.sandbox.service.check_images", return_value=IMAGES.copy()):
            self.sandbox = Sandbox(self.manager)
        self.catalog = CatalogManager(self.manager, self.sandbox)

    def fake_discovery(self, task, operation, image, plan, timeout):
        self.assertNotIn(task, self.manager._busy)
        self.assertEqual(operation, DISCOVER)
        self.assertTrue(self.catalog.authorize(task, operation, image, plan))
        self.assertLessEqual(timeout, 8)
        roots = json.loads(plan.discovery)["roots"]
        records = [dict(branch="repository", job=i, retry=False, seq=i + 1, item=ready(
            r["modules"][0], "test_visible")) for i, r in enumerate(roots)]
        note(authorized=True, image_id=image, static_lease_closed=True, seconds=timeout, records=records)
        return SandboxResult("completed", True, 0, dict(discovery_status="completed", records=records), {}, 1)

    def test_D16_interruption_and_cleanup_before_publication(self):
        self.prepare({"test_catalog.py": GOOD}, "interrupted")
        with patch.object(self.sandbox, "execute", side_effect=self.fake_discovery), patch.dict(
                self.catalog._build.__globals__, groups=lambda *_: 1 / 0):
            with self.assertRaisesRegex(EnvironmentOperationError, "CATALOG_INTERRUPTED"):
                self.catalog.build_test_catalog("interrupted", issue())
        self.assertIsNone(self.catalog._tasks["interrupted"].groups)
        self.assertIsNone(self.catalog._tasks["interrupted"].discovery)
        with self.assertRaises(EnvironmentOperationError):
            self.catalog.lookup("interrupted", "repo_001")
        self.manager.cleanup_workspace("interrupted")
        self.prepare({"test_catalog.py": GOOD}, "late")

        def close_before_return(*args):
            result = self.fake_discovery(*args)
            self.manager.cleanup_workspace("late")
            return result

        with patch.object(self.sandbox, "execute", side_effect=close_before_return):
            with self.assertRaisesRegex(EnvironmentOperationError, "INVALID_TASK"):
                self.catalog.build_test_catalog("late", issue())
        self.assertFalse(self.catalog._tasks)
        self.assertFalse(self.manager._manifests)
        note(interrupted_table=None, late_result_rejected=True, live_tables=0, manifests=0)

    def test_D16_budget_and_prescan_failure_no_made_up_result(self):
        self.prepare({"test_catalog.py": GOOD}, "closed")
        with patch.object(self.manager, "_usable", return_value=0), patch.object(self.sandbox, "execute") as call:
            with self.assertRaisesRegex(EnvironmentOperationError, "NO_TIME"):
                self.catalog.build_test_catalog("closed", issue())
            call.assert_not_called()
        self.assertIsNone(self.catalog._tasks["closed"].result)
        self.manager.cleanup_workspace("closed")
        self.prepare({"test_ok.py": GOOD, "csv_bad.py": b"\xff"}, "partial")
        with patch.object(self.manager, "_usable", return_value=4.0), patch.object(
                self.sandbox, "execute", side_effect=self.fake_discovery) as execute:
            entries = self.catalog.build_test_catalog("partial", issue())
        self.assertEqual([e.test_id for e in entries], ["repo_001"])
        self.assertGreater(execute.call_args.args[-1], 3.0)
        self.assertLessEqual(execute.call_args.args[-1], 3.2)
        self.assertEqual(self.catalog._tasks["partial"].result.data["discovery_status"], "partial")
        note(no_time_created=False, prescan_gap_propagated=True, usable=4, reserve=0.8)

    def test_D17_changed_snapshot_image_and_bad_binding_before_publication(self):
        self.prepare({"test_catalog.py": GOOD})
        with patch.object(self.sandbox, "execute", side_effect=self.fake_discovery):
            self.catalog.build_test_catalog("fixture", issue())
        state = self.catalog._tasks["fixture"]
        plan = self.catalog.lookup("fixture", "repo_001").plan
        for field in ("commit_id", "workspace_id"):
            wrong = replace(state.snapshot, **{field: "0" * len(getattr(state.snapshot, field))})
            with patch.dict(self.manager._manifests, fixture=wrong):
                with self.assertRaises(EnvironmentOperationError):
                    self.catalog.lookup("fixture", "repo_001")
                rejected = self.invoke(plan=plan, image_id=state.image_id)
                self.assertEqual((rejected.status, rejected.started), ("rejected", False))
        rejected = self.invoke(plan=plan, image_id=IMAGES["web"].image_id)
        self.assertEqual((rejected.status, rejected.started), ("rejected", False))
        with patch.dict(self.sandbox.images, {}, clear=True):
            with self.assertRaises(EnvironmentOperationError):
                self.catalog.lookup("fixture", "repo_001")
        self.assertIsNone(self.execution())
        bad = dict(branch="adapter", job=0, retry=False, seq=1, item=dict(status="ready"))
        table, skipped = groups.groups(state.scan, [bad], state.image_id, scan.Relevance(issue()))
        self.assertFalse(table)
        self.assertEqual(skipped, [dict(seq=1, reason="UNVERIFIED_SCOPE")])
        note(changed_commit_rejected=True, changed_workspace_rejected=True, changed_image_rejected=True,
             before_registration=skipped)

    def test_D18_offline_initialization_retains_diagnosis(self):
        self.prepare({"test_a.py": GOOD})
        images = {k: replace(v, image_id=None, error_code="ENGINE_OFFLINE") for k, v in IMAGES.items()}
        with patch.dict(self.sandbox.images, images), patch.object(self.sandbox, "execute") as execute:
            with self.assertRaisesRegex(EnvironmentOperationError, "ENGINE_OFFLINE"):
                self.catalog.build_test_catalog("fixture", issue())
            execute.assert_not_called()
        self.assertIsNone(self.catalog._tasks["fixture"].result)
        self.assertEqual(self.catalog._tasks["fixture"].scan.status, "failed")
        self.catalog.cleanup_workspace("fixture")
        self.assertFalse(self.catalog._tasks)
        self.assertFalse(self.manager._manifests)
        note(code="ENGINE_OFFLINE", execution=False, mapping=False, cleaned=True)
