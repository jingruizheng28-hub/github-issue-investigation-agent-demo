"""Exercise the handoff boundary without ever providing a runnable model."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

from phase2_benchmark.dispatch import Grant, dispatch_one
from phase2_benchmark.engine import blocks_successor
from phase2_benchmark.journal import start
from phase2_benchmark.plan import prepare
from phase2_benchmark.storage import Invalid, fingerprint
from .fixtures import config
from .support import Study


def unopened_config():
    # Local shape check only. No fixture is represented as a completed real run.
    cfg = config()
    cfg["versions"].update(pr6="pending6", pr7="pending7", sdk="unknown", model="disabled")
    for i, target in enumerate(cfg["targets"].values(), 1):
        url = f"https://github.com/unopened-control/r{i}"
        target.update(repo_url=url, issue_url=url + "/issues/1")
    return cfg


class Serial(Study):
    def test_E8_11_admission_needs_scope_exact_pin_and_grant(self):
        path = self.root / "negative"
        p = prepare(path, unopened_config())
        slot = p["slots"][0]
        g = Grant(fingerprint(p), slot["ticket"], slot["input_sha256"], True, True, True, True)
        forbidden = AsyncMock(side_effect=AssertionError("unexpected real call"))
        for bad in ({"ticket": p["slots"][1]["ticket"]}, {"input_sha256": "d" * 64},
                    {"plan_sha256": "0" * 64}, {"model_charges": 1}, {"transmit_to_model": False},
                    {"controlled_repository": False}, {"allow_tests": False}):
            with self.assertRaises(Invalid):
                asyncio.run(dispatch_one(path, forbidden, replace(g, **bad)))
        with self.assertRaisesRegex(Invalid, "pr7_entry_required"):
            asyncio.run(dispatch_one(path, None, g))
        self.assertEqual(list((path / "journal").iterdir()), [])
        forbidden.assert_not_awaited()

    def test_E8_11_open_first_reservation_blocks_next_slot(self):
        path = self.root / "stopped"
        p = prepare(path, unopened_config())
        first, next_slot = p["slots"][:2]
        start(path, p, first)
        g = Grant(fingerprint(p), next_slot["ticket"], next_slot["input_sha256"],
                  True, True, True, True)
        forbidden = AsyncMock(side_effect=AssertionError("unexpected real call"))
        with self.assertRaisesRegex(Invalid, "unknown_start_or_interruption"):
            asyncio.run(dispatch_one(path, forbidden, g))
        forbidden.assert_not_awaited()
        self.assertEqual(len(list((path / "journal").iterdir())), 1)

    def test_E8_11_cancelled_unknown_or_incomplete_release_stops_dispatch(self):
        row = self.score("api")
        self.assertFalse(blocks_successor(row))
        self.assertTrue(blocks_successor(dict(row, stop_reason="task_cancelled")))
        self.assertTrue(blocks_successor(dict(row, actual=None)))
        self.assertTrue(blocks_successor(dict(row, resources=None)))
        row["pr7"]["checks"]["start_known"] = None
        self.assertTrue(blocks_successor(row))

    def test_E8_08_dual_source_case_diagnostics_are_bound(self):
        from phase2_benchmark.storage import canonical
        def change(files):
            observed = {"id": "quoted_comma", "input": 'A,"B,C"', "outcome": "failed",
                        "actual": ["A", '"B', 'C"']}
            text = canonical([observed]).decode()
            row = files["evidence.jsonl"][-1]
            row["test_result"]["summary"] = text
            row["requests"][0]["retained_diagnostic"] = text
            files["report.json"]["tests"][0]["summary"] = text
            from .fixtures import render_again
            from .fixtures import refresh_test_fixture
            refresh_test_fixture(files)
            render_again(files)
        self.assertState(self.score("csv", edit=change), "correct")
        def swap(files):
            change(files)
            row = files["evidence.jsonl"][-1]
            text = row["test_result"]["summary"].replace("quoted_comma", "plain")
            row["test_result"]["summary"] = text
            row["requests"][0]["retained_diagnostic"] = text
            files["report.json"]["tests"][0]["summary"] = text
            from .fixtures import render_again
            from .fixtures import refresh_test_fixture
            refresh_test_fixture(files)
            render_again(files)
        self.assertIn("visible_case_mismatch", self.score("csv", 2, edit=swap)["reasons"])
