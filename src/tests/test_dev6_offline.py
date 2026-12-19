import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from agent import openminion_adapter as adapter
from agent.orchestrator import _remember
from environment import storage
from environment.checkout import file_stamp
from phase2_benchmark.native import _linked_detail, _native_diagnostic


class Offline(unittest.TestCase):
    def test_dispatch(self):
        request = NS(messages=[], tools=[], max_output_tokens=1)
        for left, cancel, expected in [(2.8, False, 2), (.9, False, None), (3, True, None)]:
            ctl = Mock()
            clock = [0]
            model = adapter.OpenMinionAdapter()

            def observe(payload, provider):
                clock[0] = 5 - left
                model._cancelled = cancel

            model.observe_sdk = observe
            with patch.object(adapter, "LLMCTL") as factory, patch.object(
                    adapter, "monotonic", lambda: clock[0]), patch.object(
                    adapter, "LLMRequest", NS), patch.object(adapter, "_normalize"):
                factory.from_config.return_value = ctl
                call = ctl.client.return_value.call_sync
                if expected is None:
                    with self.assertRaises(adapter.ModelTimeout):
                        model._generate(request, 5)
                    call.assert_not_called()
                else:
                    model._generate(request, 5)
                    call.assert_called_once()
                    self.assertEqual(call.call_args.args[0].metadata["timeout_seconds"], expected)
                factory.from_config.assert_called_once()
                ctl.close.assert_called_once()

    def test_partial(self):
        text = "x" * 450
        ctx = NS(evidence={"a": NS(excerpt=text)})
        for length, expected in [(64, set()), (450, {"a"}), (64, {"a"})]:
            data = {"issue": text, "evidence": [{"ids": ["a"], "excerpt": text[:length]}]}
            _remember(ctx, NS(included_ids=("a",), messages=[NS(role="user", content=json.dumps(data))]))
            self.assertEqual(ctx._model_seen, expected)

    def test_receipt(self):
        names = ["test_first_page", "test_second_page"]
        group = "pagination_repro"
        card = dict(registration=dict(entry="check_pagination", id=group, required=names))
        groups = {group: dict(entry="check_pagination", cases=names)}
        test = NS(test_id=group, started=True, execution_status=NS(value="completed"),
                  test_outcome=NS(value="failed"))
        receipt = dict(test_id=group, attributed=True, scope_verified=True, stage="case",
                       started=True, supervisor_start=True, diagnostics_truncated=False,
                       plan=dict(selected=names), final_cases=2, confirmed_cases=2, assertions=2,
                       status="completed", ran=names, cases=[
                           dict(test=k, category="failures", assertion_at=i, http_status=422, missing="limit")
                           for i, k in enumerate(names, 1)])
        text = " ".join(k + " HTTP 422 missing limit." for k in names)

        def facts(body):
            return _native_diagnostic("api", card, groups, test, receipt, json.dumps(dict(text=body)))

        self.assertEqual(facts(text), {"two_422"})
        self.assertFalse(facts(text.replace("422", "200")))
        self.assertFalse(facts(""))
        receipt["test_id"] = "other"
        self.assertFalse(facts(text))

    def test_reference(self):
        q = dict(level="sdk_input", source_matches=True, visibility="retained",
                 detail="full", status_retained=True, request_index=3)
        ref = dict(kind="supporting", request_index=3)
        self.assertTrue(_linked_detail([q], ref))
        self.assertFalse(_linked_detail([], ref))
        self.assertFalse(_linked_detail([q], {}))
        self.assertFalse(_linked_detail([q], dict(ref, request_index=2)))
        self.assertFalse(_linked_detail([dict(q, visibility="partial")], ref))

    def test_tree(self):
        inspect = next(c._inspect for c in vars(storage).values()
                       if isinstance(c, type) and "_inspect" in vars(c))
        manager = NS(registry=NS(other_owners=lambda *a, **kw: {}))
        for change in ("same", "mtime", "extra", "missing", "directory"):
            with tempfile.TemporaryDirectory(dir=".") as tmp:
                root = Path(tmp)
                folder = root / "lib"
                folder.mkdir()
                dep = folder / "catalog_client.py"
                dep.touch()
                tree = NS(blobs={"lib/catalog_client.py": None},
                          stamps={"lib/catalog_client.py": file_stamp(dep.lstat())},
                          directories={"": storage._identity(root), ".git/": "",
                                       "lib/": storage._identity(folder)})
                if change == "mtime":
                    os.utime(dep, (1000000000, 1000000000))
                elif change == "extra":
                    (root / "extra").touch()
                elif change == "missing":
                    dep.unlink()
                elif change == "directory":
                    folder.rename(root / "old")
                    folder.mkdir()
                    (root / "old" / dep.name).rename(dep)
                    (root / "old").rmdir()
                if change == "same":
                    inspect(manager, {}, root, mount_budget=lambda: 1, tree=tree)
                else:
                    with self.assertRaises(storage.Failure):
                        inspect(manager, {}, root, mount_budget=lambda: 1, tree=tree)
