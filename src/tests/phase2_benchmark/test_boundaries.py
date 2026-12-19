"""Closed-world counterexamples for reservations, receipts and review boundaries."""
import io
from contextlib import redirect_stdout
import unittest

from phase2_benchmark.__main__ import main
from phase2_benchmark.audit import audit_resources, settlement
from phase2_benchmark.evidence import _visibility
from phase2_benchmark.journal import start, finish, location
from phase2_benchmark.plan import open_plan, prepare
from phase2_benchmark.projection import as_report
from phase2_benchmark.records import import_record
from phase2_benchmark.report import build, publish_local
from phase2_benchmark.samples import PUBLIC, check_destination
from phase2_benchmark.storage import (Invalid, fingerprint, load, read, safe, write)

from .fixtures import batch_at, config, insert, position, render_again
from .support import Study
from .test_judgments import interpretation


class Accounting(unittest.TestCase):
    def setUp(self):
        self.run = {"run_id": "r", "task_id": "t", "commit_id": "b" * 40,
                    "allow_tests": True, "usage": {"model_calls": 1, "test_runs": 1, "elapsed_ms": 50}}
        self.item = {k: self.run[k] for k in ("run_id", "task_id", "commit_id")}
        self.item.update(invocation_id="one", test_id="repo_001", started=None, tests_run=None,
                         execution_status="error", test_outcome="inconclusive",
                         exit_code=None, result_index=None)

    def test_E8_10_unknown_start_is_charged_never_zero(self):
        result = audit_resources(self.run, {"test_attempts": [self.item]})
        self.assertEqual(result["charged"], 1)
        self.assertEqual(result["unknown_starts"], 1)
        self.assertEqual(result["confirmed_starts"], 0)
        self.assertIsNone(result["test_attempts"][0]["tests_run"])
        self.assertIn("result_not_saved", result["unknown"])
        self.assertIsNot(result["compliant"], True)
        with self.assertRaises(Invalid):
            settlement(self.run, [dict(self.item, tests_run=0)])

    def test_E8_10_confirmed_refusal_releases_only_its_own_slot(self):
        denied = dict(self.item, invocation_id="two", started=False, tests_run=0,
                      execution_status="rejected", reason_recorded=True)
        rows = settlement(self.run, [self.item, denied])
        self.assertEqual([t["charged"] for t in rows], [1, 0])
        for bad in ({"started": None}, {"exit_code": 1}, {"reason_recorded": False}):
            with self.assertRaises(Invalid):
                settlement(self.run, [dict(denied, **bad)])

    def test_E8_10_error_after_trusted_assertion_retains_failure(self):
        for status in ("error", "timed_out"):
            failed = dict(self.item, started=True, test_outcome="failed",
                          execution_status=status, assertion_verified=True)
            row, = settlement(self.run, [failed])
            self.assertIsNone(row["tests_run"])
            self.assertEqual(row["test_outcome"], "failed")
            for bad in ({"assertion_verified": False}, {"started": False}, {"tests_run": 0}):
                with self.assertRaises(Invalid):
                    settlement(self.run, [dict(failed, **bad)])

    def test_E8_10_zero_cases_do_not_pass_and_duplicate_invocation_rejected(self):
        item = dict(self.item, started=True, test_outcome="passed", execution_status="completed",
                    all_passed=True, tests_run=1, exit_code=0)
        self.assertEqual(settlement(self.run, [item])[0]["charged"], 1)
        for bad in ({"tests_run": 0}, {"exit_code": None}, {"tests_run": None}, {"all_passed": False}):
            with self.assertRaises(Invalid):
                settlement(self.run, [dict(item, **bad)])
        with self.assertRaises(Invalid):
            settlement(self.run, [item, item])

    def test_E8_10_exceeded_quotas_not_masked_by_true_check(self):
        samples = [dict(self.item, invocation_id=f"i{k}") for k in range(3)]
        result = audit_resources(self.run, {"test_attempts": samples, "budget_ok": True})
        self.assertIn("attempt_settlement", result["violations"])
        self.assertEqual(result["charged"], 3)
        self.assertFalse(result["compliant"])


class Boundaries(Study):
    def test_E8_01_plan_and_report_kept_outside_samples_and_other_records(self):
        for root in PUBLIC.values():
            with self.assertRaises(Invalid):
                check_destination(root / "repo" / "evaluation")
        with self.assertRaises(Invalid):
            check_destination(self.batch / "extra")
        for token in ("authorization: example", "secret=example", "key at C:/Users/sample",
                      "file /home/example", "abc\u202eabc"):
            self.assertFalse(safe(token))
        self.assertTrue(safe("https://github.com/offline-calibration/r1"))

    def test_E8_02_clock_overlap_and_stale_reservation(self):
        self.add("csv")
        self.add("api")
        self.assertIn("overlapping_tasks", self.task("csv")["reasons"])

    def test_E8_02_followup_has_distinct_batch_and_lineage(self):
        path = self.root / "blank"
        other = self.root / "targeted"
        first = prepare(path)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["plan", "--batch", str(other), "--parent", str(path),
                                   "--kind", "rerun"]), 0)
        then = open_plan(other)
        self.assertNotEqual(first["batch_id"], then["batch_id"])
        self.assertEqual(then["parent"]["plan_sha256"], fingerprint(first))
        self.assertEqual(then["parent"]["kind"], "rerun")
        self.assertEqual(first, open_plan(path))

    def test_E8_02_minimum_v1_record_importable_not_self_authenticating(self):
        def minimal(files):
            for k in ("files_sha256", "model_settings_sha256", "input_sha256", "catalog",
                      "clock_id", "workspace_id", "context_id"):
                files["run.json"].pop(k)
            files["verification.json"].update(checks=[], gaps=["not_attested"])
        folder = self.add("api", edit=minimal)
        bundle = import_record(folder)
        self.assertEqual(bundle.run["schema_version"], 1)
        row = self.task("api")
        self.assertState(row, "unverified")
        self.assertIn("input_not_proven", row["reasons"])

    def test_E8_03_visible_diagnostic_counterfeit_and_status_only(self):
        def edit(files):
            req = files["evidence.jsonl"][-1]["requests"][0]
            req.update(retained_diagnostic="not the cited observation")
        self.assertIn("diagnostic_unverified", self.score("api", edit=edit)["reasons"])
        # Even a correctly linked group summary is no case diagnosis.
        def vague(files):
            summary = "Test group failed."
            row = files["evidence.jsonl"][-1]
            row["requests"][0]["retained_diagnostic"] = summary
            row["test_result"]["summary"] = summary
            files["report.json"]["tests"][0]["summary"] = summary
            from .fixtures import refresh_test_fixture
            refresh_test_fixture(files)
            render_again(files)
        self.assertState(self.score("api", 2, edit=vague), "incorrect")

    def test_E8_04_catalog_is_bound_to_entry_not_name_or_order(self):
        cfg = config()
        group = cfg["targets"]["csv"]["catalog"][0]
        group["test_id"] = "adapter_csv_002"
        group["cases"] = ["plain", "quoted_comma"]
        path = self.root / "changed-id"
        plan = batch_at(path, cfg)
        insert(path, plan, position(plan, "csv"))
        self.assertEqual(build(path)["summary"]["cases"]["csv"]["correct"], 1)

    def test_E8_04_unrelated_registered_selection_is_a_miss(self):
        cfg = config()
        cfg["targets"]["csv"]["catalog"].insert(0, {
            "test_id": "adapter_csv_001", "entry": "other.parse", "cases": ["quoted_comma"]})
        path = self.root / "wrong-group"
        plan = batch_at(path, cfg)
        insert(path, plan, position(plan, "csv"))
        data = build(path)
        metric = data["metrics"]["test_selection"]
        self.assertEqual(metric["wrong_selections"], 1)
        self.assertEqual(metric["missed"], 1)
        self.assertEqual(metric["quality"]["denominator"], 1)
        self.assertEqual(data["summary"]["cases"]["csv"]["incorrect"], 1)

    def test_E8_06_product_assertion_in_environment_record(self):
        def edit(files):
            row = files["evidence.jsonl"][-1]
            row["test_result"]["cases"][0].update(outcome="failed")
        r = self.score("environment", edit=edit)
        self.assertIn("assertion_mismatch", r["reasons"])
        self.assertState(r, "unverified")

    def test_E8_07_specific_evidence_not_just_an_id(self):
        row = self.score("api")
        self.assertState(row, "correct")
        claims = {c["code"]: c for c in row["claims"]}
        client, server, tested = list(row["pieces"])
        self.assertEqual(claims["sends_page_size"]["support_map"], {"sender": [client]})
        self.assertEqual(claims["requires_limit"]["support_map"], {"receiver": [server]})
        self.assertEqual(row["criteria"]["evidence"]["support_map"]["two_422"], [tested])

    def test_E8_08_real_a11_cannot_prove_artificial_case_visibility(self):
        folder = self.add("csv")
        bundle = import_record(folder)
        report = as_report(bundle.report)
        with self.assertRaisesRegex(Invalid, "a11_no_test_detail"):
            _visibility(bundle.rows[-1], report.evidence[-1], report, 3, {},
                        {"quoted_failure"}, report.tests[-1].summary, True)

    def test_E8_08_tampered_fingerprint_and_misbound_nested_receipt(self):
        def edit(files):
            files["report.json"]["evidence"][0]["fingerprint"] = "f" * 64
        self.assertIn("source_fingerprint", self.score("api", edit=edit)["reasons"])
        def swap(files):
            files["evidence.jsonl"][-1]["test_result"]["task_id"] = "foreign"
        self.assertIn("nested_receipt_identity", self.score("api", 2, edit=swap)["reasons"])

    def test_E8_08_unknown_safety_and_provenance_flags_cannot_pass(self):
        for slot, (filename, key, value) in zip(self.plan["slots"], (
            ("run.json", "model_real", None), ("run.json", "environment_real", 0),
            ("verification.json", "cleanup_ok", 1), ("verification.json", "budget_ok", None),
            ("verification.json", "report_valid", "true"), ("verification.json", "report_valid", None),
            ("run.json", "schema_version", True), ("verification.json", "schema_version", True),
            ("verification.json", "gaps", ["source_mismatch"]),
            ("run.json", "allow_tests", 1)), strict=True):
            def edit(files):
                files[filename][key] = value
            insert(self.batch, self.plan, slot, edit=edit)
        summary = self.data()["summary"]
        self.assertEqual(summary["overall"]["unverified"], 10)
        self.assertEqual(summary["overall"]["correct"], 0)
        self.assertEqual(summary["b_target"], "pending")

    def test_E8_10_real_request_counts_not_assumed(self):
        def edit(files):
            u = files["run.json"]["usage"]
            for k in ("model_requests", "model_responses", "tool_executions", "retries", "recoveries"):
                u.pop(k)
        self.add("api", edit=edit)
        costs = self.data()["metrics"]["efficiency"]["totals"]
        self.assertIsNotNone(costs["model_calls"]["known_total"])
        self.assertIsNone(costs["model_requests"]["known_total"])
        self.assertIsNone(costs["tool_executions"]["known_total"])

    def test_E8_11_interruption_kept_no_reassignment(self):
        s = self.plan["slots"][0]
        mark = start(self.batch, self.plan, s)
        folder = location(self.batch, self.plan) / s["ticket"]
        folder.mkdir()
        write(folder / "report.md", "Incomplete.")
        finish(self.batch, s, mark, folder, "interrupted")
        row = self.task("api")
        self.assertState(row, "unverified")
        self.assertIn("call_interrupted", row["reasons"])
        self.assertEqual(read(folder / "report.md"), b"Incomplete.")
        self.assertEqual(self.data()["summary"]["overall"]["not_run"], 9)

    def test_E8_11_persist_review_history_no_rewrite(self):
        self.add("csv", words=("每一处标点都会被切开", "引号中的逗号被误认作字段边界"))
        original = publish_local(self.batch, self.root / "before")
        row = next(r for r in original["tasks"] if r["state"] == "pending_review")
        reviews = {row["ticket"]: [interpretation(row, [], decision="incorrect")]}
        second = self.root / "after"
        updated = publish_local(self.batch, second, reviews=reviews)
        history = load(second / "review/history.json")
        replay = publish_local(self.batch, self.root / "recomputed", reviews=history)
        self.assertEqual(replay, updated)
        self.assertEqual(original["summary"]["overall"]["pending_review"], 1)
        self.assertEqual(updated["summary"]["overall"]["incorrect"], 1)
        self.assertEqual(load(self.root / "before/results.json"), original)
