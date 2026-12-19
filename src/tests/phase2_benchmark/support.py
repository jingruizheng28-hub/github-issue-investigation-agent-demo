from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from phase2_benchmark.engine import evaluate
from phase2_benchmark.report import build
from .fixtures import batch_at, insert, position


class Study(unittest.TestCase):
    """Only the test's own fresh directory is used. No global TEMP override."""

    def setUp(self):
        self.temporary = TemporaryDirectory(dir=Path(__file__).absolute().parent)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.batch = self.root / "control"
        self.plan = batch_at(self.batch)

    def add(self, case, n=1, **kwargs):
        return insert(self.batch, self.plan, position(self.plan, case, n), **kwargs)

    def rows(self, **kwargs):
        return evaluate(self.batch, **kwargs)[1]

    def task(self, case, n=1, **kwargs):
        return next(r for r in self.rows(**kwargs)
                    if r["case"] == case and r["occurrence"] == n)

    def score(self, case, n=1, **kwargs):
        self.add(case, n, **kwargs)
        return self.task(case, n)

    def data(self):
        return build(self.batch)

    def assertState(self, row, expected):
        self.assertEqual(row["state"], expected, (row["reasons"], row.get("pending")))
