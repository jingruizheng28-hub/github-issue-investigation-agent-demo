"""Data checks, never an investigation. No SDK call or scripted model.

Exercise the real A ToolExecutor, ContextBuilder and ReportValidator on one
controlled interface event and independently alter the resulting data.
"""

import asyncio
from pathlib import Path
import unittest

from agent.context import (ConfirmedFinding, Hypothesis, Observation, encode as a_encode)
from agent.investigation import InvestigationResult, understand
from agent.loop import AgentLoopResult, State, StopReason, Turn, observed_fact
from agent.model import ModelResponse
from agent.report import ReportError
from tests.fakes import SHA

from phase2_runtime.admission import versions
from phase2_runtime.observer import decision_view, usage
from phase2_runtime.reports import render
from phase2_runtime.runner import _save
from phase2_runtime.safety import Blocked, decode, encode, put
from phase2_runtime.trace import audit_snapshot, correlate
from phase2_runtime.verification import assess, limits, verify
from .support import Boundary, GROUP, RID, TID, temporary
from .test_boundaries import request


class ProjectionData:
    """One test result or one page, with optional subsequent context data."""

    def __init__(self, *, follow=True, explicit=False, page=False, repeated=False):
        self.b = b = Boundary(not page)
        t = b.create()
        # Issue text is deliberately a separate source.
        t.issue.body = "Actual: HTTP 422 in Issue alone"
        b.ctx.issue = "#7 Empty input\n" + t.issue.body
        calls, turns, test_ids = [], [], []

        def context_row(decision):
            # Interface-level budget and request structure only. No adapter was invoked.
            t.budget.begin_model_call()
            view = request(b, len(calls)+1)
            calls.append(dict(view, response="interface_data", sdk_pending=False, entered_ms=0, duration_ms=0,
                              sdk_calls=None, sdk_ok=None, sdk_returned=None, usage=usage(None),
                              sdk_usage=usage(None), decision=decision))

        name = "search_code" if page else "run_registered_test"
        for n in range(1 + int(repeated)):
            context_row(dict(action=name, input_bytes=40, refs=[]))
            if page:
                b.repo.files = {f"file{i:02}.py": "x"*400 for i in range(20)}
                r = asyncio.run(b.tool(name, query="x", limit=20))
            else:
                r = asyncio.run(b.tool(name, test_id=GROUP))
                test_ids.append(r.invocation_id)
            turns.append(Turn(name, r.summary, r.invocation_id))
            for key, item in zip(r.evidence_ids, r.data, strict=True):
                fact = observed_fact(b.ctx.evidence[key], item)
                b.ctx.add(Observation(fact, (key,)))
                if not page:
                    b.ctx.add(ConfirmedFinding(fact, (key,)))
        if follow:
            if explicit:
                key = r.evidence_ids[-1]
                response = dict(action="evaluate", hypotheses=[dict(
                    id="h", status="open", supporting=[key], contradicting=[], questions=[],
                    text="Possible explanation", reason="Observation")])
                context_row(decision_view(ModelResponse(a_encode(response))))
                b.ctx.add(Hypothesis("Possible explanation", (key,), id="h", reason="Observation"))
                turns.append(Turn("evaluate", "accepted"))
            else:
                context_row(dict(action="stop", sufficient=False, refs=[]))
                turns.append(Turn("stop", "accepted"))
        trace = b.ctx.snapshot()
        loop = AgentLoopResult(TID, State.STOPPED, StopReason.NO_USEFUL_ACTION, trace,
                               tuple(b.ctx.evidence), tuple(turns), t.budget.model_calls,
                               len(trace.history), 0, False, ())
        limitations = ("Hypotheses are provisional. Causality has not been verified.",)
        if page:
            limitations += ("Test execution disabled by host", "Tool response truncated")
        self.result = InvestigationResult(understand(t.issue), loop, tuple(test_ids), False, limitations)
        report, self.files = render(t, self.result)
        self.report = decode(self.files["report.json"])
        self.markdown = self.files["report.md"].decode()
        identity = dict(run_id=RID, task_id=TID, schema_version=1,
                        repository=t.issue.repository_full_name, issue_number=7, commit_id=SHA)
        self.audit = audit_snapshot(calls, b.explorer.calls, b.port.tests, [])
        self.audit.update(identity, trace_recovered=True, saved_count=len(t.test_results),
                          report_validated=True, reserved_slots=t.budget.reserved_test_slots,
                          timing=[], budget_released=True, cleanup={"ledger_checked": None, "executions": []},
                          catalog=dict(status=b.port.catalog_status, dispatched=b.port.dispatched,
                                       entries=[{"test_id": e.test_id} for e in t.catalog]))
        self.rows = correlate(RID, t, self.result, calls, b.explorer.calls, self.audit, report)
        self.run = dict(**identity, approved_commit=SHA, requested_version=SHA,
                        catalog_status=b.port.catalog_status,
                        issue_source="offline_interface_data", allow_tests=not page,
                        environment_real=False, model_real=False, versions=versions(),
                        status=loop.state.value, stop_reason=loop.reason.value, budget=limits(),
                        usage=dict(model_calls=len(calls), steps=len(turns), elapsed_ms=0,
                                   tool_calls=loop.tool_calls, test_runs=t.budget.consumed_test_runs,
                                   estimated_input_bytes=sum(c["estimated_input"] for c in calls),
                                   sdk_calls=None, input_tokens=None, output_tokens=None, total_tokens=None))
        b.port.finish()

    def assess(self):
        return assess(self.run, self.audit, self.rows, self.report, self.markdown)

    def save(self, parent):
        folder = Path(parent) / RID
        folder.mkdir()
        start = {k: self.run[k] for k in ("schema_version", "run_id", "task_id", "allow_tests",
                                           "issue_number", "approved_commit")}
        put(folder, "started.json", encode(start))
        _save(folder, self.run, self.audit, self.rows, self.files)
        return folder


class Evidence(unittest.TestCase):
    def test_same_source_422_visible_with_issue_and_report(self):
        d = ProjectionData()
        e, = d.rows
        origin = e["origin"]
        self.assertEqual(origin["b_result"]["http_status"], ["422"])
        self.assertEqual(origin["saved"]["http_status"], ["422"])
        self.assertTrue(origin["tool_has_text"])
        self.assertEqual(e["report_projection"]["http_status"], ["422"])
        self.assertEqual(d.audit["requests"][1]["issue_http_status"], ["422"])
        self.assertFalse(e["explicit_refs"])
        v, = e["requests"]
        self.assertEqual((v["level"], v["visibility"], v["detail"], v["http_status"]),
                         ("adapter_input", "retained", "full", ["422"]))
        self.assertTrue(v["status_retained"])
        check = d.assess()
        self.assertTrue(check["report_valid"])
        self.assertTrue(check["checks"]["provenance"])
        self.assertNotIn("test_summary_missing_in_tool", check["gaps"])
        self.assertIsNot(check["checks"]["identity"], True)
        self.assertIsNot(check["cleanup_ok"], True)
        self.assertFalse(check["budget_ok"])  # requests without a bound session

    def test_event_has_no_followup(self):
        d = ProjectionData(follow=False)
        e, = d.rows
        self.assertEqual((e["requests"], e["visibility"]), ([], "no_followup"))
        self.assertIn("no_followup_request", d.assess()["gaps"])
        self.assertTrue(d.assess()["checks"]["provenance"])

    def test_two_executions_same_group_never_merged(self):
        d = ProjectionData(repeated=True, explicit=True)
        x, y = d.rows
        self.assertNotEqual(x["test_run_id"], y["test_run_id"])
        self.assertEqual((x["test_result_index"], y["test_result_index"]), (0, 1))
        self.assertFalse(x["explicit_refs"])
        self.assertEqual(y["explicit_refs"][0]["request_index"], 3)
        self.assertTrue(d.assess()["report_valid"])
        y["test_result_index"] = 0
        self.assertFalse(d.assess()["report_valid"])
        self.assertFalse(d.assess()["checks"]["provenance"])

    def test_group_name_alone_does_not_prove_saved_test(self):
        d = ProjectionData()
        d.audit["tests"][0]["saved"] = None
        self.assertFalse(d.assess()["report_valid"])
        self.assertFalse(d.assess()["checks"]["settlement"])

    def test_source_page_clipping_and_limits(self):
        d = ProjectionData(page=True)
        a, = d.audit["actions"]
        self.assertTrue(d.assess()["report_valid"])
        self.assertIsNone(d.assess()["checks"]["provenance"])  # no PR6 ledger in this projection
        self.assertEqual(a["returned_count"], 20)
        self.assertEqual((a["retained_count"], a["next_unprojected"]), (8, 9))
        self.assertIsNone(a["more_pages"])
        self.assertIsNone(a["scan_complete"])
        self.assertTrue(a["truncated"])
        a["next_unprojected"] = 21
        self.assertFalse(d.assess()["checks"]["provenance"])

    def test_lost_page_identity_and_row_position(self):
        for key, bad in dict(task_id="other", commit_id="b"*40, path="../file.py", start_line=0,
                             invocation_id="unrelated", evidence_id="elsewhere").items():
            broken = ProjectionData(page=True)
            broken.rows[0][key] = bad
            self.assertFalse(broken.assess()["checks"]["provenance"], key)
            self.assertFalse(broken.assess()["report_valid"], key)

    def test_foreign_explicit_reference(self):
        d = ProjectionData(explicit=True)
        self.assertTrue(d.assess()["checks"]["provenance"])
        self.assertTrue(d.assess()["report_valid"])
        d.rows[0]["explicit_refs"][0]["evidence_id"] = "unrelated"
        self.assertFalse(d.assess()["checks"]["provenance"])

    def test_content_id_mismatch_and_invented_detail(self):
        for field, bad in dict(http_status=["500"], detail="missing", request_index=1,
                               retained_chars=10000, level="provider", ids=[]).items():
            d = ProjectionData()
            d.rows[0]["requests"][0][field] = bad
            self.assertFalse(d.assess()["checks"]["provenance"], field)

    def test_missing_hypothesis_ref_and_fact_promotion(self):
        d = ProjectionData(explicit=True)
        d.report["hypotheses"][0]["supporting"] = ["x"]
        self.assertFalse(d.assess()["report_valid"])
        d = ProjectionData()
        d.report["findings"][0]["text"] = "Definitely the cause"
        self.assertFalse(d.assess()["report_valid"])

    def test_broken_markdown_or_removed_constraints(self):
        d = ProjectionData()
        d.markdown += "Unsupported assertion\n"
        self.assertFalse(d.assess()["report_valid"])
        d = ProjectionData()
        d.report["limitations"] = []
        self.assertFalse(d.assess()["report_valid"])

    def test_a_report_rejects_missing_result(self):
        d = ProjectionData()
        d.b.task.test_results.clear()
        with self.assertRaises(ReportError):
            render(d.b.task, d.result)

    def test_withheld_reports_not_reconstructed(self):
        d = ProjectionData()
        d.audit["report_validated"] = False
        d.report = d.markdown = None
        check = d.assess()
        self.assertFalse(check["report_valid"])
        self.assertTrue(check["checks"]["provenance"])

    def test_attempts_budgets_and_quotas_independent(self):
        for attr, value in dict(elapsed_ms=120001, model_calls=9, steps=13, tool_calls=10,
                                test_runs=3, input_tokens=0).items():
            d = ProjectionData()
            d.run["usage"][attr] = value
            self.assertFalse(d.assess()["budget_ok"], attr)
        d = ProjectionData()
        d.audit["actions"][0]["output_chars"] = 4001
        self.assertFalse(d.assess()["budget_ok"])

    def test_no_raw_logs_or_prompt_in_sealed_data(self):
        d = ProjectionData(explicit=True)
        with temporary() as parent:
            folder = d.save(parent)
            first = {p.name: p.read_bytes() for p in folder.iterdir()}
            record = verify(folder)
            self.assertEqual(record, d.assess())
            self.assertNotEqual(record["outcome"], "consistent")
            for literal in (b"RAW_STDOUT", b"RAW_STDERR", b"All user JSON", b"workspace_path"):
                self.assertNotIn(literal, b"".join(first.values()))
            self.assertEqual(first, {p.name: p.read_bytes() for p in folder.iterdir()})
            with self.assertRaises(FileExistsError):
                d.save(parent)

    def test_tampered_record_fails_hash(self):
        d = ProjectionData()
        with temporary() as parent:
            folder = d.save(parent)
            with (folder/"evidence.jsonl").open("ab") as f:
                f.write(b"\n")
            with self.assertRaisesRegex(Blocked, "digest_mismatch"):
                verify(folder)

    def test_extra_file_in_sealed_record(self):
        d = ProjectionData()
        with temporary() as parent:
            folder = d.save(parent)
            put(folder, "unexpected", b"")
            with self.assertRaisesRegex(Blocked, "file_set_mismatch"):
                verify(folder)
