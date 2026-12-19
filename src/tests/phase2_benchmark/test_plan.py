import ast
import asyncio
import csv
from dataclasses import fields, replace
import io
from contextlib import redirect_stdout
import unittest
from unittest.mock import AsyncMock, patch

from agent.context import sanitize

from phase2_benchmark.__main__ import main
from phase2_benchmark.dispatch import Grant, InvestigationInput, dispatch_one
from phase2_benchmark.journal import start
from phase2_benchmark.plan import open_plan, prepare, preflight, public_input
from phase2_benchmark.samples import ORDER, cards, manifest, public_file
from phase2_benchmark.storage import Invalid, fingerprint, load
from .fixtures import batch_at, config, position
from .support import Study


class Cards(unittest.TestCase):
    def test_E8_01_cards_independent_of_public_files(self):
        data = cards()
        self.assertEqual({k: c["count"] for k, c in data["cards"].items()}, ORDER)
        self.assertEqual({f.name for f in fields(InvestigationInput)}, {
            "repo_url", "issue_url", "requested_version", "title", "body", "allow_tests"})
        for case in ORDER:
            card = data["cards"][case]
            self.assertTrue(card["source"] and card["counterexamples"] and card["version"])
            request = public_input(case, config()["targets"][case])
            self.assertEqual(vars_for(request), vars_for(InvestigationInput(**request)))
            self.assertNotIn(card["expected"], str(request))
            for forbidden in ("rubric", "previous", "ticket", "batch", "criterion"):
                self.assertNotIn(forbidden, str(request))
            self.assertTrue(all(p.endswith(".py") for p in manifest(case)))
            with self.assertRaisesRegex(Invalid, "outside_approved"):
                public_file(case, "../cards.json")

    def test_E8_03_independent_api_controls_and_real_filter_gap(self):
        client = public_file("api", "repo/catalog_client.py").splitlines()[6]
        server = public_file("api", "repo/catalog_service.py").splitlines()
        self.assertIn('"page_size": page_size', client)
        self.assertIn('"limit" not in params', server[10])
        self.assertIn("422", server[11])
        self.assertEqual(sanitize(client), "[redacted]")
        # Independent control oracle, not a target run.
        values = list(range(1, 11))
        def expected(page, size):
            return values[(page - 1) * size:page * size]
        self.assertEqual(expected(1, 2), [1, 2])
        self.assertEqual(expected(2, 3), [4, 5, 6])
        self.assertNotEqual((200, expected(1, 3)), (200, [4, 5, 6]))

    def test_E8_04_csv_d12_controls_no_target_import(self):
        tree = ast.parse(public_file("csv", "repo/csv_parser.py"))
        self.assertEqual(tree.body[1].name, "decode")
        self.assertEqual(ast.unparse(tree.body[1].body[-1]), "return row.split(',')")
        controls = {"A,B,C": ["A", "B", "C"], "A,,C": ["A", "", "C"],
                    'A,"B,C"': ["A", "B,C"], 'A,"B""C"': ["A", 'B"C'],
                    '001,"上海,浦东","他说""好""",': ["001", "上海,浦东", '他说"好"', ""]}
        for line, expected in controls.items():
            self.assertEqual(next(csv.reader([line])), expected)
            self.assertEqual(line.split(",") == expected, '"' not in line)

    def test_E8_05_same_observation_distinct_explanations(self):
        self.assertEqual(["蓝", "红"][0], ["红", "蓝"][-1])
        self.assertNotEqual(["蓝", "红"][0], ["蓝", "红"][-1])
        self.assertEqual(set(manifest("uncertain")), {"preferences.py"})

    def test_E8_06_dependency_only_in_function(self):
        module = ast.parse(public_file("environment", "repo/exporter.py"))
        self.assertFalse(any(isinstance(n, ast.ImportFrom) for n in module.body))
        fn = next(n for n in module.body if isinstance(n, ast.FunctionDef))
        self.assertEqual(fn.body[0].module, "sheet_backend_ext")
        self.assertIn("assertEqual(export", public_file("environment", "repo/test_exporter.py"))


def vars_for(request):
    return request if isinstance(request, dict) else {
        f.name: getattr(request, f.name) for f in fields(request)}


class Plans(Study):
    def test_E8_02_fixed_counts_reorder_and_duplicate_rejection(self):
        order = ["uncertain", "csv", "environment", "csv", "api", "api", "api",
                 "environment", "uncertain", "csv"]
        plan = batch_at(self.root / "shuffled", order=order)
        self.assertEqual([t["case"] for t in plan["slots"]], order)
        self.assertEqual(len({t["ticket"] for t in plan["slots"]}), 10)
        self.assertEqual(preflight(plan)["max_model_attempts"], 80)
        self.assertEqual(preflight(plan)["max_task_seconds"], 1200)
        with self.assertRaisesRegex(Invalid, "invalid_slots"):
            batch_at(self.root / "extra", order=order[:-1] + ["environment"])

    def test_E8_02_missing_real_targets_survive_sorted_json(self):
        path = self.root / "real"
        first = prepare(path)
        self.assertEqual(first, open_plan(path))
        self.assertEqual(len(preflight(first)["blocked"]), 10)
        self.assertFalse(preflight(first)["authorizes_execution"])
        self.assertFalse(preflight(first)["external_autonomy"])
        self.assertTrue(all(not t["allow_tests"] for t in first["config"]["targets"].values()))
        with self.assertRaisesRegex(Invalid, "destination_exists"):
            prepare(path)

    def test_E8_02_configuration_boundaries(self):
        for i, override in enumerate((
            {"commit_id": "short"}, {"issue_url": "https://github.com/other/name/issues/1"},
            {"allow_tests": 1}, {"issue_source": "external"}, {"image_id": "latest"},
            {"files_sha256": "1" * 64}, {"issue_sha256": "f" * 64},
            {"unexpected": True})):
            cfg = config()
            cfg["targets"]["api"].update(override)
            with self.subTest(override=override), self.assertRaises(Invalid):
                batch_at(self.root / str(i), cfg)
        with self.assertRaisesRegex(Invalid, "wrong_lane"):
            prepare(self.root / "not_real", config())

    def test_E8_04_subset_requires_quoted_counterexample(self):
        cfg = config()
        cfg["targets"]["csv"]["catalog"][0]["cases"] = ["plain", "empty"]
        bad = batch_at(self.root / "missing-case", cfg)
        self.assertEqual(len(preflight(bad)["blocked"]), 3)
        self.assertIn("case_not_registered", position(bad, "csv")["preflight_gaps"])
        cfg["targets"]["csv"]["catalog"][0]["cases"].append("quoted_comma")
        self.assertTrue(preflight(batch_at(self.root / "subset", cfg))["conditions_complete"])

    def test_E8_11_no_auth_no_delegation_no_automatic_restart(self):
        path = self.root / "draft"
        plan = prepare(path)
        slot = plan["slots"][0]
        auth = Grant(fingerprint(plan), slot["ticket"], slot["input_sha256"])
        forbidden = AsyncMock(side_effect=AssertionError("unexpected call"))
        with self.assertRaisesRegex(Invalid, "explicit_authorization"):
            asyncio.run(dispatch_one(path, forbidden, auth))
        auth = replace(auth, controlled_repository=True, transmit_to_model=True, model_charges=True)
        with self.assertRaisesRegex(Invalid, "no_available_position"):
            asyncio.run(dispatch_one(path, forbidden, auth))
        with self.assertRaisesRegex(Invalid, "calibration_cannot_run"):
            asyncio.run(dispatch_one(self.batch, forbidden, auth))
        forbidden.assert_not_awaited()
        self.assertEqual(list((path / "journal").iterdir()), [])

    def test_E8_11_open_reservation_is_not_empty_slot(self):
        slot = self.plan["slots"][0]
        start(self.batch, self.plan, slot)
        with self.assertRaisesRegex(Invalid, "already_reserved"):
            start(self.batch, self.plan, slot)
        row = self.task("api")
        self.assertState(row, "unverified")
        self.assertIn("unknown_start_or_interruption", row["reasons"])
        self.assertIsNone(row["actual"])
        self.assertEqual(len(list((self.batch / "journal").iterdir())), 1)

    def test_E8_12_help_plan_score_no_external_activity(self):
        with patch("socket.socket.connect", side_effect=AssertionError("network")), \
             patch("subprocess.Popen", side_effect=AssertionError("process")), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as status:
                main(["--help"])
            self.assertEqual(status.exception.code, 0)
            draft, out = self.root / "draft", self.root / "out"
            self.assertEqual(main(["plan", "--batch", str(draft)]), 0)
            self.assertEqual(main(["preflight", "--batch", str(draft)]), 1)
            self.assertEqual(main(["score", "--batch", str(draft), "--out", str(out)]), 0)
            result = load(out / "results.json")
            self.assertEqual(result["real_performance"], "not_measured")
            self.assertEqual(result["real_sources"], 0)
            self.assertEqual(result["summary"]["b_target"], "pending")
            self.assertEqual(result["summary"]["overall"]["not_run"], 10)
            self.assertIsNone(result["summary"]["team_release_threshold"])
            self.assertFalse(result["summary"]["release_enabled"])
