from unittest.mock import patch

from phase2_benchmark.report import build
from phase2_benchmark.samples import ORDER, PINS, export_sample
from phase2_benchmark.storage import Invalid, digest, load, read

from .__main__ import exercise
from .support import Study


class Export(Study):
    def test_E8_01_only_exact_approved_public_bytes(self):
        for key in ORDER:
            path = self.root / key
            with patch("socket.socket.connect", side_effect=AssertionError("network")), \
                 patch("subprocess.Popen", side_effect=AssertionError("process")):
                export_sample(key, path)
            actual = {p.relative_to(path).as_posix(): digest(read(p))
                      for p in path.rglob("*") if p.is_file()}
            self.assertEqual(actual, PINS[key])
            self.assertTrue((path / "issue.md").is_file())
            with self.assertRaises(Invalid):
                export_sample(key, path)
        self.assertTrue((self.root / "environment/repo/test_exporter.py").is_file())

    def test_E8_09_truth_examples_and_review_example_are_offline(self):
        root = self.root / "examples"
        first, second = exercise(root)
        data = load(root / "examples.json")
        self.assertEqual(first["summary"]["overall"]["pending_review"], 1)
        self.assertEqual(first["summary"]["b_target"], "pending")
        self.assertEqual(second["summary"]["b_target"], "missed")
        self.assertEqual(data["real_calls"], 0)
        self.assertEqual(len(data["truth_checks"]), 8)
        self.assertEqual(len(data["section_7_1"]), 5)
        self.assertEqual(build(root / "control")["summary"], first["summary"])
        self.assertEqual(second["real_performance"], "not_measured")
