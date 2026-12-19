"""Static-only controls for early expiry and short-lived trusted readers."""
import hashlib
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from environment.discovery import scan, structure
from sandbox_images.rules import CASES, eligibility

from .catalog_support import GOOD, csv_source
from .support import note
from .test_round2 import static_scan


class DeadlineChecks(unittest.TestCase):
    def test_T1_original_five_ms_boundaries(self):
        files = {"check_x.py": GOOD, "requirements.txt": "flask\n"}
        fields = None
        for edge, seen in ((1, 0), (2, 1), (3, 2), (500, 2)):
            ticks = []

            def clock():
                ticks.append(0.0 if len(ticks) < edge else 0.006)
                return ticks[-1]

            with patch.object(scan.subprocess, "Popen", side_effect=AssertionError) as launch, \
                    patch.object(scan, "read_dependencies", wraps=scan.read_dependencies) as hints, \
                    patch.object(scan, "analyze", wraps=scan.analyze) as analyze:
                result = static_scan(self, files, clock=clock, usable=0.005)
            launch.assert_not_called()
            stats = result.stats
            if fields is None:
                fields = set(stats)
            self.assertEqual(set(stats), fields)
            self.assertEqual(result.status, "partial")
            self.assertFalse(result.structures)
            self.assertEqual((stats["files"], stats["considered"], stats["unprocessed"]), (2, seen, 2-seen))
            self.assertEqual((stats["parsed"], stats["ast_bytes"], stats["ast_ms"],
                              stats["hint_bytes"], stats["dependency_bytes"]), (0, 0, 0, 0, 0))
            self.assertEqual((stats["ast_requested"], stats["ast_unprocessed"], stats["hints_unchecked"]),
                             (int(seen > 0), int(seen > 0), int(seen == 2)))
            states = {path: c.ast_status for path, c in result.candidates.items()}
            self.assertEqual(states, {"check_x.py": "AST_TIMEOUT"} if seen else {})
            if edge < 500:
                hints.assert_not_called()
                analyze.assert_not_called()
                self.assertIsNone(result.plan)
                self.assertEqual(stats["plan_bytes"], 0)
                self.assertEqual(stats["scan_ms"], 6)
                self.assertEqual(result.warnings[-1]["code"], "SCAN_TIMEOUT")
            else:
                self.assertIsNotNone(result.plan)
                self.assertEqual({w["code"] for w in result.warnings}, {"DEPENDENCY_TIMEOUT", "AST_TIMEOUT"})
            note(edge=edge, ticks=ticks, metrics=stats, candidates=states, warnings=result.warnings,
                 plan=bool(result.plan), launches=launch.call_count)

    def test_T1_expiry_after_dependency_keeps_only_completed_bytes(self):
        now = [0.0]

        def finished(script, payload, clock, end, timeout):
            self.assertEqual(timeout, "DEPENDENCY_TIMEOUT")
            now[0] = 1.0
            return {0: (6, ["flask"])}, timeout

        files = {"requirements.txt": "flask\n", "test_ok.py": GOOD, "check_x.py": GOOD}
        with patch.object(scan, "_exchange", finished), patch.object(scan, "analyze") as analysis:
            result = static_scan(self, files, clock=lambda: now[0])
        analysis.assert_not_called()
        self.assertIsNone(result.plan)
        self.assertEqual(result.dependencies, {"flask": "requirements.txt"})
        stats = result.stats
        self.assertEqual((stats["dependency_bytes"], stats["hint_bytes"], stats["hints_unchecked"]), (6, 0, 1))
        self.assertEqual((stats["parsed"], stats["ast_bytes"], stats["ast_unprocessed"]), (0, 0, 1))
        self.assertEqual(result.candidates["test_ok.py"].ast_status, "not_needed")
        self.assertEqual(result.candidates["check_x.py"].ast_status, "AST_TIMEOUT")
        self.assertEqual([w["code"] for w in result.warnings], ["DEPENDENCY_TIMEOUT", "AST_TIMEOUT", "SCAN_TIMEOUT"])
        note(injected="dependency receipt at scan deadline", metrics=stats, warnings=result.warnings)

    def test_T1_late_handoff_cannot_publish_encoded_plan(self):
        now = [0.0]
        encode = scan.encode_plan

        def expire(*args):
            encode(*args)
            self.assertTrue(args[0].plan)
            now[0] = 1.0

        with patch.object(scan, "encode_plan", expire):
            result = static_scan(self, {"other.py": GOOD}, clock=lambda: now[0])
        self.assertIsNone(result.plan)
        self.assertEqual(result.stats["plan_bytes"], 0)
        self.assertEqual(result.stats["ast_requested"], 0)
        self.assertEqual(result.warnings, [{"path": "", "code": "SCAN_TIMEOUT"}])
        note(injected="expiry after encoding", metrics=result.stats, warnings=result.warnings)

    def test_T1_zero_budget_does_not_classify_or_start(self):
        with patch.object(scan, "classify") as classify, patch.object(scan.subprocess, "Popen") as launch:
            result = static_scan(self, {"test_a.py": GOOD, "check_b.py": GOOD}, usable=0, clock=lambda: 1.0)
        classify.assert_not_called()
        launch.assert_not_called()
        self.assertIsNone(result.plan)
        self.assertEqual(result.stats["unprocessed"], 2)
        self.assertEqual(result.stats["ast_unprocessed"], 0)
        self.assertEqual(result.stats["parsed"], 0)
        self.assertEqual(result.status, "partial")
        note(metrics=result.stats, warnings=result.warnings, launches=0)


class ReaderChecks(unittest.TestCase):
    def test_T2_lazy_grammar_and_hash_equivalence(self):
        with patch.object(structure, "_patterns", side_effect=AssertionError):
            for source in (GOOD, "def undecorated(): pass\n"):
                raw = source.encode()
                self.assertEqual(structure.parse(raw)["sha256"], hashlib.sha256(raw).hexdigest())
        for count in (5, 1, 4):
            raw = csv_source(count).encode()
            facts = structure.parse(raw)
            self.assertEqual(facts["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(eligibility({}, facts["functions"][0])[1], list(CASES["csv"][:count]))
            note(sha256=facts["sha256"], selected=count, clues=facts["functions"][0]["clues"])

    def test_T2_fresh_isolated_processes_exit_before_handoff(self):
        original = subprocess.Popen
        children = []

        def launch(args, **kw):
            self.assertEqual(args[1:4], ["-I", "-B", "-S"])
            self.assertNotIn("csv_reader.py", str(args))
            self.assertLessEqual(set(kw["env"]), {"SYSTEMROOT", "WINDIR"})
            child = original(args, **kw)
            children.append(child)
            return child

        with patch.object(scan.subprocess, "Popen", launch):
            for count in (4, 5):
                code = "raise RuntimeError('no target import')\n" + csv_source(count)
                result = static_scan(self, {"csv_reader.py": code})
                self.assertEqual(children[-1].poll(), 0)
                self.assertEqual(result.stats["parsed"], 1)
                self.assertEqual(result.stats["ast_bytes"], len(code.encode()))
                self.assertEqual(result.structures["csv_reader.py"]["sha256"], hashlib.sha256(code.encode()).hexdigest())
                self.assertEqual(eligibility({}, result.adapters[0]["functions"][0])[1], list(CASES["csv"][:count]))
                note(pid=children[-1].pid, exit=children[-1].returncode, selected=count, metrics=result.stats)
        self.assertEqual(len(children), 2)

    def test_T2_partial_bytes_survive_blocked_parse(self):
        # Trusted protocol double. No checkout access, only the first charge frame.
        original = subprocess.Popen
        children = []
        script = ("import sys,time\nsys.stdin.buffer.read()\n"
                  "print('[0,[3,\"AST_TIMEOUT\"]]',flush=True)\ntime.sleep(10)")

        def blocked(args, **kw):
            child = original([sys.executable, "-I", "-B", "-S", "-c", script], **kw)
            children.append(child)
            return child

        with patch.object(scan.subprocess, "Popen", blocked):
            result = static_scan(self, {"check_a.py": "#a\n", "check_b.py": "#b\n"}, clock=time.perf_counter)
        child, = children
        self.assertIsNotNone(child.poll())
        self.assertNotEqual(child.returncode, 0)
        self.assertEqual(result.status, "partial")
        self.assertEqual((result.stats["ast_bytes"], result.stats["parsed"], result.stats["ast_unprocessed"]),
                         (3, 0, 2))
        self.assertLessEqual(result.stats["ast_ms"], 500)
        self.assertTrue(all(c.ast_status == "AST_TIMEOUT" for c in result.candidates.values()))
        note(injected="charge then block", pid=child.pid, exit=child.returncode, metrics=result.stats,
             warnings=result.warnings)
