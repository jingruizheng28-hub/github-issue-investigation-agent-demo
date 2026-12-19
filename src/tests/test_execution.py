import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from agent import TaskExecutionError, TaskRuntime, TestResultValidationError
from shared import ExecutionStatus as Status
from shared import TaskStatus, TestCatalogEntry, TestResult
from shared import TestOutcome as Outcome
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=0.0)
        self.env = FakeEnvironment([
            TestCatalogEntry("parse", "Parser tests", "repository"),
            TestCatalogEntry("pages", "Pagination", "adapter"),
        ])
        self.runtime = TaskRuntime(
            self.env, FakeIssueClient(), clock=self.clock,
            task_id_factory=Mock(side_effect=["one", "two"]),
        )
        self.new_task()
        self.passed = TestResult(
            "one", "parse", SHA, Status.COMPLETED, Outcome.PASSED,
            0, 42, "3 passed", "OK", "", False, True, 3,
        )
        self.rejected = replace(
            self.passed, execution_status=Status.REJECTED, test_outcome=Outcome.INCONCLUSIVE,
            started=False, tests_run=0, exit_code=None, rejection_reason="Unavailable",
            summary="", stdout="",
        )
        self.env.run_result = self.passed

    def new_task(self):
        self.task = self.runtime.create_task(REPO, ISSUE)
        self.env.calls.clear()

    def execute(self, test_id="parse"):
        return self.runtime.run_registered_test(self.task, test_id)

    def quota(self, consumed, reserved=0):
        b = self.task.budget
        self.assertEqual(b.reserved_test_slots, reserved)
        self.assertEqual(b.consumed_test_runs, consumed)
        self.assertEqual(b.available_test_slots + reserved + consumed, b.config.max_test_runs)

    def assert_rejected(self, result):
        self.assertEqual(result, replace(
            self.rejected, test_id=result.test_id, rejection_reason=result.rejection_reason,
            duration_ms=0,
        ))
        self.assertTrue(result.rejection_reason.strip())
        self.assertIs(self.task.test_results[-1], result)

    def test_unknown(self):
        with patch.object(self.task.budget, "reserve_test_slot") as reserve:
            result = self.execute("../unknown")
            reserve.assert_not_called()
        self.assertEqual(result.test_id, "../unknown")
        self.assert_rejected(result)
        self.assertIs(self.task.status, TaskStatus.READY)
        self.assertEqual(self.env.calls, [])
        self.quota(0)

    def test_duplicate(self):
        self.task.catalog.append(self.task.catalog[1])
        with self.assertRaises(TaskExecutionError):
            self.execute()
        self.assertIs(self.task.status, TaskStatus.FAILED)
        self.assertEqual(self.env.calls, [])
        self.quota(0)

    def test_preconditions(self):
        with self.assertRaises(TaskExecutionError):
            self.runtime.run_registered_test(None, "parse")
        for status in TaskStatus:
            if status is not TaskStatus.READY:
                self.task.status = status
                with self.assertRaises(TaskExecutionError):
                    self.execute()
                self.assertIs(self.task.status, status)
        self.task.status = TaskStatus.READY
        ws = self.task.workspace
        for invalid in (None, replace(ws, task_id="two"), replace(ws, commit_id="bad")):
            self.task.workspace = invalid
            with self.assertRaises(TaskExecutionError):
                self.execute()
        self.assertEqual(self.env.calls, [])
        self.quota(0)

    def test_dispatch(self):
        def adapter(task_id, test_id, timeout):
            self.assertEqual((task_id, test_id, timeout), ("one", "parse", 15))
            self.assertIs(type(timeout), int)
            self.assertIs(self.task.status, TaskStatus.RUNNING_TEST)
            self.quota(0, 1)
            with self.assertRaises(TaskExecutionError):
                self.execute()
            self.clock.return_value = 121
            return self.passed

        self.env.run_tests = adapter
        self.assertIs(self.execute(), self.passed)
        self.assertIs(self.task.status, TaskStatus.TIMED_OUT)
        self.assertEqual(self.task.test_results, [self.passed])
        self.quota(1)

    def test_recheck(self):
        self.clock.side_effect = [0, 0, 0, 90.5, 91]
        self.execute()
        self.assertEqual(self.env.calls, [("run", "one", "parse", 9)])
        self.quota(1)

    def test_lost_time(self):
        self.clock.side_effect = [0, 0, 0, 100, 100]
        self.assert_rejected(self.execute())
        self.assertEqual(self.env.calls, [])
        self.assertIs(self.task.status, TaskStatus.READY)
        self.quota(0)

    def test_deadline(self):
        for now in (99.1, 100, 120):
            self.clock.return_value = now
            self.assert_rejected(self.execute())
            expected = TaskStatus.TIMED_OUT if now == 120 else TaskStatus.READY
            self.assertIs(self.task.status, expected)
            self.quota(0)
        self.assertEqual(self.env.calls, [])

    def test_exhaustion(self):
        first = self.execute()
        self.quota(1)
        self.env.run_result = replace(
            self.passed, test_id="pages", test_outcome=Outcome.FAILED,
            exit_code=1, summary="Assertion failed", stdout="",
        )
        second = self.execute("pages")
        self.assertIs(second.execution_status, Status.COMPLETED)
        self.assertIs(second.test_outcome, Outcome.FAILED)
        self.quota(2)
        third = self.execute()
        self.assert_rejected(third)
        self.assertEqual(self.task.test_results, [first, second, third])
        self.assertEqual(len(self.env.calls), 2)
        self.assertIs(self.task.status, TaskStatus.READY)
        self.quota(2)

    def test_inconclusive(self):
        self.runtime.task_id_factory = lambda: "one"
        for status, started in [(Status.REJECTED, False), (Status.ERROR, False),
                                (Status.ERROR, True), (Status.TIMED_OUT, True),
                                (Status.COMPLETED, True)]:
            with self.subTest(status=status, started=started):
                self.new_task()
                self.env.run_result = replace(
                    self.rejected, execution_status=status, started=started,
                    rejection_reason="Unknown" if status is Status.REJECTED else None,
                    exit_code=0 if status is Status.COMPLETED else None,
                )
                result = self.execute()
                self.assertIs(result, self.env.run_result)
                self.assertEqual(self.task.test_results, [result])
                self.assertIs(self.task.status, TaskStatus.READY)
                self.quota(int(started))

    def test_adapter_exception(self):
        self.env.run_error = RuntimeError("adapter failed")
        with self.assertRaises(TaskExecutionError) as error:
            self.execute()
        self.assertIs(error.exception.__cause__, self.env.run_error)
        self.assertIs(self.task.status, TaskStatus.FAILED)
        self.assertEqual(self.task.test_results, [])
        self.quota(1)

    def test_settlement_order(self):
        for field in ("task_id", "test_id", "commit_id"):
            self.setUp()
            self.env.run_result = replace(self.rejected, **{field:"wrong"})
            with self.assertRaises(TestResultValidationError):
                self.execute()
            self.quota(1)
            self.assertEqual(self.task.test_results, [])

    def test_settle_before_validation(self):
        from agent.runtime import _validate_result
        def verify(*args):
            self.quota(1)
            return _validate_result(*args)
        self.env.run_result=replace(self.rejected,exit_code=1)
        with patch("agent.runtime._validate_result",side_effect=verify), self.assertRaises(TestResultValidationError):
            self.execute()
        self.quota(1)

    def test_unknown_counts(self):
        for started in (None, True):
            self.env.run_result = replace(self.rejected, execution_status=Status.ERROR,
                started=started, tests_run=None, rejection_reason=None)
            self.assertEqual(self.execute(), self.env.run_result)
        self.quota(2)

    def test_trusted_interrupted_failure(self):
        for status in (Status.ERROR, Status.TIMED_OUT):
            self.env.run_result = replace(self.passed, execution_status=status,
                test_outcome=Outcome.FAILED, exit_code=None, tests_run=None, summary="assertion failed")
            self.assertIs(self.execute(), self.env.run_result)
        self.quota(2)

    def test_interrupt_charge(self):
        self.env.run_tests = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.execute()
        self.quota(1)
        self.assertEqual(self.task.status, TaskStatus.FAILED)

    def test_invalid_results(self):
        self.runtime.task_id_factory = lambda: "one"
        failed = replace(self.passed, test_outcome=Outcome.FAILED, exit_code=1)
        missing = replace(self.passed)
        del missing.started
        cases = [
            None, object(), missing,
            replace(failed, tests_run=0), replace(failed, exit_code=0),
            replace(failed, exit_code=None),
            replace(self.rejected, started=True), replace(self.rejected, exit_code=1),
            replace(self.rejected, rejection_reason=None),
            replace(self.rejected, rejection_reason="  "),
            replace(self.rejected, test_outcome=Outcome.FAILED),
            replace(self.rejected, execution_status=Status.TIMED_OUT),
            replace(self.rejected, execution_status=Status.ERROR, tests_run=1),
        ]
        for name, values in {
            "task_id": ["two"], "test_id": ["pages"], "commit_id": [SHA.upper()],
            "execution_status": [None, "completed", Status.ERROR, Status.TIMED_OUT],
            "test_outcome": [None, "passed"], "duration_ms": [-1, True, 1.5],
            "tests_run": [-1, 0, False, 1.5], "exit_code": [True, "0", 1, None],
            "summary": [None], "stdout": [1], "stderr": [b""],
            "started": [False, 0, None], "truncated": [0], "rejection_reason": [7],
        }.items():
            cases.extend(replace(self.passed, **{name: v}) for v in values)
        for i, result in enumerate(cases):
            with self.subTest(case=i):
                self.new_task()
                self.env.run_result = result
                with self.assertRaises(TestResultValidationError):
                    self.execute()
                self.quota(1)
                self.assertIs(self.task.status, TaskStatus.FAILED)
                self.assertEqual(self.task.test_results, [])

    def test_output_limit(self):
        exact = replace(self.passed, summary="a", stdout="x" * 3998, stderr="b", truncated=True)
        self.env.run_result = exact
        self.assertIs(self.execute(), exact)
        self.env.run_result = replace(exact, stderr="bc")
        with self.assertRaises(TestResultValidationError):
            self.execute()
        self.assertEqual(self.task.test_results, [exact])
        self.assertEqual(self.env.run_result.stderr, "bc")
        self.quota(2)

    def test_isolation(self):
        other = self.runtime.create_task(REPO, ISSUE, "b" * 40)
        self.execute()
        self.assertEqual(other.test_results, [])
        self.env.run_result = replace(self.passed, task_id="two", commit_id="b" * 40)
        self.runtime.run_registered_test(other, "parse")
        self.assertEqual(self.task.test_results, [self.passed])
        self.assertEqual(other.test_results, [self.env.run_result])
        self.assertEqual(self.env.calls[-1], ("run", "two", "parse", 15))
        self.quota(1)
