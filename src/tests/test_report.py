import asyncio
import json
import unittest
from dataclasses import replace

from agent.context import ConfirmedFinding
from agent.model import ModelProviderError
from agent.report import InvestigationReport, ReportError, ReportValidator
from shared import ExecutionStatus, TestOutcome
from tests.investigation_cases import BASELINE, PAGES, Run, plan, read, stop, tool
from tests.fakes import SHA


async def build(run, **kwargs):
    result = await run.start(**kwargs)
    validator = ReportValidator(run.task, result)
    return validator, validator.build()


class ReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.run = PAGES.fixture()
        self.v, self.report = await build(self.run)
        self.md = self.v.markdown(self.report)

    def invalid(self, **changes):
        with self.assertRaises(ReportError):
            self.v.validate(replace(self.report, **changes))

    def corrupt(self, **fields):
        loop = self.v.result.loop
        broken = replace(loop, trace=replace(loop.trace, **fields))
        with self.assertRaises(ReportError):
            ReportValidator(self.run.task, replace(self.v.result, loop=broken)).build()

    def test_schema(self):
        self.assertIsInstance(self.report, InvestigationReport)
        self.assertEqual(self.report.version, 1)
        self.assertEqual(self.report.task_id, "one")

    def test_json(self):
        payload = json.loads(self.v.json(self.report))
        self.assertEqual(payload["issue"]["summary"], PAGES.title)
        self.assertNotIn("workspace_path", payload)
        self.assertEqual(payload["actions"][0]["rows"], [])

    def test_markdown(self):
        self.assertIn("## Reported behavior", self.md)
        self.assertIn("## Recommended next actions", self.md)
        self.assertIn("## Confidence and limitations", self.md)

    def test_determinism(self):
        self.assertEqual(self.md, self.v.markdown(self.v.build()))
        self.assertEqual(self.v.json(self.report), self.v.json(self.v.build()))

    def test_repository(self):
        self.assertIn("example/parser", self.md)
        self.invalid(repository="other/tenant")

    def test_commit(self):
        self.assertIn(SHA, self.md)
        self.invalid(commit_id="b" * 40)

    def test_timeline(self):
        self.assertEqual(len(self.report.timeline), 6)
        self.assertEqual(self.report.timeline[2].action, "search_code")
        self.invalid(timeline=self.report.timeline[1:])

    def test_plan(self):
        self.assertEqual(self.report.initial_plan.steps[0].status, "pending")
        self.assertEqual(self.report.final_plan.steps[0].status, "done")

    def test_citation_links(self):
        for e in self.report.evidence:
            anchor = "ev-" + e.evidence_id.replace(".", "-")
            self.assertIn(f"[{e.evidence_id}](#{anchor})", self.md)
            self.assertIn("### " + anchor, self.md)
            self.assertIn(e.invocation_id, self.md)

    def test_source_metadata(self):
        e = self.report.evidence[1]
        self.assertEqual((e.path, e.start_line, e.end_line), ("pages.py", 1, 3))
        self.assertEqual(e.commit_id, SHA)

    def test_missing_citation(self):
        self.invalid(evidence=self.report.evidence[:1])

    def test_duplicate_citation(self):
        self.invalid(evidence=self.report.evidence * 2)

    def test_wrong_task(self):
        h, other = self.report.actions
        self.corrupt(history=(replace(h, task_id="another"), other))

    def test_wrong_commit(self):
        self.corrupt(commit_id="b" * 40)

    def test_bad_lines(self):
        h, other = self.v.result.loop.trace.history
        for values in ({"start_line": 0}, {"end_line": -1}, {"start_line": True}, {"path": "../bad"}):
            raw = json.dumps(json.loads(h.rows[0]) | values)
            self.corrupt(history=(replace(h, rows=(raw,)), other))

    def test_invalid_hypothesis(self):
        self.corrupt(hypotheses=(replace(self.report.hypotheses[0], supporting=("bad",)),))

    def test_unsupported_finding(self):
        self.corrupt(findings=(ConfirmedFinding("Unsupported", ()),))

    def test_valid_id_cannot_confirm_causality(self):
        self.corrupt(findings=(ConfirmedFinding("Proven bug", (self.report.evidence[0].evidence_id,)),))

    def test_revision(self):
        self.assertIn("provisional (revised)", self.md)
        self.assertIn("rejected (rejected)", self.md)
        self.assertEqual(self.report.findings, ())

    def test_statistics(self):
        self.assertEqual((self.report.model_calls, self.report.tool_calls, self.report.consumed_runs),
                         (6, 2, 0))
        self.invalid(model_calls=9)

    def test_stop_reason(self):
        self.assertIn("sufficient_evidence", self.md)
        self.invalid(sufficient=False)

    def test_size(self):
        with self.assertRaises(ReportError) as caught:
            ReportValidator(self.run.task, self.v.result, max_chars=500).build()
        self.assertEqual(caught.exception.code, "size")

    async def test_empty(self):
        v, report = await build(Run(stop()))
        self.assertFalse(report.evidence)
        self.assertIn("Insufficient evidence", v.markdown(report))

    async def test_missing_line_metadata(self):
        v, report = await build(Run(plan("list_repository_files"), tool("list_repository_files"), stop()))
        self.assertIsNone(report.evidence[0].start_line)
        self.assertIn("Line locations unavailable", v.markdown(report))

    async def test_external_issue(self):
        v, report = await build(Run(stop(), title="Title\n# Forged <script>alert(1)</script>"))
        self.assertNotIn("\n# Forged", v.markdown(report))
        self.assertNotIn("<script>", v.json(report))

    async def test_markdown_injection(self):
        run = Run(plan("read_file"), read(), stop())
        run.repo.files["src/parser.py"] = chr(96) * 3 + "\n# Forged\n<img src=x>"
        v, report = await build(run)
        self.assertNotIn("<img", v.markdown(report))
        self.assertNotIn("\n# Forged", v.markdown(report))

    async def test_secrets(self):
        run = Run(plan("read_file"), read(), stop(), body="Actual: Authorization: Bearer CANARY")
        run.repo.files["src/parser.py"] = "api_key=CANARY"
        v, r = await build(run)
        self.assertNotIn("CANARY", v.json(r) + v.markdown(r))

    async def test_private_block(self):
        run = Run(stop(), body="Actual: failure\n-----BEGIN PRIVATE KEY-----\nCANARY\n"
                               "-----END PRIVATE KEY-----")
        v, r = await build(run)
        self.assertNotIn("CANARY", repr(run.model.requests) + v.json(r) + v.markdown(r))

    async def test_cancel(self):
        run = Run(plan("read_file"), read())
        run.repo.error = asyncio.CancelledError()
        v, r = await build(run)
        self.assertIn("task_cancelled", v.markdown(r))
        self.assertEqual(r.actions[0].status, "cancelled")

    async def test_failure(self):
        v, r = await build(Run(ModelProviderError("private")))
        self.assertIn("unrecoverable_error", v.markdown(r))
        self.assertNotIn("private", v.json(r))

    async def test_test_citations(self):
        run = BASELINE.fixture()
        v, r = await build(run, allow_tests=True)
        t, = r.tests
        self.assertEqual((t.execution_status, t.test_outcome, t.exit_code),
                         (ExecutionStatus.COMPLETED, TestOutcome.FAILED, 1))
        self.assertEqual(t.evidence_id, r.findings[0].evidence_ids[0])
        self.assertIn("Baseline assertion", v.markdown(r))
        self.assertIn("does not establish a product defect", v.markdown(r))

    async def test_missing_test(self):
        run = BASELINE.fixture()
        v, r = await build(run, allow_tests=True)
        run.task.test_results.clear()
        with self.assertRaises(ReportError):
            v.markdown(r)

    async def test_changed_test(self):
        run = BASELINE.fixture()
        v, r = await build(run, allow_tests=True)
        run.task.test_results[0].exit_code = 2
        with self.assertRaises(ReportError):
            v.json(r)

    async def test_test_streams_excluded(self):
        run = BASELINE.fixture()
        run.env.run_result = replace(run.env.run_result, stdout="RAW_LOG", stderr="/host/private",
                                     summary="password=CANARY")
        v, r = await build(run, allow_tests=True)
        for literal in ("RAW_LOG", "/host/private", "CANARY"):
            self.assertNotIn(literal, v.json(r) + v.markdown(r))

    async def outcome(self, status, started):
        run = BASELINE.fixture()
        run.env.run_result = replace(
            run.env.run_result, execution_status=status, test_outcome=TestOutcome.INCONCLUSIVE,
            tests_run=0, summary="Unavailable", exit_code=None, started=started,
            rejection_reason=None if started else "Not admitted")
        v, r = await build(run, allow_tests=True)
        self.assertEqual(r.tests[0].started, started)
        self.assertEqual(r.tests[0].execution_status, status)
        self.assertEqual(r.tests[0].test_outcome, TestOutcome.INCONCLUSIVE)
        self.assertFalse(r.findings)
        self.assertIn(status.value, v.markdown(r))

    async def test_rejected(self):
        await self.outcome(ExecutionStatus.REJECTED, False)

    async def test_timeout(self):
        await self.outcome(ExecutionStatus.TIMED_OUT, True)

    async def test_infrastructure(self):
        await self.outcome(ExecutionStatus.ERROR, True)
