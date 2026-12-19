"""Offline checks crossing the public examples, SDK, workflow and report boundary."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from evaluation.cases import PAGES, cases
from evaluation.harness import EvaluationRunner
from examples import run_fake_investigation as offline
from examples import run_openminion_investigation as live


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_workflows(self):
        report = await EvaluationRunner().run(cases()[:3])
        self.assertEqual(len(report.results), 3)
        for row in report.results:
            self.assertTrue(row.passed and row.reproducible and row.report_valid and row.cleanup)
            self.assertEqual(row.covered, 2)
            self.assertEqual(row.tool_calls, 2)

    async def test_offline_markdown(self):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(await offline.run("pagination", PAGES, "markdown"), 0)
        self.assertIn("Page two may compute offset zero", out.getvalue())
        self.assertIn("### ev-", out.getvalue())

    async def test_openminion_mocked_transport(self):
        responses = []
        for response in PAGES.responses:
            message = {"role": "assistant", "content": response.text or None}
            if response.tool_calls:
                call, = response.tool_calls
                message["tool_calls"] = [{"type": "function", "id": call.name,
                                          "function": {"name": call.name,
                                                       "arguments": json.dumps(call.arguments)}}]
            responses.append({"choices": [{"message": message, "finish_reason":
                                           "tool_calls" if response.tool_calls else "stop"}]})
        # Use the existing case's task namespace for its scripted evidence references.
        with patch.dict(os.environ, CORTENSOR_API_KEY="offline-fixture"), patch(
            "openminion.modules.llm.providers.openai.adapter._http_json_post", side_effect=responses,
        ) as post, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = await offline.run("one", PAGES, "json", live.OpenMinionAdapter())
        self.assertEqual(code, 0)
        self.assertEqual(post.call_count, 6)
        self.assertEqual(json.loads(out.getvalue())["reason"], "sufficient_evidence")
        self.assertNotIn("offline-fixture", out.getvalue())

    async def test_catalog_assertion_json(self):
        from tests.investigation_cases import BASELINE
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(await offline.run("baseline", BASELINE, "json"), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["tests"][0]["test_outcome"], "failed")
        self.assertFalse(result["sufficient"])


class LiveGuardTests(unittest.TestCase):
    def test_no_opt_in(self):
        with patch.dict(os.environ, CORTENSOR_API_KEY="unused"), patch(
            "sys.argv", ["live"]), patch.object(live, "run") as run, redirect_stderr(io.StringIO()):
            self.assertEqual(live.main(), 2)
            run.assert_not_called()

    def test_missing_key(self):
        with patch.dict(os.environ, CORTENSOR_API_KEY=""), patch(
            "sys.argv", ["live", "--live"]), patch.object(live, "run") as run, redirect_stderr(io.StringIO()):
            self.assertEqual(live.main(), 2)
            run.assert_not_called()
