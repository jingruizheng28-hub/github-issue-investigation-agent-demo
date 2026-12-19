from contextlib import redirect_stdout
import io
from itertools import product
from unittest.mock import patch

from phase2_benchmark.__main__ import main
from phase2_benchmark.metrics import measure, ratio, results_by_group
from phase2_benchmark.report import markdown, publish_local
from phase2_benchmark.samples import ORDER
from phase2_benchmark.storage import Invalid, digest, load, read
from .fixtures import ALTERNATE, WRONG, insert
from .support import Study


def example(counts, pending=False):
    """One row per planned slot. Deliberately interleaved, no model fixtures."""
    rows = []
    for i in range(3):
        for (case, n), good in zip(ORDER.items(), counts, strict=True):
            if i < n:
                state = "correct" if i < good else "incorrect"
                if pending and case == "environment" and i == 1:
                    state = "pending_review"
                rows.append({"ticket": f"example-{len(rows)}", "case": case,
                             "actual": True, "state": state})
    return rows


def hashes(path):
    return {p.relative_to(path).as_posix(): digest(read(p, 4_000_000))
            for p in path.rglob("*") if p.is_file()}


class Metrics(Study):
    def test_E8_09_five_examples(self):
        for hits, pending, status in (
                ((2, 2, 2, 2), False, "met"),
                ((3, 1, 2, 2), False, "met"),
                ((3, 3, 2, 1), False, "missed"),
                ((2, 1, 2, 2), False, "missed"),
                ((3, 2, 2, 1), True, "pending")):
            outcome = results_by_group(example(hits, pending))
            self.assertEqual(outcome["b_target"], status)
            self.assertEqual(outcome["cases"]["csv"]["correct"], hits[1])
            self.assertEqual(outcome["groups"]["guard"]["planned"], 4)
            self.assertIsNone(outcome["team_release_threshold"])
            self.assertFalse(outcome["release_enabled"])

    def test_E8_09_all_1024_ten_bit_outcomes_and_30_gaps(self):
        for states in product(("correct", "incorrect"), repeat=10):
            rows = example((0, 0, 0, 0))
            for r, state in zip(rows, states, strict=True):
                r["state"] = state
            misses = [r["case"] for r in rows if r["state"] == "incorrect"]
            expected = len(misses) <= 2 and not {"uncertain", "environment"}.intersection(misses)
            self.assertEqual(results_by_group(rows[::-1])["b_target"] == "met", expected)
        for pos, state in product(range(10), ("not_run", "unverified", "pending_review")):
            rows = example((3, 3, 2, 2))
            rows[pos]["state"] = state
            rows[pos]["actual"] = state != "not_run"
            summary = results_by_group(rows)
            self.assertEqual(summary["b_target"], "pending")
            self.assertEqual(summary["overall"]["planned"], 10)
            self.assertEqual(summary["overall"]["decidable"], 9)
        invalid = example((3, 3, 2, 2))
        with self.assertRaises(Invalid):
            results_by_group(invalid[:-1])
        invalid[1]["ticket"] = invalid[0]["ticket"]
        with self.assertRaises(Invalid):
            results_by_group(invalid)

    def test_E8_10_all_wrong_still_repeatable(self):
        for slot in self.plan["slots"]:
            insert(self.batch, self.plan, slot, words=WRONG[slot["case"]],
                   reverse=slot["occurrence"] == 2)
        data = self.data()
        self.assertEqual(data["summary"]["overall"]["incorrect"], 10)
        self.assertEqual(data["summary"]["b_target"], "missed")
        self.assertEqual(data["metrics"]["repeatability"]["overall"]["numerator"], 8)
        self.assertEqual(data["metrics"]["repeatability"]["overall"]["denominator"], 8)

    def test_E8_10_heterogeneous_words_missing_tokens_and_real_zero(self):
        self.add("csv")
        def edit(files):
            files["run.json"]["usage"].update(input_tokens=0, output_tokens=20)
        self.add("csv", 2, words=ALTERNATE["csv"], edit=edit, reverse=True)
        data = self.data()
        m = data["metrics"]
        self.assertEqual(len(m), 8)
        self.assertEqual(m["repeatability"]["overall"], dict(ratio(1, 1, 7), planned=8))
        self.assertEqual(m["repeatability"]["cases"]["csv"]["missing"], 2)
        costs = m["efficiency"]["totals"]
        self.assertEqual(costs["input_tokens"]["known_total"], 0)
        self.assertEqual(costs["input_tokens"]["covered"], 1)
        self.assertEqual(costs["output_tokens"]["known_total"], 20)
        self.assertIsNone(m["efficiency"]["currency_cost"])
        self.assertEqual(data["summary"]["overall"]["not_run"], 8)

    def test_E8_10_zero_denominator_and_unknown(self):
        data = self.data()
        m = data["metrics"]
        self.assertIsNone(m["efficiency"]["totals"]["model_calls"]["known_total"])
        self.assertEqual(m["repeatability"]["overall"]["status"], "unknown")
        self.assertEqual(m["evidence_coverage"]["model"]["supported"]["status"], "not_applicable")
        self.assertEqual(m["budget_cleanup"]["compliant"]["status"], "unknown")
        self.assertEqual(ratio(0, 0)["status"], "not_applicable")
        self.assertEqual(ratio(0, 0, 1)["status"], "unknown")

    def test_E8_10_selection_missed_hit_and_unapproved(self):
        self.add("api", omit=("test",))
        self.add("csv")
        self.add("uncertain")
        m = self.data()["metrics"]["test_selection"]
        self.assertEqual(m["hit"]["numerator"], 1)
        self.assertEqual(m["hit"]["denominator"], 2)
        self.assertEqual(m["missed"], 1)
        self.assertEqual(m["unauthorized"], 1)
        self.assertEqual(m["quality"], ratio(1, 1))

    def test_E8_10_claim_dedup_conjunction_support_and_contradiction(self):
        row = self.score("api", words=("客户端发送 page_size，并且测试全部通过", "客户端发送page_size"))
        claims = [c for c in row["claims"] if c["origin"] == "model"]
        self.assertEqual(len(claims), 2)
        self.assertEqual({c["status"] for c in claims}, {"refuted", "supported"})
        stats = self.data()["metrics"]
        self.assertEqual(stats["evidence_coverage"]["model"]["supported"], ratio(1, 2))
        self.assertEqual(stats["unsupported_claims"]["model"]["rate"], ratio(1, 2))
        self.assertEqual(stats["unsupported_claims"]["model"]["breakdown"]["refuted"], 1)

    def test_E8_10_unresolved_claim_never_supported(self):
        self.add("csv", words=("难以自动判读的因果描述", "decode 返回三列"))
        data = self.data()
        claims = data["metrics"]["evidence_coverage"]["model"]
        self.assertEqual(claims["pending"], 1)
        self.assertEqual(claims["referenced"]["numerator"], 2)
        self.assertEqual(claims["resolvable"]["numerator"], 2)
        self.assertEqual(claims["supported"], ratio(1, 2, 1))
        self.assertEqual(data["summary"]["overall"]["pending_review"], 1)

    def test_E8_11_machine_markdown_and_recalculation_exact(self):
        for slot in self.plan["slots"]:
            insert(self.batch, self.plan, slot, reverse=(slot["occurrence"] == 2))
        before = hashes(self.batch)
        a, b = self.root / "a", self.root / "b"
        with patch("socket.socket.connect", side_effect=AssertionError("network")), \
             patch("subprocess.Popen", side_effect=AssertionError("process")):
            data = publish_local(self.batch, a)
            with redirect_stdout(io.StringIO()):
                exit_code = main(["score", "--batch", str(self.batch), "--out", str(b),
                                  "--reviews", str(a / "review/history.json")])
            self.assertEqual(exit_code, 0)
        self.assertEqual(before, hashes(self.batch))
        self.assertEqual(hashes(a), hashes(b))
        stored = load(a / "results.json")
        self.assertEqual(data, stored)
        self.assertEqual(markdown(stored), read(a / "REPORT.md").decode())
        self.assertEqual(measure(stored["tasks"]), (data["summary"], data["metrics"]))
        self.assertEqual(stored["real_performance"], "not_measured")
        self.assertEqual(len(stored["tasks"]), 10)
        for row in data["tasks"]:
            record = load(a / row["evidence_file"])
            self.assertEqual(record["task_id"], row["task_id"])
            for name, expected in record["hashes"].items():
                self.assertEqual(digest(read(self.batch / "check-inputs" / row["ticket"] / name)),
                                 expected)
        with self.assertRaises(Invalid):
            publish_local(self.batch, a)
        self.assertEqual(hashes(a), hashes(b))

    def test_E8_12_import_does_not_score_or_dispatch(self):
        path = self.add("environment")
        before = hashes(self.batch)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["import", "--record", str(path)]), 0)
        self.assertIn('"scored": false', stdout.getvalue())
        self.assertEqual(before, hashes(self.batch))
