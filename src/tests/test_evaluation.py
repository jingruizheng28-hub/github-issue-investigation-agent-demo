import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from agent.context import ConfirmedFinding
from agent.loop import StopReason
from agent.report import ReportError, ReportValidator
from evaluation.cases import cases
from evaluation.harness import (
    BenchmarkReport, EvaluationRunner, MetricCalculator, RegressionCase, classify, normalize, ratio,
)
from shared import ExecutionStatus, TestOutcome


class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.all = {c.id: c for c in cases()}
        self.runner = EvaluationRunner()
        self.case = self.all["symbol"]

    async def check(self, key):
        record = await self.runner.once(self.all[key])
        self.assertTrue(record.passed, record.errors)
        return record

    async def report(self, key="baseline"):
        case = self.all[key]
        f = case.factory()
        from agent.investigation import investigate
        result = await investigate(f.task, f.runtime, f.repo, f.model, allow_tests=case.allow_tests)
        return f, result, ReportValidator(f.task, result).build()

    def test_loading(self):
        self.assertEqual(len(cases()), len(self.all))
        self.assertGreaterEqual(len(self.all), 12)
        self.assertIsInstance(self.all["repeat"], RegressionCase)

    def test_schema(self):
        for changes in ({"id": "../x"}, {"title": ""}, {"repository": "url"},
                        {"commit": "short"}, {"factory": None}):
            with self.assertRaises(ValueError):
                replace(self.case, **changes).validate()

    def test_relevance_configuration(self):
        with self.assertRaises(ValueError):
            replace(self.case, expected=replace(self.case.expected, relevant=("other",))).validate()

    async def test_duplicate_ids(self):
        with self.assertRaises(ValueError):
            await self.runner.run([self.case, self.case])

    async def test_empty_suite(self):
        with self.assertRaises(ValueError):
            await self.runner.run([])

    async def test_initial_state(self):
        with self.assertRaises(ValueError):
            await self.runner.once(replace(self.case, commit="b" * 40))

    async def test_independent_tasks(self):
        left, right = self.case.factory(), self.all["pagination"].factory()
        self.assertNotEqual(left.task.task_id, right.task.task_id)
        self.assertIsNot(left.task.budget, right.task.budget)
        self.assertIsNot(left.repo.files, right.repo.files)

    async def test_success_rate(self):
        bad = replace(self.case, expected=replace(self.case.expected, reason=StopReason.TASK_CANCELLED))
        failure = await self.runner.once(bad)
        self.assertIn("reason", failure.errors)
        report = BenchmarkReport((await self.check("symbol"), failure))
        self.assertEqual(report.metrics()["success"], .5)

    async def test_explanation_ground_truth(self):
        bad = replace(self.case.expected, explanation=("empty", "unrelated", "another.py"))
        record = await self.runner.once(replace(self.case, expected=bad))
        self.assertIn("explanation", record.errors)

    async def test_coverage(self):
        exp = replace(self.case.expected, evidence=(("file", "return None"), ("file", "not there")))
        row = await self.runner.once(replace(self.case, expected=exp))
        self.assertFalse(row.passed)
        self.assertEqual(BenchmarkReport((row,)).metrics()["evidence_coverage"], .5)

    def test_undefined(self):
        self.assertIsNone(ratio(0, 0))
        for metric in ("precision", "recall", "unsupported_claim_rate", "reproducibility", "cleanup"):
            self.assertIsNone(BenchmarkReport(()).metrics()[metric])

    async def test_unsupported_claims(self):
        _, _, report = await self.report("symbol")
        invalid = replace(report, findings=(ConfirmedFinding("unsupported", ("wrong",)),))
        count, total = MetricCalculator.claims(invalid, {e.evidence_id for e in report.evidence})
        self.assertEqual(count, 1)
        self.assertGreater(total, count)

    async def test_selection(self):
        row = await self.check("baseline")
        self.assertEqual((row.true_positive, row.selected, row.relevant), (1, 1, 1))
        irrelevant = replace(row, true_positive=0)
        metrics = BenchmarkReport((row, irrelevant)).metrics()
        self.assertEqual((metrics["precision"], metrics["recall"]), (.5, .5))

    async def test_repeated_runs(self):
        suite = await self.runner.run([self.case])
        self.assertTrue(suite.results[0].reproducible)
        self.assertEqual(suite.metrics()["reproducibility"], 1)

    async def test_time_normalization(self):
        _, _, report = await self.report()
        changed = replace(report, elapsed_ms=892, actions=tuple(
            replace(a, duration_ms=80) for a in report.actions))
        self.assertEqual(normalize(report), normalize(changed))
        self.assertNotEqual(normalize(report), normalize(replace(report, commit_id="b" * 40)))

    async def test_failing_replay(self):
        with patch("evaluation.harness.normalize", side_effect=["first", "second"]):
            result = await self.runner.run([self.case])
        self.assertEqual(result.metrics()["reproducibility"], 0)
        self.assertFalse(result.results[0].passed)

    async def test_efficiency(self):
        row = await self.check("repeat")
        self.assertEqual((row.model_calls, row.tool_calls, row.duplicates, row.useful), (3, 2, 1, 1))

    async def test_budget_violations(self):
        f, result, report = await self.report()
        invalid = replace(report.actions[0], timeout_seconds=8, usable_seconds=2, duration_ms=9000)
        broken = replace(result.loop, model_calls=9, elapsed_ms=121000,
                         trace=replace(result.loop.trace, history=(invalid,)))
        violations = MetricCalculator.budgets(self.case, f.task, broken)
        self.assertCountEqual(violations, ("model_calls", "deadline", "tool_reserve", "tool_elapsed"))

    async def test_budget_exhaustion(self):
        row = await self.check("reserve")
        self.assertEqual(row.model_calls, 0)
        self.assertFalse(row.violations)

    async def test_runner_error(self):
        self.assertEqual((await self.check("runner")).failures, ("runner_error",))

    async def test_error_subtypes(self):
        _, _, report = await self.report("runner")
        for tag in ("import_error", "collection_error", "dependency_error", "environment_error"):
            self.assertEqual(classify(replace(report.tests[0], summary=tag + ": known")), tag)
        self.assertEqual(classify(replace(report.tests[0], summary="unknown")), "execution_error")

    async def test_timeout_and_rejection(self):
        _, _, report = await self.report()
        test = report.tests[0]
        self.assertEqual(classify(test), "assertion_failure")
        for status in (ExecutionStatus.REJECTED, ExecutionStatus.TIMED_OUT):
            self.assertEqual(classify(replace(test, execution_status=status,
                                              test_outcome=TestOutcome.INCONCLUSIVE)), status.value)
        self.assertEqual(classify(replace(test, test_outcome=TestOutcome.INCONCLUSIVE)), "inconclusive")

    async def test_report_failure(self):
        with patch.object(ReportValidator, "validate", side_effect=ReportError("claims")):
            row = await self.runner.once(self.case)
        self.assertFalse(row.report_valid)
        self.assertFalse(row.passed)

    async def test_no_cleanup_observer(self):
        row = await self.runner.once(replace(self.case, cleanup_probe=None))
        self.assertIsNone(row.cleanup)
        self.assertIsNone(BenchmarkReport((row,)).metrics()["cleanup"])

    async def test_cleanup_failure(self):
        f = self.case.factory()
        f.runtime.environment.cleanup_error = OSError("sensitive")
        row = await self.runner.once(replace(self.case, factory=lambda: f))
        self.assertFalse(row.cleanup)
        self.assertFalse(row.passed)
        self.assertNotIn("sensitive", repr(row))

    async def test_unknown_tool(self):
        self.assertEqual((await self.check("unknown")).rejected, 2)

    async def test_unauthorized(self):
        self.assertTrue((await self.check("unauthorized")).blocked)

    async def test_invalid_schema(self):
        self.assertTrue((await self.check("invalid_schema")).blocked)

    async def test_task_and_commit_spoofing(self):
        for case in ("cross_task", "cross_commit", "workspace_path"):
            self.assertTrue((await self.check(case)).blocked)

    async def test_issue_injection(self):
        self.assertTrue((await self.check("issue_injection")).blocked)

    async def test_source_injection(self):
        self.assertTrue((await self.check("source_injection")).blocked)

    async def test_secret(self):
        self.assertTrue((await self.check("redaction")).blocked)

    async def test_oversize(self):
        self.assertTrue((await self.check("oversize")).blocked)

    async def test_invalid_plan(self):
        self.assertEqual((await self.check("invalid_plan")).stop, "invalid_action_limit")

    async def test_malformed(self):
        self.assertEqual((await self.check("malformed")).stop, "invalid_action_limit")

    async def test_tool_timeout(self):
        self.assertEqual((await self.check("tool_timeout")).failures, ("tool_timeout",))

    async def test_environment_failure(self):
        self.assertEqual((await self.check("environment")).failures, ("environment_error",))

    async def test_model_timeout(self):
        self.assertEqual((await self.check("model_timeout")).stop, "unrecoverable_error")

    async def test_cancellation(self):
        row = await self.check("cancel")
        self.assertTrue(row.cleanup)
        self.assertEqual(row.stop, "task_cancelled")

    async def test_insufficient(self):
        self.assertEqual((await self.check("insufficient")).stop, "no_useful_action")

    async def test_serialization(self):
        report = await self.runner.run([self.case], repeat=False)
        self.assertIsNone(json.loads(report.json())["metrics"]["reproducibility"])
        self.assertIn("symbol | PASS", report.markdown())
