import asyncio
import unittest
from unittest.mock import Mock

from agent import BudgetConfig, TaskRuntime
from agent.budget import ModelBudgetExceeded
from agent.model import (
    MalformedResponse, ModelProviderError, ModelRateLimited, ModelResponse,
    ModelTimeout, ModelToolCall, TokenUsage,
)
from agent.orchestrator import InvestigationOrchestrator
from shared import TaskStatus, TestCatalogEntry
from tests.fake_model import FakeModel
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient


class OrchestrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Mock(return_value=0)
        self.env = FakeEnvironment([TestCatalogEntry("parse", "Parser tests", "repository")])
        self.runtime = TaskRuntime(
            self.env, FakeIssueClient(), clock=self.clock,
            task_id_factory=iter(("first", "second")).__next__,
        )
        self.task = self.runtime.create_task(REPO, ISSUE, SHA)

    async def test_text_and_proposal(self):
        proposal = ModelToolCall("run_registered_test", {"test_id": "parse"}, "c1")
        reply = ModelResponse("", (proposal,), TokenUsage(10, 4, 14))
        fake = FakeModel(ModelResponse("Need a failing input"), reply)
        entry = InvestigationOrchestrator(fake)
        before = list(self.env.calls)
        text = await entry.investigate(self.task)
        self.assertEqual(text.response.text, "Need a failing input")
        result = await entry.investigate(self.task)
        self.assertEqual((result.task_id, result.commit_id, result.response), ("first", SHA, reply))
        request = fake.requests[0]
        self.assertEqual((request.timeout_seconds, request.max_output_tokens), (30, 1500))
        self.assertIn("Parser fails", request.messages[1].content)
        self.assertNotIn(self.task.workspace.workspace_path, str(request))
        self.assertEqual(request.tools[0].input_schema["properties"]["test_id"]["enum"], ["parse"])
        self.assertEqual(self.env.calls, before)
        self.assertEqual(self.task.test_results, [])
        self.assertEqual(self.task.budget.available_test_slots, 2)
        self.assertEqual(self.task.budget.model_calls, 2)

    async def test_empty_catalog_and_invalid_session(self):
        self.task.catalog.clear()
        fake = FakeModel(ModelResponse("No tests listed"))
        entry = InvestigationOrchestrator(fake)
        await entry.investigate(self.task)
        self.assertEqual(fake.requests[0].tools, ())
        self.task.status = TaskStatus.FAILED
        with self.assertRaises(ValueError):
            await entry.investigate(self.task)
        self.assertEqual(self.task.budget.model_calls, 1)

    async def test_malformed_and_unauthorized(self):
        for reply in (
            ModelResponse(" "), ModelResponse("x", usage=TokenUsage(-1)),
            ModelResponse("", (ModelToolCall("shell", {"cmd": "never"}),)),
            ModelResponse("", (ModelToolCall("run_registered_test", {"test_id": "unknown"}),)),
            ModelResponse("", (ModelToolCall("run_registered_test", {
                "test_id": "parse", "task_id": "second",
            }),)),
        ):
            with self.subTest(reply=reply), self.assertRaises(MalformedResponse):
                await InvestigationOrchestrator(FakeModel(reply)).investigate(self.task)
        self.assertEqual(len(self.env.calls), 2)
        self.assertEqual(self.task.budget.consumed_test_runs, 0)

    async def test_errors_count_and_cap_survives_orchestrator_replacement(self):
        for error in (ModelTimeout, ModelRateLimited, ModelProviderError, MalformedResponse) * 2:
            with self.assertRaises(error):
                await InvestigationOrchestrator(FakeModel(error())).investigate(self.task)
        fake = FakeModel(ModelResponse("ok"))
        with self.assertRaises(ModelBudgetExceeded):
            await InvestigationOrchestrator(fake).investigate(self.task)
        self.assertEqual(fake.requests, [])
        self.assertEqual(self.task.budget.model_calls, 8)
        other = self.runtime.create_task(REPO, ISSUE)
        await InvestigationOrchestrator(fake).investigate(other)
        self.assertEqual(other.budget.model_calls, 1)

    async def test_reserve_and_shorter_limits(self):
        self.runtime.config = BudgetConfig(model_timeout_seconds=5, max_output_tokens=32)
        other = self.runtime.create_task(REPO, ISSUE)
        fake = FakeModel(ModelResponse("ok"), ModelResponse("ok"))
        entry = InvestigationOrchestrator(fake)
        await entry.investigate(other)
        self.clock.return_value = 97.2
        await entry.investigate(other)
        self.assertEqual([(r.timeout_seconds, r.max_output_tokens) for r in fake.requests],
                         [(5, 32), (2, 32)])
        for now in (99.5, 100, 120):
            self.clock.return_value = now
            with self.assertRaises(ModelBudgetExceeded):
                await entry.investigate(other)
        self.assertEqual(other.budget.model_calls, 2)

    async def test_late_response(self):
        for start, end in [(0, 31), (98, 100)]:
            self.clock.side_effect = [start, start, end]
            with self.subTest(start=start), self.assertRaises(ModelTimeout):
                await InvestigationOrchestrator(FakeModel(ModelResponse("late"))).investigate(self.task)

    async def test_cancellation_deadline(self):
        class Stalled:
            async def generate(self, request):
                await asyncio.Event().wait()

        self.clock.return_value = 99
        with self.assertRaises(ModelTimeout):
            await InvestigationOrchestrator(Stalled()).investigate(self.task)
        self.assertEqual(self.task.budget.model_calls, 1)
