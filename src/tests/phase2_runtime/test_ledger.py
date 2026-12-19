"""B #14 SQLite and typed receipt interface checks. No engine or model is started."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from environment.registry import Registry, now
from environment.sandbox.model import ExecutionPlan, SandboxResult
from environment.workspace import Manifest
from shared import WorkspaceResult
from tests.fakes import REPO, SHA

from phase2_runtime.admission import versions
from phase2_runtime.lifecycle import BudgetLink
from phase2_runtime.resources import (ApprovedEngine, Ledger, PROBE_SHA, Receipts, cleanup_outcome)
from phase2_runtime.safety import Blocked, encode
from phase2_runtime.trace import audit_snapshot
from phase2_runtime.verification import _identity, _permission, _sandbox, _settlement
from .support import Boundary, CONTROL, GROUP, IMAGE, RID, TID, temporary

WID, DID, EID = "7" * 32, "8" * 32, "9" * 32
PIN = Manifest(TID, WID, SHA, ("test_import_probe.py",))


def receipt(discovery=True, **changes):
    data = dict(task_id=TID, workspace_id=WID, commit_id=SHA, image_id=IMAGE,
                start_source="supervisor.exec", timings_ms={"cleanup": 78}, cleanup="released",
                cleanup_budget_ms=1980, execution_id=DID if discovery else EID,
                operation="DISCOVER" if discovery else "RUN_TESTS",
                group_id=None if discovery else GROUP)
    if discovery:
        marker = dict(path="test_import_probe.py", status="ready", count=1, sha256=PROBE_SHA,
                      cases=["test_import_probe.ImportProbe.test_marker_observed"], stage="complete")
        data.update(discovery_status="completed", records=[dict(branch="repository", item=marker)])
    else:
        data.update(case_results={0: dict(category="failures", assertion_at=1.4),
                                  1: dict(category="passed")}, scope_verified=True,
                    ran_case_ids=["x", "y"], counts_complete=True, final_ran=2)
    data.update(changes)
    return SandboxResult("completed", True, 0 if discovery else 1, data, {"stderr": "CANARY"}, 17)


class ReceiptsTest(unittest.TestCase):
    def setUp(self):
        self.link = BudgetLink(TID, lambda: 5.0)
        self.link.allocate()
        self.link.clock()
        self.service = Mock()
        self.service.workspaces.manifest.return_value = PIN
        self.receipts = Receipts(self.service, self.link, CONTROL, allow_tests=True)

    def discover(self, **data):
        self.service.execute.return_value = receipt(**data)
        return self.receipts.execute(TID, "DISCOVER", IMAGE, ExecutionPlan(()), 5)

    def test_probe_precedes_create_and_is_scoped_to_pinned_images(self):
        raw = Mock()
        raw.probe.return_value = {"package": "_issue_agent_runtime"}
        engine = ApprovedEngine(raw, CONTROL.images)
        with self.assertRaises(Blocked):
            engine.probe("other", "sha256:" + "0"*64, 3)
        with self.assertRaises(Blocked):
            engine.create({"image_id": IMAGE}, None, (), 3)
        raw.create.assert_not_called()
        raw.probe.assert_not_called()
        engine.probe("general", IMAGE, 3)
        verified = {"image_id": IMAGE}
        engine.create(verified, None, (), 3)
        raw.create.assert_called_once_with(verified, None, (), 3)
        self.assertIs(engine.identity(3), raw.identity.return_value)

    def test_module_evidence_and_registration_have_distinct_status(self):
        result = self.discover()
        self.assertIs(result, self.service.execute.return_value)
        result.data.update(discovery_status="failed", prescan_status="partial")
        event, = self.receipts.snapshot()
        self.assertTrue(event["marker_seen"])
        self.assertEqual(event["discovery_status"], "completed")
        self.assertEqual(event["catalog_discovery_status"], "failed")
        self.assertNotIn(b"CANARY", encode(event))
        self.assertNotIn(b"test_import_probe", encode(event))

    def test_wrong_task_workspace_commit_group_or_image(self):
        for field in ("task_id", "workspace_id", "commit_id", "group_id", "image_id", "operation"):
            self.discover(**{field: "alien"})
            event = self.receipts.snapshot()[-1]
            self.assertFalse(event["attributed"], field)
            self.assertIsNone(event["execution_id"])
            self.assertNotIn("started", event)
            self.assertNotIn("marker_seen", event)

    def test_without_exact_grant_or_slot_no_dispatch(self):
        for service in (Receipts(self.service, self.link, CONTROL, allow_tests=False),
                        Receipts(self.service, self.link, replace(CONTROL, tests_permitted=False),
                                 allow_tests=True)):
            with self.assertRaises(Blocked):
                service.execute(TID, "DISCOVER", IMAGE, ExecutionPlan(()), 2)
        for tid, op, image in (("x", "DISCOVER", IMAGE), (TID, "RUN_TESTS", IMAGE),
                               (TID, "OTHER", IMAGE), (TID, "DISCOVER", "other")):
            with self.assertRaises(Blocked):
                self.receipts.execute(tid, op, image, ExecutionPlan(()), 2)
        self.service.execute.assert_not_called()

    def test_current_task_reservation_and_clock_cutoff(self):
        b = Boundary()
        task = b.create()
        self.receipts.link = b.link
        plan = ExecutionPlan(("a",), group_id=GROUP)
        self.service.execute.return_value = receipt(False)
        b.link.test_end = b.now + 0.9
        with self.assertRaises(Blocked):
            self.receipts.execute(TID, "RUN_TESTS", IMAGE, plan, 15)
        task.budget.reserve_test_slot()
        self.receipts.execute(TID, "RUN_TESTS", IMAGE, plan, 15)
        self.assertAlmostEqual(self.service.execute.call_args.args[-1], 0.9)
        task.budget.settle_test_slot(started=True)
        self.assertEqual(self.receipts.snapshot()[0]["assertions"], 1)
        b.port.finish()


class LedgerData(unittest.TestCase):
    """Exercise the actual registry API on temporary, artificial rows only."""

    def setUp(self):
        self.root = Path(self.enterContext(temporary()))
        self.registry = Registry(self.root / "ledger.db")
        self.ws = SimpleNamespace(registry=self.registry,
                                  storage=SimpleNamespace(directory=lambda key: self.root / key))
        self.ledger = Ledger(self.ws, CONTROL)
        self.ledger.before_prepare(TID)
        repo = self.root / WID / "repo"
        self.result = WorkspaceResult(TID, str(repo), SHA, "main", SHA)
        row = self.registry.reserve(TID, REPO, SHA, repo, 0.1, lock_identity="lease")
        self.row = self.registry.update(row, directory_identity="folder", repo_identity="repo",
                                        preparation_status="succeeded", workspace_status="ready",
                                        commit_id=SHA, resolved_default_branch="main")

    def register(self, *, operation="DISCOVER", released=True, pending=0, started=True,
                 workspace=WID, commit=SHA, task_id=TID, image=IMAGE):
        is_test = operation == "RUN_TESTS"
        stamp = now()
        with self.registry.transaction(write=True) as db:
            db.execute("""INSERT INTO sandbox_executions (
                execution_id,task_id,workspace_id,commit_id,engine_id,image_id,operation,group_id,
                container_id,create_pending,phase,registered_at,finished_at,status,started,exit_code,
                verification,released_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (EID if is_test else DID, task_id, workspace, commit, "not-a-real-engine", image,
                 operation, GROUP if is_test else None, "container", pending, "finished", stamp, stamp,
                 "completed", started, int(is_test), "supervisor.exec", stamp if released else None))

    def facts(self):
        return dict(self.ledger.finish(TID, True), exploration_closed=True, workspace_closed=True,
                    pending=False, sdk_pending=False)

    def archive(self):
        closed = self.registry.update(self.row, workspace_status="cleaning", repo_removed=1, removed=1)
        self.registry.archive(closed, "lease")
        with self.registry.transaction() as db:
            return db.execute("SELECT * FROM pending_cleanup WHERE task_id=?", (TID,)).fetchone()

    def test_actual_archive_pending_lock_and_release(self):
        self.ledger.pin(self.result, PIN)
        self.ledger.before_test(TID)
        self.register()
        self.register(operation="RUN_TESTS")
        self.assertFalse(cleanup_outcome(self.facts()))
        lock = self.archive()
        self.assertFalse(cleanup_outcome(self.facts()))
        self.registry.finish_lock_attempt(lock, None)
        facts = self.facts()
        self.assertTrue(cleanup_outcome(facts))
        self.assertEqual(len(facts["executions"]), 2)
        for field in ("workspace_active", "pinned", "workspace_closed", "workspace_removed",
                      "pending_locks", "sdk_pending", "archived", "prepare_attempted", "pending"):
            self.assertIsNot(cleanup_outcome(dict(facts, **{field: None})), True, field)
        with self.assertRaises(Blocked):
            self.ledger.before_prepare(TID)

    def test_archive_with_remaining_directory_is_not_removal_proof(self):
        self.ledger.pin(self.result, PIN)
        self.registry.finish_lock_attempt(self.archive(), None)
        (self.root / WID).mkdir()
        self.assertFalse(cleanup_outcome(self.facts()))

    def test_pending_container_prevents_test(self):
        self.ledger.pin(self.result, PIN)
        self.register(released=False)
        with self.assertRaises(Blocked):
            self.ledger.before_test(TID)
        self.assertFalse(self.facts()["executions"][0]["released"])

    def test_unconfirmed_late_create_prevents_test_even_with_release_stamp(self):
        self.ledger.pin(self.result, PIN)
        self.register(pending=1)
        with self.assertRaises(Blocked):
            self.ledger.before_test(TID)
        self.assertFalse(self.facts()["executions"][0]["released"])

    def test_wrong_workspace_from_ledger_quarantined(self):
        self.ledger.pin(self.result, PIN)
        self.register(workspace="another")
        with self.assertRaises(Blocked):
            self.ledger.finish(TID, True)

    def test_foreign_rows_do_not_enter_audit(self):
        self.ledger.pin(self.result, PIN)
        self.register(task_id="foreign", workspace="elsewhere")
        self.assertFalse(self.facts()["executions"])

    def test_duplicate_preparation_wrong_pin_or_cleanup_target(self):
        for item in ({"commit_id": "f"*40}, {"workspace_path": "bad"},
                     {"resolved_default_branch": "else"}, {"requested_version": None}):
            with self.assertRaises(Blocked):
                self.ledger.pin(replace(self.result, **item), PIN)
        with self.assertRaises(Blocked):
            self.ledger.before_prepare(TID)
        with self.assertRaises(Blocked):
            self.ledger.before_cleanup(TID, replace(PIN, workspace_id="another"))

    def test_receipt_to_registry_to_saved_index(self):
        self.ledger.pin(self.result, PIN)
        self.register()
        self.register(operation="RUN_TESTS")
        b = Boundary()
        service = Mock()
        service.workspaces.manifest.return_value = PIN
        r = Receipts(service, b.link, CONTROL, allow_tests=True)

        def entries(tid, issue):
            service.execute.return_value = receipt(prescan_status="completed")
            r.execute(TID, "DISCOVER", IMAGE, ExecutionPlan(()), 3)
            return original(tid, issue)

        def dispatch(tid, test_id, seconds):
            service.execute.return_value = receipt(False)
            r.execute(tid, "RUN_TESTS", IMAGE, ExecutionPlan(("m",), test_id), seconds)
            return b.env.run_result

        original = b.env.build_test_catalog
        b.env.build_test_catalog = entries
        b.env.run_tests = dispatch
        task = b.create()
        task.budget.begin_model_call()
        b.rt.run_registered_test(task, GROUP)
        b.port.finish()
        self.registry.finish_lock_attempt(self.archive(), None)
        audit = audit_snapshot([], [], b.port.tests, r.snapshot())
        audit.update(cleanup=self.facts(), saved_count=1, approval=CONTROL.scope(),
                     catalog=dict(status="registered", entries=[dict(test_id=GROUP)], dispatched=True))
        run = dict(task_id=TID, commit_id=SHA, usage={"test_runs": 1}, allow_tests=True,
                   catalog_status="registered")
        self.assertTrue(_permission(run, audit))
        self.assertTrue(_settlement(run, audit))
        self.assertTrue(_sandbox(audit))
        for field, value in dict(execution_id=DID, test_id="unknown", started=False, exit_code=0,
                                 operation="DISCOVER", image_id="sha256:" + "6"*64).items():
            bad = deepcopy(audit)
            bad["sandbox"][1][field] = value
            with self.assertRaises(Blocked, msg=field):
                _sandbox(bad)
        for field, value in dict(confirmed_cases=3, final_cases=None, assertions=0, scope_verified=None,
                                 test_id="other", execution_id=DID, started=None).items():
            bad = deepcopy(audit)
            bad["sandbox"][1][field] = value
            with self.assertRaises(Blocked, msg=field):
                _settlement(run, bad)
        bad = deepcopy(audit)
        bad["cleanup"]["ledger_checked"] = None
        self.assertIsNone(_sandbox(bad))
        self.assertIsNone(cleanup_outcome(bad["cleanup"]))

    def test_offline_metadata_mismatches(self):
        # Field-level consistency only. No run is produced or submitted as a sample.
        self.ledger.pin(self.result, PIN)
        self.register()
        facts = self.facts()
        identity = dict(schema_version=1, task_id=TID, run_id=RID, issue_number=7,
                        repository=CONTROL.repository, commit_id=SHA)
        audit = dict(identity, approval=CONTROL.scope(), cleanup=facts, issue_verified=True, clock_bound=True)
        audit["checkout"] = dict(pinned=True, observed_commit=SHA, requested_head=True)
        v = dict(versions(), sdk="0.1.9", pr6=CONTROL.pr6, pr7=CONTROL.pr7, model=CONTROL.model,
                 dependency_sha256=dict.fromkeys(("openminion", "jsonschema", "httpx"), "0" * 64),
                 source_sha256="a"*64, image_id=IMAGE, image_ids=[IMAGE], verified_images=[IMAGE])
        run = dict(identity, versions=v, issue_source="controlled_public_github",
                   external_investigation=False, approved_commit=SHA, requested_version=None,
                   issue_sha256=CONTROL.issue_sha256, allow_tests=True, environment_real=True)
        self.assertTrue(_identity(run, audit))
        for key, value in dict(approved_commit="a"*40, issue_sha256="0"*64, schema_version=True,
                               external_investigation=True, issue_number=False,
                               repository="wrong", requested_version="f"*40).items():
            with self.assertRaises(Blocked, msg=key):
                _identity(dict(run, **{key: value}), audit)
        for key in ("pr7", "sdk", "a_sha", "image_id", "model", "verified_images"):
            with self.assertRaises(Blocked, msg=key):
                _identity(dict(run, versions=dict(v, **{key: None})), audit)
