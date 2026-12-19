import asyncio
import json
import sys
from types import ModuleType
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch


class Controls(unittest.TestCase):
    def test_incomplete(self):
        from phase2_benchmark.native import _native_diagnostic
        names = ["test_first_page", "test_second_page"]
        group = "pagination_repro"
        card = dict(registration=dict(entry="check_pagination", id=group, required=names))
        groups = {group: dict(entry="check_pagination", cases=names)}
        test = NS(test_id=group, started=True, execution_status=NS(value="completed"),
                  test_outcome=NS(value="failed"))
        receipt = dict(test_id=group, attributed=True, scope_verified=True, stage="case",
                       status="completed", ran=names, cases=[
                           dict(test=k, category="failures", http_status=422, missing="limit")
                           for k in names])
        text = " ".join(k + " HTTP 422 missing limit." for k in names)
        self.assertFalse(_native_diagnostic("api", card, groups, test, receipt,
                                            json.dumps(dict(text=text))))

    def test_scope(self):
        from tests.test_dev9_offline import Mount, service
        for complete in (False, True):
            fixture = Mount("test_clean")
            try:
                fixture.setUp()
                if complete:
                    fixture.worker.entered = 0
                    fixture.worker.report.configure_mock(started=True, started_at=1, final_at=2,
                                                         exited_at=3, facts={})
                with self.assertRaises(service.Fault) as caught:
                    fixture.launch()
                self.assertEqual(caught.exception.code, "SCOPE_CHANGED")
            finally:
                fixture.doCleanups()


class MemoryLoop(asyncio.SelectorEventLoop):
    def _make_self_pipe(self):
        import time
        self._ssock = self._csock = None
        self._selector.select = lambda timeout: time.sleep(min(timeout or 0.0005, 0.001)) or []

    def _write_to_self(self):
        pass

    def _close_self_pipe(self):
        pass


class Dispatch(unittest.IsolatedAsyncioTestCase):
    def _setupAsyncioRunner(self):
        self._asyncioRunner = asyncio.Runner(loop_factory=MemoryLoop)

    def setUp(self):
        import agent

        def blocked(*args, **kwargs):
            raise AssertionError("unexpected SDK access")

        root = ModuleType("openminion")
        root.modules = modules = ModuleType("openminion.modules")
        modules.llm = llm = ModuleType("openminion.modules.llm")
        llm.LLMCTL = NS(from_config=blocked)
        llm.LLMRequest = blocked
        llm.LLMCtlError = type("LLMCtlError", (Exception,), {})
        llm.ProviderError = type("ProviderError", (Exception,), {})
        llm.LLMResponse = llm.Message = llm.ToolSpec = blocked
        llm.is_provider_recovery_fallback_text = blocked
        self.enterContext(patch.dict(sys.modules, {
            root.__name__: root, modules.__name__: modules, llm.__name__: llm,
        }))
        if not hasattr(agent, "openminion_adapter"):
            self.addCleanup(lambda: vars(agent).pop("openminion_adapter", None))

    async def exercise(self, mode):
        from agent import openminion_adapter as a
        from phase2_runtime import observer as o
        from contextlib import nullcontext
        calls = []
        closed = []
        model = a.OpenMinionAdapter()
        request = NS(messages=[], tools=[], timeout_seconds=5, max_output_tokens=1)
        task = NS(task_id="one", budget=NS(model_calls=1))
        port = NS(task=task, check=lambda _: None, target=NS(allow_tests=False),
                  link=NS(clock=lambda: 0, elapsed_ms=lambda: 0, usable_seconds=lambda _: 5))

        def call_sync(payload):
            calls.append(1)
            raise a.ModelTimeout()

        boundary = o.SDKBoundary(call_sync)
        observed = o.ObservedModel(model, boundary, port)
        ctl = NS(client=lambda _: NS(call_sync=call_sync), close=lambda: closed.append(1))

        def observe(*args):
            if mode == "unknown":
                raise a.ModelTimeout("Deadline reached before SDK dispatch")
            if mode == "cancel":
                model._cancelled = True
            if mode == "cancelled":
                raise asyncio.CancelledError()

        model.observe_sdk = observe
        ticks = [0, 4.5] if mode in ("early", "blind") else [0, 0, 4.5 if mode == "late" else 0]
        with (
            boundary if mode != "blind" else nullcontext(),
            patch.object(a, "os", NS(environ=NS(get=lambda *_: "offline"))),
            patch.object(a, "LLMCTL", NS(from_config=lambda _: ctl)),
            patch.object(a, "LLMRequest", NS),
            patch.object(a, "monotonic", side_effect=ticks),
            patch.object(o, "input_digest", return_value=""),
            patch.object(o, "request_view", return_value={}),
        ):
            if mode != "blind":
                self.assertIsNotNone(boundary.ident)
            expected = asyncio.CancelledError if mode == "cancelled" else a.ModelTimeout
            with self.assertRaises(expected) as caught:
                await observed.generate(request)
            self.assertIs(type(caught.exception), expected)
            row, = observed.calls
            self.assertEqual(closed, [1])
            self.assertIsNone(model._pending)
            self.assertEqual(len(calls), int(mode == "entered"))
            if mode == "entered":
                self.assertIs(row["sdk_entered"], True)
                self.assertIs(row["sdk_returned"], False)
                self.assertEqual(row["sdk_calls"], 1)
                return
            refused = mode in ("early", "late")
            self.assertIs(row["sdk_pending"], not refused)
            self.assertIs(row["sdk_entered"], None if mode == "blind" else False)
            self.assertEqual(row["sdk_calls"], None if mode == "blind" else 0)
            self.assertIsNone(row["sdk_returned"])
            self.assertIsNone(row["sdk_ok"])
            self.assertEqual(o.usage_reason(row), "sdk_not_entered" if refused else "sdk_pending")
            task.budget.model_calls = 2
            with self.assertRaises(a.ModelProviderError):
                await observed.generate(request)
            self.assertEqual(len(observed.calls), 2)
            self.assertIs(observed.calls[1]["adapter_entered"], False)
            self.assertEqual(closed, [1])

    async def test_early(self):
        await self.exercise("early")

    async def test_late(self):
        await self.exercise("late")

    async def test_conservative(self):
        for mode in ("blind", "unknown", "cancel", "cancelled", "entered"):
            with self.subTest(mode=mode):
                await self.exercise(mode)
