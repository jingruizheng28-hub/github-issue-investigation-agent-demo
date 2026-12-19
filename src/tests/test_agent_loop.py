import asyncio
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from agent.context import PlanStep, StepStatus
from agent.decisions import PlanLimits, parse_plan
from agent.loop import LoopLimits, State, StopReason as Reason, transition
from agent.model import ModelProviderError, ModelRateLimited, ModelResponse, ModelTimeout
from agent.orchestrator import InvestigationOrchestrator, InvestigationResult
from shared import TaskStatus
from tests.fakes import SHA
from tests.investigation_cases import Run, control, plan, read, stop, tool


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(plan("read_file").text)["plan"]

    def parse(self, data, **limits):
        return parse_plan(data, {"read_file"}, PlanLimits(**limits))

    def test_schema(self):
        parsed = self.parse(self.data)
        self.assertEqual(parsed.steps[0].status, StepStatus.PENDING)
        self.assertEqual(parsed.expected_evidence, (parsed.steps[0].expected,))
        self.assertTrue(parsed.completion_criteria)

    def test_invalid_plans(self):
        for changes in ({"objective": " "}, {"steps": []}, {"completion_criteria": []},
                        {"completion_criteria": [True]}, {"steps": self.data["steps"] * 2},
                        {"objective": "x" * 241}, {"allow_tests": True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.parse(self.data | changes)

    def test_invalid_steps(self):
        for changes in ({"tool": "shell"}, {"id": "1"}, {"description": " "},
                        {"expected": "x" * 241}, {"status": "done"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.parse(self.data | {"steps": [self.data["steps"][0] | changes]})

    def test_configured_limits(self):
        with self.assertRaises(ValueError):
            self.parse(self.data, characters=10)
        with self.assertRaises(ValueError):
            self.parse(json.loads(plan("read_file", "read_file").text)["plan"], steps=1)
        with self.assertRaises(ValueError):
            LoopLimits(max_steps=0)

    def test_transitions(self):
        self.assertEqual(transition(State.CREATED, State.PLANNING), State.PLANNING)
        for pair in ((State.CREATED, State.COMPLETED), (State.STOPPED, State.OBSERVING),
                     (State.PLANNING, State.EXECUTING)):
            with self.assertRaises(ValueError):
                transition(*pair)
        step = PlanStep("s", "inspect", "read_file", "source")
        with self.assertRaises(ValueError):
            step.advance(StepStatus.DONE)
        done = step.advance(StepStatus.RUNNING).advance(StepStatus.DONE)
        with self.assertRaises(ValueError):
            done.advance(StepStatus.RUNNING)


class LoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_action_and_stop(self):
        run = Run(plan("read_file"), read(), stop())
        loop = (await run.start()).loop
        self.assertEqual(loop.reason, Reason.NO_USEFUL_ACTION)
        self.assertEqual(loop.state, State.STOPPED)
        self.assertEqual(loop.trace.plan.steps[0].status, StepStatus.DONE)
        self.assertEqual(loop.tool_calls, 1)
        self.assertEqual(loop.turns[1].invocation_id, loop.trace.history[0].invocation_id)
        self.assertIn(loop.evidence_ids[0], run.model.requests[-1].messages[1].content)

    async def test_revision(self):
        run = Run(plan("search_code"), plan("read_file", revise=True), read(), stop())
        result = await run.start()
        self.assertEqual(result.loop.trace.plan.steps[0].tool, "read_file")
        self.assertEqual(result.loop.turns[0].plan.steps[0].tool, "search_code")

    async def test_model_cap(self):
        run = Run(plan("read_file"), *[control("continue")] * 8)
        loop = (await run.start()).loop
        self.assertEqual(loop.reason, Reason.MODEL_CALL_LIMIT)
        self.assertEqual(loop.model_calls, 8)
        self.assertEqual(len(run.model.requests), 8)
        self.assertTrue(loop.budget_exhausted)

    async def test_step_cap(self):
        run = Run(plan("read_file"), read())
        loop = (await run.start(limits=LoopLimits(max_steps=1))).loop
        self.assertEqual(loop.reason, Reason.MAX_STEPS_REACHED)
        self.assertFalse(run.repo.calls)

    async def test_deadlines(self):
        for now, reason in ((99.5, Reason.BUDGET_EXHAUSTED), (100, Reason.BUDGET_EXHAUSTED),
                            (120, Reason.DEADLINE_EXCEEDED)):
            run = Run(stop())
            run.clock.return_value = now
            self.assertEqual((await run.start()).loop.reason, reason)
            self.assertFalse(run.model.requests)
            self.assertEqual(run.task.status == TaskStatus.TIMED_OUT, now == 120)

    async def test_short_timeout(self):
        run = Run(plan("read_file"), read(), stop())
        run.clock.return_value = 98
        await run.start()
        self.assertEqual(run.repo.calls[0][-1], 2)
        self.assertEqual(run.model.requests[0].timeout_seconds, 2)

    async def test_unknown_and_unauthorized(self):
        for proposal in (tool("shell"), tool("run_registered_test", test_id="baseline"),
                         plan("run_registered_test"), read()):
            run = Run(proposal, proposal)
            loop = (await run.start()).loop
            self.assertEqual(loop.reason, Reason.INVALID_ACTION_LIMIT)
            self.assertEqual(len(loop.turns), 2)
            self.assertFalse(run.repo.calls)
            self.assertFalse(run.task.test_results)

    async def test_schema_rejections(self):
        for args in ({"path": "README.md"}, {"path": "../x", "start_line": 1, "end_line": 2},
                     {"task_id": "other"}, {"commit_id": SHA}, {"path": set()}):
            run = Run(plan("read_file", "read_file"), tool("read_file", **args),
                      tool("read_file", **args))
            loop = (await run.start()).loop
            self.assertEqual(loop.reason, Reason.INVALID_ACTION_LIMIT)
            self.assertFalse(run.repo.calls)
            self.assertEqual(len(loop.turns), 3)

    async def test_cross_binding(self):
        for task, commit in (("two", SHA), ("one", "b" * 40)):
            run = Run()
            proposal = InvestigationResult(task, commit, read())
            with patch.object(InvestigationOrchestrator, "investigate", return_value=proposal):
                loop = (await run.start()).loop
            self.assertEqual(loop.reason, Reason.INVALID_ACTION_LIMIT)
            self.assertEqual(loop.turns[0].outcome, "identity_mismatch")
            self.assertFalse(run.repo.calls)

    async def test_repetition(self):
        run = Run(plan("read_file", "read_file", "read_file"), read(), read(), read())
        loop = (await run.start()).loop
        self.assertEqual(loop.reason, Reason.NO_USEFUL_ACTION)
        self.assertEqual(len(run.repo.calls), 2)
        self.assertEqual(len(loop.evidence_ids), 2)

    async def test_invalid_decisions(self):
        for text in ("", "stop", "{}", '{"action":"stop","sufficient":1}',
                     '{"action":"stop","action":"continue"}', '{"action":"tool_call"}'):
            run = Run(ModelResponse(text), ModelResponse(text))
            self.assertEqual((await run.start()).loop.reason, Reason.INVALID_ACTION_LIMIT)

    async def test_transient_retry(self):
        for error in (ModelTimeout(), ModelRateLimited()):
            run = Run(error, plan("read_file"), read(), stop())
            loop = (await run.start()).loop
            self.assertEqual(loop.model_calls, 4)
            self.assertEqual(loop.reason, Reason.NO_USEFUL_ACTION)
            self.assertEqual(len(run.repo.calls), 1)

    async def test_transient_cap(self):
        run = Run(ModelTimeout(), ModelTimeout(), stop())
        loop = (await run.start()).loop
        self.assertEqual(loop.model_calls, 2)
        self.assertEqual(loop.reason, Reason.UNRECOVERABLE_ERROR)

    async def test_provider_failure(self):
        loop = (await Run(ModelProviderError("secret detail")).start()).loop
        self.assertEqual(loop.state, State.FAILED)
        self.assertEqual(loop.reason, Reason.UNRECOVERABLE_ERROR)
        self.assertNotIn("secret detail", repr(loop))

    async def test_tool_failures_no_auto_retry(self):
        for error, category in ((TimeoutError(), "timeout"), (OSError(), "environment")):
            run = Run(plan("read_file"), read(), stop())
            run.repo.error = error
            loop = (await run.start()).loop
            self.assertEqual(loop.trace.history[0].status, category)
            self.assertFalse(loop.evidence_ids)
            self.assertEqual(len(run.repo.calls), 1)

    async def test_cancellation(self):
        run = Run()
        with patch.object(run.model, "generate", side_effect=asyncio.CancelledError):
            self.assertEqual((await run.start()).loop.reason, Reason.TASK_CANCELLED)

    async def test_tool_cancellation(self):
        run = Run(plan("read_file"), read())
        with patch.object(run.repo, "read_file", side_effect=asyncio.CancelledError):
            result = await run.start()
        self.assertEqual(result.loop.reason, Reason.TASK_CANCELLED)
        self.assertEqual(result.loop.trace.history[0].status, "cancelled")

    async def test_test_quota_and_no_replay(self):
        run = Run(plan(*["run_registered_test"] * 4),
                  *(tool("run_registered_test", test_id=k) for k in ("baseline", "b", "c", "c")),
                  stop())
        entry = run.task.catalog[0]
        run.task.catalog.extend(replace(entry, test_id=k) for k in ("b", "c"))
        original = run.env.run_tests

        def execute(task_id, test_id, timeout):
            return replace(original(task_id, test_id, timeout), test_id=test_id)

        run.env.run_tests = execute
        loop = (await run.start(allow_tests=True)).loop
        self.assertEqual(run.task.budget.consumed_test_runs, 2)
        self.assertEqual(run.task.budget.reserved_test_slots, 0)
        self.assertEqual(len(run.task.test_results), 3)
        self.assertEqual(loop.trace.history[-1].summary, "rejected / inconclusive")
        self.assertEqual(loop.turns[-2].outcome, "test_already_attempted")
