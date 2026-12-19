"""Exercise real OpenMinion request/response handling with offline wire fixtures."""

import os
import unittest
from unittest.mock import patch

from openminion.modules.llm import LLMCtlError

from agent import TaskRuntime
from agent.model import (
    MalformedResponse, ModelProviderError, ModelRateLimited, ModelTimeout, TokenUsage,
)
from agent.openminion_adapter import OpenMinionAdapter
from agent.orchestrator import InvestigationOrchestrator
from shared import TestCatalogEntry
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient


class SDKTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CORTENSOR_API_KEY="offline-fixture"))
        self.post = self.enterContext(patch(
            "openminion.modules.llm.providers.openai.adapter._http_json_post"
        ))
        self.env = FakeEnvironment([TestCatalogEntry("parse", "Parser tests", "repository")])
        self.task = TaskRuntime(self.env, FakeIssueClient(), clock=lambda: 0).create_task(
            REPO, ISSUE, SHA,
        )
        self.entry = InvestigationOrchestrator(OpenMinionAdapter())

    async def test_sdk_input_boundary(self):
        from phase2_runtime.observer import SDKBoundary, _attempt, input_digest
        from openminion.modules.llm.runtime.client import LLMClient
        self.post.return_value = {"choices":[{"message":{"role":"assistant","content":"check"}}]}
        row = dict(sdk_calls=0)
        with SDKBoundary(LLMClient.call_sync) as sdk:
            adapter = OpenMinionAdapter(observe_sdk=sdk.observe_input)
            class Probe:
                async def generate(inner, request):
                    row["adapter_input_sha256"] = input_digest(request)
                    return await adapter.generate(request)
            token = _attempt.set((sdk,row))
            try:
                await InvestigationOrchestrator(Probe()).investigate(self.task)
            finally:
                _attempt.reset(token)
        self.assertTrue(row["sdk_input_matches"] and row["sdk_entered"] and row["sdk_returned"])
        self.assertEqual(row["sdk_calls"], 1)
        from phase2_runtime.trace import request_level
        self.assertEqual(request_level(row), "sdk_input")
        self.assertEqual(request_level(dict(row, sdk_entered=False)), "adapter_input")
        self.assertEqual(request_level(dict(row, sdk_input_sha256="changed")), "adapter_input")

    async def test_deepseek(self):
        from phase2_runtime.observer import input_digest
        self.enterContext(patch.dict(os.environ, DEEPSEEK_API_KEY="offline-fixture"))
        seen = []
        adapter = OpenMinionAdapter("deepseek-flash", provider="deepseek",
            observe_sdk=lambda payload, provider: seen.append((provider, input_digest(payload))))
        self.post.return_value = {"choices":[{"message":{"role":"assistant","content":"check"}}]}
        await InvestigationOrchestrator(adapter).investigate(self.task)
        self.assertEqual(seen[0][0], "deepseek")
        self.assertEqual(self.post.call_args.kwargs["url"], "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(self.post.call_args.kwargs["payload"]["model"], "deepseek-flash")
        with self.assertRaises(ValueError):
            OpenMinionAdapter("deepseek-flash")

    async def test_sdk_wire_and_usage(self):
        self.post.return_value = {
            "choices": [{"message": {"role": "assistant", "content": "Check parsing"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
        }
        result = await self.entry.investigate(self.task)
        self.assertEqual(result.response.text, "Check parsing")
        self.assertEqual(result.response.usage, TokenUsage(11, 2, 13))
        self.post.assert_called_once()
        sent = self.post.call_args.kwargs
        self.assertEqual(sent["url"], "https://api.cortensor.app/v1/chat/completions")
        self.assertFalse(sent["allow_curl_fallback"])
        self.assertTrue(0 < sent["timeout_seconds"] <= 30)
        payload = sent["payload"]
        self.assertEqual(payload["max_tokens"], 1500)
        self.assertEqual(payload["model"], "oss-20b")
        self.assertEqual(payload["tools"][0]["function"]["name"], "run_registered_test")
        self.assertIn(SHA, str(payload["messages"]))
        self.assertNotIn("offline-fixture", str(payload))

    async def test_native_proposal_without_execution(self):
        self.post.return_value = {"choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None, "tool_calls": [{
                "id": "call1", "type": "function", "function": {
                    "name": "run_registered_test", "arguments": '{"test_id":"parse"}',
                },
            }],
        }}]}
        result = await self.entry.investigate(self.task)
        call, = result.response.tool_calls
        self.assertEqual((call.name, call.call_id), ("run_registered_test", "call1"))
        self.assertEqual(call.arguments, {"test_id": "parse"})
        self.assertEqual(result.response.usage, TokenUsage())
        self.assertEqual(len(self.env.calls), 2)

    async def test_sdk_errors_no_retry_or_secret(self):
        for code, expected in (("RATE_LIMITED", ModelRateLimited), ("TIMEOUT", ModelTimeout),
                               ("AUTH_ERROR", ModelProviderError), ("PROVIDER_ERROR", ModelProviderError)):
            self.post.reset_mock()
            self.post.side_effect = LLMCtlError(code, "sensitive detail")
            with self.assertRaises(expected) as caught:
                await self.entry.investigate(self.task)
            self.assertNotIn("sensitive", str(caught.exception))
            self.post.assert_called_once()
        self.assertEqual(self.task.budget.model_calls, 4)

    async def test_malformed_wire(self):
        for wire in ({}, {"choices": [{"message": {"content": ""}}]},
                     {"choices": [{"message": {"tool_calls": [{"function": {
                         "name": "run_registered_test", "arguments": "{bad",
                     }}]}}]}):
            self.post.return_value = wire
            with self.assertRaises(MalformedResponse):
                await self.entry.investigate(self.task)

    async def test_missing_key(self):
        del os.environ["CORTENSOR_API_KEY"]
        with self.assertRaises(ModelProviderError):
            await self.entry.investigate(self.task)
        self.post.assert_not_called()

    async def test_empty_catalog_and_short_budget(self):
        self.task.catalog.clear()
        self.post.return_value = {"choices": [{"message": {"content": "Need evidence"}}]}
        with patch.object(self.task.budget, "usable_seconds", return_value=3.5):
            result = await self.entry.investigate(self.task)
        self.assertEqual(result.response.text, "Need evidence")
        sent = self.post.call_args.kwargs
        self.assertNotIn("tools", sent["payload"])
        self.assertTrue(0 < sent["timeout_seconds"] <= 3)
