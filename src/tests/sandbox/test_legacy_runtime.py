"""Characterize A #11 with controlled contract inputs only, never substitute for a joint run."""
import json
import unittest
from dataclasses import asdict, replace
from unittest.mock import patch
from importlib.util import find_spec
from unittest import SkipTest

if find_spec('agent') is None and find_spec('shared.contracts') is None:
    raise SkipTest('PR4 contract checks require the combined A and B tree')

from agent import TaskRuntime, TestResultValidationError
from agent.context import InvestigationContext
from agent.loop import observed_fact
from agent.model import ModelResponse, ModelToolCall
from agent.orchestrator import InvestigationResult
from agent.tools import ToolExecutor
from shared import TestCatalogEntry, TestResult, ExecutionStatus as Status, TestOutcome as Outcome
from tests.fake_exploration import FakeRepositoryExplorationPort
from tests.fakes import REPO, ISSUE, SHA, FakeEnvironment, FakeIssueClient
from .test_results import note


def setup():
    env = FakeEnvironment([TestCatalogEntry("pagination_repro", "pagination", "adapter")])
    rt = TaskRuntime(env, FakeIssueClient(), task_id_factory=lambda: "controlled")
    task = rt.create_task(REPO, ISSUE, SHA)
    env.run_result = TestResult("controlled", "pagination_repro", SHA, Status.COMPLETED,
                                Outcome.FAILED, 1, 10, "HTTP 422 / missing limit", "log-marker",
                                "err-marker", False, True, 2)
    return rt, task, env


class ContractChecks(unittest.IsolatedAsyncioTestCase):
    def test_E22_E23_validation_and_settlement(self):
        for label, changes in [
                ("task", dict(task_id="other")), ("group", dict(test_id="other")),
                ("commit", dict(commit_id="a"*40)), ("enum", dict(test_outcome="passed")),
                ("count", dict(tests_run=True)), ("combined", dict(stdout="a"*4001)),
                ("exit", dict(exit_code=0)), ("rejected", dict(execution_status=Status.REJECTED,
                 test_outcome=Outcome.INCONCLUSIVE, rejection_reason="no", exit_code=None, tests_run=0)),
                ("failed-zero", dict(tests_run=0)), ("missing", {}), ("unknown", dict(tests_run=None)),
                ("flag", dict(started=False)), ("bad_completed", dict(started=None))]:
            with self.subTest(label=label):
                rt, task, env = setup()
                first = rt.run_registered_test(task, "pagination_repro")
                env.run_result = replace(first, **changes)
                if label == "missing":
                    del env.run_result.summary
                with self.assertRaises(TestResultValidationError) as exc:
                    rt.run_registered_test(task, "pagination_repro")
                self.assertEqual(task.test_results, [first])
                self.assertEqual(task.status, "failed")
                self.assertEqual(task.budget.reserved_test_slots, 0)
                self.assertEqual(task.budget.consumed_test_runs, 2)
                note(injected=label, rejected=str(exc.exception), prior_saved=1,
                     consumed=task.budget.consumed_test_runs, reserved=task.budget.reserved_test_slots)

    def test_E05_reservation_time_recheck(self):
        rt, task, env = setup()
        with patch.object(task.budget, "effective_test_timeout", side_effect=[1, 1, 0]):
            res = rt.run_registered_test(task, "pagination_repro")
        self.assertIs(res.started, False)
        self.assertEqual(task.budget.consumed_test_runs, 0)
        self.assertEqual(task.budget.reserved_test_slots, 0)
        self.assertFalse(any(c[0] == "run" for c in env.calls))

    async def test_E28_tool_text_legacy_characterization(self):
        for label, text, truncated in (("HTTP", "HTTP 422 / missing limit", False),
                                       ("long", "中"*3980, False), ("short", "保留", True),
                                       ("escape", '"\\'*1800, False)):
            rt, task, env = setup()
            env.run_result = replace(env.run_result, summary=text, truncated=truncated)
            ctx = InvestigationContext(task)
            tool = ToolExecutor(rt, task, FakeRepositoryExplorationPort(), ctx, allow_tests=True)
            request = InvestigationResult(task.task_id, SHA, ModelResponse(
                "", (ModelToolCall("run_registered_test", {"test_id": "pagination_repro"}),)))
            actual = await tool.execute(request)
            row, = actual.data
            self.assertTrue(actual.success)
            self.assertFalse(row.keys() & {"stdout", "stderr"})
            self.assertEqual(actual.truncated, truncated or len(text)>300)
            self.assertEqual(row["text"],text[:300])
            self.assertEqual(task.test_results[0].summary, text)
            self.assertEqual(task.budget.consumed_test_runs, 1)
            record = ctx.evidence[actual.evidence_ids[0]]
            observed = observed_fact(record, dict(row, tests_run=None))
            self.assertIn("未知", observed)
            note(controlled=label, actual=asdict(actual), saved_chars=len(text),
                 serialized_chars=len(json.dumps(asdict(actual))), observation_with_injected_null=observed)
