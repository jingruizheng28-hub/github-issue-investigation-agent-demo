"""Synthetic terminal branches only. No custody records or authorization."""
import unittest
from unittest.mock import patch

from phase2_benchmark import metrics, native
from phase2_benchmark.engine import blocks_successor
from phase2_benchmark.samples import ORDER


CHECKS = ("terminal", "identity", "permission", "sdk_boundary", "sandbox_receipts",
          "settlement", "provenance", "clock", "budget", "cleanup", "report")


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(actual=True, source_matched=True, source_verified=False,
                        resources=dict(compliant=True), issues=[])
        self.run = dict(model_real=True, environment_real=True, status="completed",
                        stop_reason="completed", failure_stage=None)
        self.v = dict(checks=dict.fromkeys(CHECKS, True), outcome="consistent",
                      cleanup_ok=True, report_valid=True, budget_ok=True,
                      gaps=["service_processing_unobserved", "root_cause_requires_independent_review"])

    def finish(self, *, case="uncertain", confirmed=True, gaps=(), grade="incorrect"):
        proof = native.Proof(gaps=set(gaps))
        report = object()

        def judge(key, projection, evidence):
            self.assertEqual(key, case)
            self.assertIs(projection, report)
            self.assertIs(evidence, proof)
            # Probe the input at call time, independent of the case rubric.
            return dict(state="unverified" if evidence.gaps else grade,
                        reasons=sorted(evidence.gaps), source_verified=bool(evidence.gaps))

        with patch.object(native, "decide", side_effect=judge) as call:
            native._finish_assessment(self.row, self.run, self.v, confirmed, case, report, proof)
            call.assert_called_once()
        self.assertEqual(self.row["state"], self.row["diagnostic"]["state"])
        return self.row

    def rejected(self, **kwargs):
        row = self.finish(**kwargs)
        self.assertIs(row["source_verified"], False)
        self.assertEqual(row["state"], "unverified")
        self.assertTrue(row["diagnostic"]["reasons"])

    def test_grade_independent_of_source(self):
        for grade in ("correct", "incorrect", "pending_review"):
            with self.subTest(grade=grade):
                row = self.finish(grade=grade)
                self.assertIs(row["source_verified"], True)
                self.assertEqual(row["state"], grade)

    def test_required_checks(self):
        for name in CHECKS:
            for value in (None, False, 1, "absent"):
                with self.subTest(name=name, value=value):
                    self.setUp()
                    if value == "absent":
                        del self.v["checks"][name]
                    else:
                        self.v["checks"][name] = value
                    self.rejected()
        self.v["checks"] = {}
        self.rejected()

    def test_independent_prerequisites(self):
        for target, name, value in (
                ("row", "source_matched", False), ("row", "actual", 1),
                ("row", "resources", dict(compliant=None)),
                ("row", "issues", ["previous_release_or_order_unverified"]),
                ("run", "model_real", False), ("run", "environment_real", 1),
                ("run", "failure_stage", "investigation"), ("run", "status", "failed"),
                ("run", "stop_reason", None), ("run", "stop_reason", "task_cancelled"),
                ("run", "stop_reason", "unrecoverable_error"),
                ("v", "outcome", "incomplete"), ("v", "cleanup_ok", None),
                ("v", "budget_ok", False), ("v", "report_valid", 1)):
            with self.subTest(target=target, name=name, value=value):
                self.setUp()
                getattr(self, target)[name] = value
                self.rejected()
                if name in ("issues", "resources", "status", "stop_reason", "outcome"):
                    self.assertTrue(blocks_successor(self.row))

    def test_sdk_and_diagnostic(self):
        for value in ([], False, None):
            self.setUp()
            self.rejected(confirmed=value)
            self.assertIn("sdk_content_unobserved", self.row["issues"])
        self.setUp()
        self.rejected(gaps={"native_diagnostic_unverified"})
        self.assertIs(self.row["native_release"], True)

    def test_fixed_denominators(self):
        rows = []
        for index, case in enumerate(case_name for case_name, number in ORDER.items() for _ in range(number)):
            self.setUp()
            self.row.update(actual=False, case=case, ticket=str(index))
            self.run["model_real"] = False
            self.rejected(case=case)
            self.assertTrue(blocks_successor(self.row))
            rows.append(self.row)
        metrics.results_by_group(rows)
        totals = metrics.counts(rows)
        self.assertEqual((totals["planned"], totals["unverified"], totals["decidable"]),
                         (10, 10, 0))
