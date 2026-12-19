"""Isolated record checks, never a model, investigation replay or scoring sample."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent import TaskInitializationError
from agent.context import encode as tool_json
from agent.report import _markdown
from tests.fakes import SHA

from phase2_runtime.admission import controlled_directories, parse_scope
from phase2_runtime.observer import READ, TEST, usage, usage_reason
from phase2_runtime.reports import restore
from phase2_runtime.safety import Blocked, decode, encode, public, put, safe_path, sha
from phase2_runtime.trace import request_projection
from phase2_runtime.verification import (_budget, _clock, _compare, _permission, _sdk,
                                         _settlement, limits, verify)
from .support import Boundary, CONTROL, GROUP, IMAGE, RID, TID, policy, temporary
from .test_records import ProjectionData


class RecordChecks(unittest.TestCase):
    def test_metadata_only_tampering_rejected_after_rehash(self):
        d = ProjectionData()
        with temporary() as root:
            folder = d.save(root)
            p = folder / "audit.json"
            data = decode(p.read_bytes())
            data["requests"][1]["history_ids"] = ["foreign-1.0"]
            p.write_bytes(encode(data))
            v = folder / "verification.json"
            receipt = decode(v.read_bytes())
            receipt["files"]["audit.json"] = sha(p.read_bytes())
            v.write_bytes(encode(receipt))
            with self.assertRaisesRegex(Blocked, "verification_mismatch"):
                verify(folder)

    def test_even_rerendered_report_must_match_original_projection(self):
        for field, changed in dict(questions=["extra"], limitations=["extra"],
                                   next_actions=["other"], budget_exhausted=True).items():
            d = ProjectionData()
            d.report[field] = changed
            d.markdown = _markdown(restore(d.report))
            self.assertFalse(d.assess()["report_valid"], field)
        d = ProjectionData(explicit=True)
        d.report["hypotheses"][0]["text"] = "Changed"
        d.markdown = _markdown(restore(d.report))
        self.assertFalse(d.assess()["report_valid"])

    def test_accepted_updates_attributed_in_order(self):
        d = ProjectionData(explicit=True)
        d.audit["requests"][1]["hypothesis_updates"][0]["status"] = "rejected"
        self.assertFalse(d.assess()["report_valid"])
        d = ProjectionData(explicit=True)
        d.rows[0]["explicit_refs"].clear()
        self.assertFalse(d.assess()["checks"]["provenance"])

    def test_test_id_and_case_count_are_not_diagnostics(self):
        d = ProjectionData()
        e = restore(d.report).evidence[0]
        payload = decode(e.excerpt)
        payload.update(test_id="HTTP 422", tests_run=422, duration_ms=422)
        e = replace(e, test_id=payload["test_id"], excerpt=tool_json(payload))
        row = {k: getattr(e, k) for k in ("source_type", "tool", "summary", "test_run_id",
                                         "test_id", "excerpt")}
        row["ids"] = [e.evidence_id]
        view = request_projection(e, dict(rows={e.evidence_id: row}, request_index=2,
                                          sdk_entered=None, adapter_entered=True), e.excerpt)
        self.assertEqual(view["http_status"], [])
        self.assertTrue(view["count_retained"])
        self.assertEqual(view["detail"], "missing")

    def test_merged_ids_cut_and_omitted_facts(self):
        d = ProjectionData()
        for changes in (dict(status_retained=False), dict(visibility="id_only"), dict(history_id=None),
                        dict(count_retained=False), dict(source_matches=False)):
            altered = deepcopy(d.rows[0]["requests"][0])
            altered.update(changes)
            original = d.rows[0]["requests"][0]
            d.rows[0]["requests"][0] = altered
            self.assertFalse(d.assess()["checks"]["provenance"], changes)
            d.rows[0]["requests"][0] = original
        for key, val in (("tool_has_text", False), ("tool_http_status", ["500"])):
            d = ProjectionData()
            d.rows[0]["origin"][key] = val
            self.assertFalse(d.assess()["checks"]["provenance"])

    def test_wrong_page_arguments_or_clipping(self):
        for name, value in (("projection_clipped", True), ("truncated", False), ("tool_excerpt_chars", 1)):
            d = ProjectionData(page=True)
            d.rows[0][name] = value
            self.assertFalse(d.assess()["checks"]["provenance"], name)
        d = ProjectionData(page=True)
        d.audit["reads"][0]["arguments"]["limit"] = 1
        self.assertFalse(d.assess()["checks"]["provenance"])

    def test_observation_never_creates_reference(self):
        d = ProjectionData(explicit=False)
        self.assertTrue(d.rows[0]["report_projection"]["observation"])
        self.assertFalse(d.rows[0]["explicit_refs"])
        self.assertEqual(d.rows[0]["requests"][0]["visibility"], "retained")

    def test_missing_start_count_and_known_zero_costs(self):
        b = Boundary()
        t = b.create()
        result = b.rt.run_registered_test(t, "absent")
        b.port.finish()
        self.assertFalse(result.started)
        run = dict(task_id=TID, commit_id=SHA, usage=dict(test_runs=0))
        audit = dict(tests=b.port.tests, sandbox=[], saved_count=1)
        self.assertTrue(_settlement(run, audit))
        audit["tests"][0]["charge"] = 1
        with self.assertRaises(Blocked):
            _settlement(run, audit)


class Accounting(unittest.TestCase):
    def setUp(self):
        tokens = dict(input_tokens=12, output_tokens=6, total_tokens=18)
        self.call = dict(request_index=1, adapter_entered=True, sdk_entered=True, sdk_calls=1,
                         sdk_pending=False, sdk_returned=True, sdk_ok=True, response="returned",
                         usage=tokens.copy(), sdk_usage=tokens.copy(), usage_reason=None,
                         estimated_input=900, entered_ms=4200, duration_ms=100,
                         max_output_tokens=1500, timeout_seconds=30)
        self.run = dict(usage=dict(elapsed_ms=7000, model_calls=1, tool_calls=0, steps=1,
                                   test_runs=0, estimated_input_bytes=900, sdk_calls=1, **tokens),
                        allow_tests=False, catalog_status="skipped_unauthorized", budget=limits())
        stages = ["prepare", "pinned", "skipped_unauthorized", "session_bound", "report", "cleanup"]
        queries = dict(initialization=1, session=0, cleanup=1)
        self.audit = dict(requests=[self.call], reserved_slots=0, actions=[], tests=[], reads=[], sandbox=[],
                          timing=[dict(stage=name, elapsed_ms=(i+1)*1000) for i, name in enumerate(stages)],
                          clock_bound=True, budget_released=True,
                          budget_queries=queries.copy(), b_budget_queries=queries.copy(),
                          cleanup=dict(allowance_ms=20000, elapsed_ms=999))

    def test_metered_totals_and_unknown_usage(self):
        self.assertTrue(_budget(self.run, self.audit))
        self.call["usage"] = self.call["sdk_usage"] = usage(None)
        self.run["usage"].update(usage(None))
        self.assertIsNone(_budget(self.run, self.audit))
        self.assertEqual(usage_reason(self.call), "usage_not_supplied")

    def test_no_pending_is_not_proof_of_sdk_entry(self):
        self.assertTrue(_sdk({"model_real": True}, self.audit))
        self.call.update(sdk_entered=None, sdk_calls=None, sdk_ok=None, sdk_returned=None,
                         sdk_usage=usage(None), usage_reason="usage_not_supplied")
        self.assertIsNone(_sdk({"model_real": None}, self.audit))
        with self.assertRaises(Blocked):
            _sdk({"model_real": True}, self.audit)

    def test_pending_failed_duplicate_or_different_usage(self):
        for updates in (dict(sdk_pending=True), dict(sdk_ok=False), dict(sdk_calls=2),
                        dict(sdk_returned=False), dict(sdk_usage=dict(input_tokens=13)),
                        dict(request_index=True), dict(adapter_entered=False)):
            row = dict(self.call, **updates)
            row["usage_reason"] = usage_reason(row)
            with self.assertRaises(Blocked, msg=updates):
                _sdk({"model_real": True}, dict(self.audit, requests=[row]))
        self.call.update(response="ModelTimeout", sdk_pending=True, sdk_returned=None, sdk_ok=None,
                         sdk_usage=usage(None), usage=usage(None), usage_reason="sdk_pending")
        self.assertIsNone(_sdk({"model_real": None}, self.audit))

    def test_clock_unobserved_and_timeline_inversion(self):
        self.assertTrue(_clock(self.run, self.audit))
        self.audit["b_budget_queries"]["cleanup"] = 0
        self.assertIsNone(_clock(self.run, self.audit))
        self.assertIsNone(_budget(self.run, self.audit))
        self.audit["timing"][1]["elapsed_ms"] = 0
        with self.assertRaises(Blocked):
            _clock(self.run, self.audit)

    def test_totals_ceiling_and_elapsed_windows(self):
        for key, new in (("input_tokens", 0), ("estimated_input_bytes", 899), ("sdk_calls", 2),
                         ("steps", 13), ("model_calls", 9), ("elapsed_ms", 120001)):
            with self.assertRaises(Blocked, msg=key):
                _budget(dict(self.run, usage=dict(self.run["usage"], **{key: new})), self.audit)
        for key, new in (("timeout_seconds", 31), ("entered_ms", 100001), ("max_output_tokens", 1501),
                         ("duration_ms", 5000), ("estimated_input", 40001)):
            with self.assertRaises(Blocked, msg=key):
                _budget(self.run, dict(self.audit, requests=[dict(self.call, **{key: new})]))
        self.audit["cleanup"]["elapsed_ms"] = 20001
        with self.assertRaises(Blocked):
            _budget(self.run, self.audit)

    def test_explicit_unknown_rolls_up_no_partial_sum(self):
        self.call.update(usage=usage(None), sdk_usage=usage(None), usage_reason="usage_not_supplied")
        self.assertTrue(_sdk({"model_real": True}, self.audit))
        self.assertIsNone(usage(SimpleNamespace(input_tokens=False, total_source="derived",
                                               total_tokens=0))["total_tokens"])

    def test_worker_time_is_distinct_from_cleanup_and_host_return(self):
        event = dict(operation="DISCOVER", entered_ms=4000, duration_ms=1300, attributed=True,
                     status="completed", timeout_seconds=1, done_ms=900, exit_ms=950,
                     cleanup_budget_ms=1990, cleanup_ms=300)
        self.audit["sandbox"].append(event)
        self.assertTrue(_budget(self.run, self.audit))
        event["exit_ms"] = None
        self.assertIsNone(_budget(self.run, self.audit))
        event["exit_ms"] = 1001
        with self.assertRaisesRegex(Blocked, "late_worker"):
            _budget(self.run, self.audit)
        event.update(exit_ms=950, cleanup_ms=2100)
        with self.assertRaisesRegex(Blocked, "sandbox_cleanup_deadline"):
            _budget(self.run, self.audit)


class Restrictions(unittest.TestCase):
    def test_no_secret_fields_even_as_nested_json(self):
        for value in (dict(api_key="UNIT_CANARY"), {"access_token": "UNIT_CANARY"},
                      {"outer": '{"password":"UNIT_CANARY"}'},
                      {"outer": r'{\"token\":\"UNIT_CANARY\"}'}, "Ｂｅａｒｅｒ UNIT_CANARY",
                      "\u202eUNIT_CANARY", "contact user@invalid.example"):
            with self.assertRaises(Blocked):
                public(value)
        for name in (".git-credentials", ".kube/config", "a/prod.env", "credentials.json", "b/a.key"):
            self.assertFalse(safe_path(name))
        with self.assertRaises(Blocked):
            decode('{"elapsed_ms":1e999}')

    def test_invalid_operator_policy_and_unsafe_storage(self):
        for change in (dict(images=[IMAGE, IMAGE]), dict(repository="../tree"), dict(issue_number=2**63)):
            with self.assertRaises(Blocked):
                parse_scope(dict(policy(), **change))
        with temporary() as root, patch("phase2_runtime.admission.ROOT", Path(root) / "code"):
            base = Path(root)
            out, data = base / "outputs", base / "db"
            out.mkdir()
            data.mkdir()
            ctl = base / "control.json"
            self.assertEqual(controlled_directories(out, data, ctl), (out, data))
            for candidate in (out/"control.json", data/"control.json"):
                with self.assertRaises(Blocked):
                    controlled_directories(out, data, candidate)
            put(data, "unrelated", b"unchanged")
            with self.assertRaisesRegex(Blocked, "dedicated_empty_data_required"):
                controlled_directories(out, data, ctl)
            self.assertEqual((data/"unrelated").read_bytes(), b"unchanged")

    def test_never_reuse_pending_or_invalid_catalog(self):
        b = Boundary()
        b.env.catalog *= 2
        with self.assertRaises(TaskInitializationError):
            b.create()
        self.assertEqual(b.port.catalog_status, "failed")
        self.assertIsNone(b.port.task)
        b.port.finish()
        b = Boundary()
        b.ledger.require_released.side_effect = Blocked("pending")
        with self.assertRaises(TaskInitializationError):
            b.create()
        self.assertEqual(b.port.catalog_status, "failed")
        self.assertFalse(b.port.tests)
        b.port.finish()

    def test_post_dispatch_pending_blocks_next_action_preserving_charge(self):
        b = Boundary()
        task = b.create()
        b.ledger.require_released.side_effect = OSError()
        b.rt.run_registered_test(task, GROUP)
        self.assertTrue(b.port.blocked)
        self.assertFalse(b.port.tests[0]["release_confirmed"])
        self.assertEqual(len(task.test_results), 1)
        self.assertEqual(task.budget.consumed_test_runs, 1)
        with self.assertRaises(Blocked):
            b.port.check(TID)
        b.port.finish()

    def test_catalog_visibility_and_unauthorized_unknown(self):
        audit = dict(catalog=dict(status="skipped_unauthorized", dispatched=False, entries=[]),
                     requests=[dict(adapter_entered=True, tools=sorted(READ), catalog_ids=[],
                                    catalog_partial=False)],
                     cleanup=dict(ledger_checked=True, executions=[]), tests=[], sandbox=[], saved_count=0)
        run = dict(allow_tests=False, catalog_status="skipped_unauthorized", usage=dict(test_runs=0))
        self.assertTrue(_permission(run, audit))
        audit["cleanup"]["ledger_checked"] = None
        self.assertIsNone(_permission(run, audit))
        audit["requests"][0]["tools"].append(TEST)
        with self.assertRaises(Blocked):
            _permission(run, audit)

    def test_compare_requires_independent_controls_and_observed_file(self):
        # Only the comparator's input fields, no report, model or run produced.
        approved = dict(cleanup_ok=True, checks=dict.fromkeys(
            ("identity", "permission", "sandbox_receipts", "provenance", "settlement"), True))
        fields = dict(repository=CONTROL.repository, issue_number=7, commit_id=SHA,
                      issue_sha256=CONTROL.issue_sha256, environment_real=True,
                      versions=dict(a_sha="a", b_sha="b", pr6="6", pr7="7", verified_images=[IMAGE],
                                    source_sha256="4"*64))
        pos = (approved, dict(fields, run_id=RID, task_id=TID, allow_tests=True),
               dict(sandbox=[dict(operation="DISCOVER", marker_seen=True, started=True,
                                  attributed=True, supervisor_start=True)]), [])
        neg = (approved, dict(fields, run_id="4"*32, task_id="5"*32, allow_tests=False),
               dict(sandbox=[], tests=[], catalog=dict(status="skipped_unauthorized"),
                    reads=[dict(status="returned", tool="read_file", count=1)]),
               [dict(source_type="file", origin=dict(matches=True), excerpt="x")])
        self.assertIsNone(_compare(pos, neg)["negative_marker"])
        for field, value in (("task_id", TID), ("run_id", RID), ("allow_tests", True), ("commit_id", None)):
            other = deepcopy(neg)
            other[1][field] = value
            with self.assertRaises(Blocked):
                _compare(pos, other)
        for part in (neg[3], pos[2]["sandbox"]):
            saved = list(part)
            part.clear()
            with self.assertRaises(Blocked):
                _compare(pos, neg)
            part.extend(saved)
