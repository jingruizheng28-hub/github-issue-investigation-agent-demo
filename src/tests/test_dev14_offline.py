"""Compare two stop reasons at the assessment boundary only."""
import unittest
from types import SimpleNamespace

from phase2_benchmark import native
from phase2_benchmark.evidence import Proof


class StopReasonTests(unittest.TestCase):
    def assess(self, reason):
        row = dict(actual=True, source_matched=True, resources=dict(compliant=True), issues=[])
        run = dict(model_real=True, environment_real=True, status="stopped",
                   stop_reason=reason, failure_stage=None)
        checks = ("terminal", "identity", "permission", "sdk_boundary", "sandbox_receipts",
                  "settlement", "provenance", "clock", "budget", "cleanup", "report")
        verdict = dict(checks=dict.fromkeys(checks, True), outcome="consistent",
                       report_valid=True, cleanup_ok=True, budget_ok=True)
        report = SimpleNamespace(hypotheses=[], evidence=[], sufficient=False)
        proof = Proof()
        native._finish_assessment(row, run, verdict, True, "uncertain", report, proof)
        return row, proof

    def test_no_useful_action(self):
        row, proof = self.assess("no_useful_action")
        self.assertEqual(proof.gaps, set())
        self.assertIs(row["source_verified"], True)
        self.assertNotIn("native_terminal_unverified", row["issues"])

    def test_deadline_exceeded(self):
        row, proof = self.assess("deadline_exceeded")
        self.assertEqual(proof.gaps, {"native_terminal_unverified"})
        self.assertIs(row["source_verified"], False)
        self.assertEqual(row["diagnostic"]["state"], "unverified")
        self.assertIn("native_terminal_unverified", row["issues"])
