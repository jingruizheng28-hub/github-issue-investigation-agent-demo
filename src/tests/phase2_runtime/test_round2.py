import unittest
from unittest.mock import Mock

from phase2_runtime.observer import totals
from phase2_runtime.resources import ApprovedEngine
from phase2_runtime.verification import _budget, _sdk, _check
from . import test_verification as fixtures
from .test_records import ProjectionData


class RoundTwo(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.Accounting()
        self.f.setUp()
        self.f.call.update(entered_ms=4200, duration_ms=100)

    def test_windows(self):
        f = self.f
        self.assertTrue(_budget(f.run, f.audit))
        for tick in (100, 6200):
            f.call.update(entered_ms=tick)
            self.assertFalse(_check(_budget, f.run, f.audit))

    def test_clock_failure(self):
        from phase2_runtime.lifecycle import BudgetLink
        link = BudgetLink("t", iter((2.0, 1.0)).__next__)
        link.allocate()
        link.clock()
        self.assertIsNone(link.final_elapsed())
        self.assertTrue(link.clock_error)

    def test_probe_lost_reply(self):
        raw = Mock()
        raw.probe.return_value = None
        engine = ApprovedEngine(raw, ["a", "b"])
        for ident in ("a", "b"):
            with self.assertRaises(Exception):
                engine.probe("general", ident, None)
        self.assertEqual(raw.probe.call_count, 1)

    def test_placeholder(self):
        c = self.f.call
        zero = dict.fromkeys(c["usage"], 0)
        c.update(sdk_ok=False, response="ModelProviderError", sdk_usage=zero, usage=dict.fromkeys(zero))
        self.assertIsNone(totals([c])["total_tokens"])

    def test_unallocated_completed(self):
        from phase2_runtime.verification import _terminal_state
        self.assertFalse(_check(_terminal_state, dict(task_status="completed", commit_id=None), {}))

    def test_sandbox_cleanup(self):
        f = self.f
        s = dict(operation="DISCOVER", entered_ms=3000, duration_ms=600, attributed=True,
                 status="completed", timeout_seconds=1, done_ms=100, exit_ms=150,
                 cleanup_budget_ms=100, cleanup_ms=375)
        f.audit["sandbox"].append(s)
        self.assertFalse(_check(_budget, f.run, f.audit))
        s["cleanup_ms"] = 100
        self.assertTrue(_budget(f.run, f.audit))

    def test_provider(self):
        self.f.call.update(turn_action="model", turn_outcome="provider_failure")
        self.assertFalse(_check(_sdk, {"model_real": True}, self.f.audit))

    def test_reader(self):
        d = ProjectionData(page=True)
        d.audit["cleanup"].update(ledger_checked=True, executions=[])
        self.assertFalse(d.assess()["checks"]["provenance"])

    def test_probe(self):
        raw = Mock()
        raw.probe.side_effect = TimeoutError
        engine = ApprovedEngine(raw, ["a", "b"])
        for role, ident in zip(("general", "web"), "ab"):
            with self.assertRaises(Exception):
                engine.probe(role, ident, None)
        self.assertEqual(raw.probe.call_count, 1)


    def test_pending_summary(self):
        from phase2_runtime.verification import _cleanup
        f = self.f
        f.audit["cleanup"].update(ledger_checked=True, executions=[], workspace_active=False,
            pending=False, sdk_pending=False, archived=False, pinned=False, pending_locks=0,
            prepare_attempted=False)
        self.assertTrue(_cleanup(f.audit))
        for pending in (True, False):
            f.call.update(sdk_returned=None, sdk_ok=None, sdk_pending=pending)
            self.assertFalse(_cleanup(f.audit))

    def test_grant_and_cleanup(self):
        f = self.f
        f.audit["timing"][-2]["elapsed_ms"] = 100000
        f.audit["timing"][-1]["elapsed_ms"] = 100000
        f.run["usage"]["elapsed_ms"] = 101000
        f.call.update(allocation_ms=99000, entered_ms=99001, timeout_seconds=1)
        self.assertTrue(_budget(f.run, f.audit))
        f.call["allocation_ms"] = 99002
        self.assertFalse(_check(_budget, f.run, f.audit))
        f.call["allocation_ms"] = 99000
        f.audit["cleanup"]["elapsed_ms"] = 19000
        self.assertFalse(_check(_budget, f.run, f.audit))

    def test_unknown_vs_zero(self):
        c = self.f.call
        zero = dict.fromkeys(c["usage"], 0)
        c.update(usage=zero, sdk_usage=zero)
        self.assertEqual(totals([c]), zero)
        c.update(total_source="derived", sdk_usage=dict(zero, output_tokens=None))
        self.assertIsNone(totals([c])["total_tokens"])
        c.update(sdk_entered=False, sdk_calls=0, sdk_ok=None, sdk_returned=None)
        self.assertFalse(_check(_budget, self.f.run, self.f.audit))

    def test_preallocation(self):
        from phase2_runtime.runner import _configured
        from phase2_runtime.safety import Blocked
        for data in ({}, {"CORTENSOR_API_KEY": ""}, {"CORTENSOR_API_KEY": "  "}):
            with self.assertRaises(Blocked):
                _configured(data)
        _configured({"CORTENSOR_API_KEY": "unit"})

    def test_empty(self):
        from phase2_runtime.verification import _permission
        event = dict(operation="DISCOVER", attributed=True, started=True, discovery_status="completed",
                     prescan_status="completed", catalog_discovery_status="completed")
        audit = dict(catalog=dict(entries=[], status="empty", dispatched=True), requests=[], tests=[],
                     approval=dict(tests_permitted=True), sandbox=[event])
        run = dict(allow_tests=True, catalog_status="empty")
        self.assertTrue(_permission(run, audit))
        for field in ("prescan_status", "discovery_status"):
            for state in ("partial", "failed", None):
                event[field] = state
                self.assertFalse(_check(_permission, run, audit))
            event[field] = "completed"

    def test_failure_seal(self):
        from .support import temporary
        from phase2_runtime.verification import verified_snapshot
        from phase2_runtime.safety import decode
        d = ProjectionData(explicit=True)
        d.audit["requests"][1]["hypothesis_updates"][0]["id"] = "private_key"
        with temporary() as root:
            folder = d.save(root)
            files = verified_snapshot(folder)
            self.assertEqual(len(files), 5)
            self.assertNotIn(b"private_key", b"".join(files.values()))
            self.assertEqual(decode(files["run.json"])["usage"], d.run["usage"])
            self.assertEqual(verified_snapshot(folder), files)

    def test_reader_receipts(self):
        from environment.diagnostics import event
        from phase2_runtime.explorer import reader_events
        from phase2_runtime.verification import _readers
        from .support import TID, IMAGE
        d = ProjectionData(page=True)
        a = d.audit
        r, = a["reads"]
        e = dict(task_id=TID, workspace_id="1"*32, execution_id="a"*32, operation="EXPLORE",
                 container_recorded=True, started=True, status="completed", phase="finished",
                 released=True, create_pending=False, test_id=None, image_id=IMAGE, commit_id=a["commit_id"])
        a.update(checkout=dict(workspace_id=e["workspace_id"]), approval=dict(images=[IMAGE]))
        a["cleanup"].update(ledger_checked=True, executions=[e])
        with reader_events(TID, r):
            event(TID, "reader_result", mode="search", call_id="b"*24, execution_id=e["execution_id"],
                  commit_id=a["commit_id"], batch_ref="c"*16, scanned=1, total=1, items=20)
        self.assertTrue(d.assess()["checks"]["provenance"])
        row = d.rows[0]
        row["origin"]["raw_chars"] = 0
        self.assertFalse(d.assess()["checks"]["provenance"])
        a["reads"].append(dict(r, request_index=2, reader=dict(r["reader"], call_id="f"*24)))
        self.assertTrue(_readers(a))
        for field, value in (("started", False), ("create_pending", True), ("workspace_id", "2"*32)):
            a["cleanup"]["executions"] = [dict(e, **{field: value})]
            self.assertFalse(_check(_readers, a))
        a["cleanup"]["executions"] = [e, e]
        self.assertFalse(_check(_readers, a))


class Merged(unittest.IsolatedAsyncioTestCase):
    async def test_representatives(self):
        from dataclasses import replace
        from .support import Boundary
        from .test_boundaries import request
        from phase2_runtime.trace import request_projection
        for count in (1, 2, 20):
            b = Boundary(False)
            b.create()
            self.addCleanup(b.port.finish)
            b.repo.files = {"file.py": chr(10).join(
                "# x %02d " % (i+1) + chr(34)*(182 if count == 20 else 2) for i in range(count))}
            first = await b.tool("search_code", query="x", limit=20)
            second = await b.tool("search_code", query="x %02d" % first.data[-1]["start_line"], limit=20)
            view = request(b, 3)
            old, new = first.evidence_ids[-1], second.evidence_ids[0]
            records = dict(b.ctx.evidence)
            for key in (old, new):
                q = request_projection(records[key], view, records=records)
                self.assertEqual(q["visibility"], "retained")
                self.assertEqual(q["retained_chars"], len(records[key].excerpt))
            if count == 20:
                self.assertEqual([len(records[k].excerpt) for k in (old, new)], [94, 189])
            if count==20:
                self.assertNotIn(old,view["rows"][new]["ids"])
                self.assertNotIn(new,view["rows"][old]["ids"])
                continue
            for size in (73, 0):
                records[old] = replace(records[old], excerpt="x"*147)
                records[new] = replace(records[new], excerpt="x"*size)
                view["rows"][new]["excerpt"] = "x"*size
                q = request_projection(records[old], view, records=records)
                self.assertEqual(q["visibility"], "partial" if size else "id_only")
                if not size:
                    self.assertEqual(request_projection(records[new], view, records=records)["visibility"],
                                     "id_only")
            view["rows"][new]["excerpt"] = "changed"
            self.assertFalse(request_projection(records[old], view, records=records)["source_matches"])
