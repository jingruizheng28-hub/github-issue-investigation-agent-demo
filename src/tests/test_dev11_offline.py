import unittest
from phase2_runtime import verification as v
from tests import test_dev8_offline as fixtures


class CatalogRefusal(unittest.TestCase):
    def setUp(self):
        base = fixtures.Offline("test_pr7")
        base.setUp()
        self.run, self.t, self.receipt = base.run, base.t, base.r
        self.t.update(execution_id=None, exploration_released=True)
        for result in (self.t["saved"], self.t["b_result"]):
            result.update(execution_status="rejected", rejected_because=True, reason_supplied=True)
        self.audit = dict(tests=[self.t], sandbox=[], saved_count=1, cleanup=dict(executions=[]))

    def check(self):
        return v._check(v._settlement, self.run, self.audit)

    def test_catalog_only(self):
        self.assertIs(self.check(), True)
        for field, value in dict(execution_id=self.receipt["execution_id"], release_confirmed=False,
                                 exploration_released=None, charge=1, saved=None, b_result=None,
                                 runtime_outcome="error", test_result_index=1).items():
            with self.subTest(field=field):
                original = self.t[field]
                self.t[field] = value
                self.assertIsNot(self.check(), True)
                self.t[field] = original

    def test_invalid_observation(self):
        for change in (dict(execution_status="error", rejected_because=False, reason_supplied=False),
                       dict(started=None), dict(started=True), dict(tests_run=1), dict(exit_code=0),
                       dict(task_id="other"), dict(reason_supplied=False), dict(identity_ok=False)):
            with self.subTest(fields=tuple(change)):
                result = self.t["saved"] | change
                self.audit["tests"] = [dict(self.t, saved=result, b_result=result.copy())]
                self.assertIsNot(self.check(), True)

    def test_execution_evidence(self):
        r = dict(self.receipt, status="rejected")
        self.audit["cleanup"]["executions"] = [dict(operation="RUN_TESTS", execution_id=r["execution_id"])]
        self.assertIsNot(self.check(), True)
        self.audit["cleanup"]["executions"] = []
        for index in (1, 2, None):
            self.audit["sandbox"] = [dict(r, request_index=index)]
            self.assertIsNot(self.check(), True)
        self.audit["sandbox"] = [r]
        self.t["execution_id"] = r["execution_id"]
        self.assertIs(self.check(), True)
        r["supervisor_start"] = True
        self.assertIsNot(self.check(), True)
