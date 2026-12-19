"""Exercise the production Runtime with deterministic, in-memory adapters."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime
from inspect import signature
from unittest.mock import patch

from agent import (
    BudgetState, EnvironmentOperationError, TaskInitializationError,
    TaskRuntime, TaskSession, TestResultValidationError,
)
from agent.ports import EnvironmentPort
from shared import (
    ExecutionStatus, IssueInfo, TaskRequest, TaskStatus, TestCatalogEntry,
    TestOutcome, TestResult, WorkspaceResult,
)
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient


class FakeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.accepted = datetime(2026, 12, 16, tzinfo=UTC)
        self.client = FakeIssueClient()
        self.env = FakeEnvironment([
            TestCatalogEntry("parse", "Parser tests", "repository"),
            TestCatalogEntry("format", "Formatting tests", "repository"),
        ])
        self.runtime = TaskRuntime(
            self.env, self.client, clock=lambda: self.now,
            task_id_factory=iter(("one", "two")).__next__,
            utc_now=lambda: self.accepted,
        )
        self.passed = TestResult(
            "one", "parse", SHA, ExecutionStatus.COMPLETED, TestOutcome.PASSED,
            exit_code=0, duration_ms=42, summary="3 passed", stdout="OK", stderr="",
            truncated=False, started=True, tests_run=3,
        )

    def assert_quota(self, task, consumed, reserved=0):
        budget = task.budget
        self.assertEqual(budget.consumed_test_runs, consumed)
        self.assertEqual(budget.reserved_test_slots, reserved)
        self.assertEqual(
            budget.available_test_slots + budget.reserved_test_slots + budget.consumed_test_runs,
            budget.config.max_test_runs,
        )

    def assert_local_rejection(self, task, test_id, consumed):
        before = self.env.calls.copy()
        result = self.runtime.run_registered_test(task, test_id)
        self.assertEqual(self.env.calls, before)
        self.assertEqual(result.task_id, task.task_id)
        self.assertEqual(result.commit_id, task.workspace.commit_id)
        self.assertEqual(result.test_id, test_id)
        self.assertIs(result.execution_status, ExecutionStatus.REJECTED)
        self.assertIs(result.test_outcome, TestOutcome.INCONCLUSIVE)
        self.assertIs(result.started, False)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.tests_run, 0)
        self.assertTrue(result.rejection_reason.strip())
        self.assertIs(task.test_results[-1], result)
        self.assertIs(task.status, TaskStatus.READY)
        self.assert_quota(task, consumed)

    def test_environment_port(self):
        for name in ("prepare_workspace", "build_test_catalog", "run_tests", "cleanup_workspace"):
            with self.subTest(operation=name):
                self.assertEqual(
                    signature(getattr(FakeEnvironment, name)),
                    signature(getattr(EnvironmentPort, name)),
                )

    def test_complete_workflow(self):
        fetch = self.client.fetch_issue

        def delayed_fetch(url, *, timeout):
            self.now += 4
            return fetch(url, timeout=timeout)

        with patch.object(self.client, "fetch_issue", delayed_fetch):
            task = self.runtime.create_task(REPO, ISSUE, SHA)
        self.assertIsInstance(task, TaskSession)
        self.assertEqual(task.request, TaskRequest("one", REPO, ISSUE, SHA))
        self.assertEqual(self.client.calls, [(ISSUE, 10)])
        issue = IssueInfo("example/parser", 7, "Empty input", "Parser fails", ISSUE)
        self.assertEqual(task.issue, issue)
        self.assertEqual(task.workspace, WorkspaceResult("one", "/tasks/one", SHA, "main", SHA))
        self.assertRegex(task.workspace.commit_id, r"^[0-9a-f]{40}$")
        self.assertEqual(task.catalog, self.env.catalog)
        self.assertEqual(task.test_results, [])
        self.assertIs(task.status, TaskStatus.READY)
        self.assertEqual(task.created_at, self.accepted)
        budget = task.budget
        self.assertIsInstance(budget, BudgetState)
        self.assertEqual(budget.started_monotonic, 10)
        self.assertEqual(task.deadline_monotonic, 130)
        self.assertEqual(budget.remaining_seconds(), 116)

        self.now = 100.5
        self.env.run_result = replace(self.passed)
        run = self.env.run_tests

        def observe_dispatch(task_id, test_id, timeout_seconds):
            self.assertIs(task.status, TaskStatus.RUNNING_TEST)
            self.assert_quota(task, 0, 1)
            self.assertIs(type(timeout_seconds), int)
            self.assertEqual(timeout_seconds, 9)
            return run(task_id, test_id, timeout_seconds)

        with patch.object(self.env, "run_tests", observe_dispatch):
            result = self.runtime.run_registered_test(task, "parse")
        self.assertEqual(self.env.calls, [
            ("prepare", "one", REPO, SHA), ("catalog", "one", issue),
            ("run", "one", "parse", 9),
        ])
        self.assertEqual(result, self.passed)
        self.assertEqual(task.test_results, [self.passed])
        self.assertIs(task.budget, budget)
        self.assertEqual(budget.deadline_monotonic, 130)
        self.assertIs(task.status, TaskStatus.READY)
        self.assert_quota(task, 1)
        self.assertEqual(self.env.cleanup_calls, [])

    def test_empty_catalog(self):
        self.env.catalog = []
        task = self.runtime.create_task(REPO, ISSUE)
        self.assertIs(task.status, TaskStatus.READY)
        self.assertEqual(task.catalog, [])
        self.assertEqual(task.test_results, [])
        self.assertEqual(task.workspace.commit_id, SHA)
        self.assertEqual(self.env.cleanup_calls, [])
        self.assert_quota(task, 0)

    def test_unknown_id(self):
        task = self.runtime.create_task(REPO, ISSUE)
        self.assert_local_rejection(task, "unknown", 0)

    def test_two_groups_exhaust_quota(self):
        task = self.runtime.create_task(REPO, ISSUE)
        expected = [self.passed, replace(self.passed, test_id="format")]
        for count, group in enumerate(expected, 1):
            self.env.run_result = replace(group)
            self.assertEqual(self.runtime.run_registered_test(task, group.test_id), group)
            self.assert_quota(task, count)
        self.assertEqual(self.env.calls[-2:], [
            ("run", "one", "parse", 15), ("run", "one", "format", 15),
        ])
        self.assertEqual(task.test_results, expected)
        self.assertEqual(task.budget.available_test_slots, 0)
        self.assert_local_rejection(task, "parse", 2)
        self.assertEqual(len(task.test_results), 3)

    def test_pre_start_rejection_then_success(self):
        task = self.runtime.create_task(REPO, ISSUE)
        rejected = TestResult(
            "one", "parse", SHA, ExecutionStatus.REJECTED, TestOutcome.INCONCLUSIVE,
            None, 0, "Unavailable", "", "", False, False, 0, "Group unavailable",
        )
        self.env.run_result = replace(rejected)
        self.assertEqual(self.runtime.run_registered_test(task, "parse"), rejected)
        self.assertEqual(self.env.calls[-1], ("run", "one", "parse", 15))
        self.assertIs(task.status, TaskStatus.READY)
        self.assert_quota(task, 0)
        self.assertEqual(task.budget.available_test_slots, 2)
        self.env.run_result = replace(self.passed)
        self.assertEqual(self.runtime.run_registered_test(task, "parse"), self.passed)
        self.assertEqual(task.test_results, [rejected, self.passed])
        self.assert_quota(task, 1)

    def test_group_timeout(self):
        task = self.runtime.create_task(REPO, ISSUE)
        timeout = TestResult(
            "one", "parse", SHA, ExecutionStatus.TIMED_OUT, TestOutcome.INCONCLUSIVE,
            None, 15000, "Time limit reached", "", "", False, True, 0,
        )
        self.env.run_result = replace(timeout)
        self.assertEqual(self.runtime.run_registered_test(task, "parse"), timeout)
        self.assertEqual(task.test_results, [timeout])
        self.assertIs(task.status, TaskStatus.READY)
        self.assert_quota(task, 1)

    def test_two_tasks_same_group(self):
        other_sha = "b" * 40
        first = self.runtime.create_task(REPO, ISSUE, SHA)
        second = self.runtime.create_task(REPO, ISSUE, other_sha)
        self.assertEqual((first.task_id, second.task_id), ("one", "two"))
        self.assertEqual(first.workspace, WorkspaceResult("one", "/tasks/one", SHA, "main", SHA))
        self.assertEqual(second.workspace, WorkspaceResult(
            "two", "/tasks/two", other_sha, "main", other_sha,
        ))
        self.assertIsNot(first.budget, second.budget)
        self.assertIsNot(first.catalog, second.catalog)
        self.assertIsNot(first.test_results, second.test_results)
        first.catalog[0].description = "Changed"
        first.catalog.pop()
        self.assertEqual(second.catalog, self.env.catalog)
        self.assertEqual(second.catalog[0].description, "Parser tests")
        self.env.run_result = replace(self.passed)
        self.runtime.run_registered_test(first, "parse")
        self.assertEqual(second.test_results, [])
        self.assert_quota(second, 0)
        other = replace(self.passed, task_id="two", commit_id=other_sha)
        self.env.run_result = replace(other)
        self.runtime.run_registered_test(second, "parse")
        self.assertEqual(first.test_results, [self.passed])
        self.assertEqual(second.test_results, [other])
        self.assert_quota(first, 1)
        self.assert_quota(second, 1)
        self.assertEqual(self.env.calls, [
            ("prepare", "one", REPO, SHA), ("catalog", "one", first.issue),
            ("prepare", "two", REPO, other_sha), ("catalog", "two", second.issue),
            ("run", "one", "parse", 15), ("run", "two", "parse", 15),
        ])
        self.assertEqual(self.env.cleanup_calls, [])

    def test_cleanup_only_failed_task(self):
        survivor = self.runtime.create_task(REPO, ISSUE, SHA)
        self.env.catalog_error = EnvironmentOperationError("Catalog failed")
        with self.assertRaises(TaskInitializationError) as caught:
            self.runtime.create_task(REPO, ISSUE, "b" * 40)
        error = caught.exception
        self.assertIs(error.__cause__, self.env.catalog_error)
        self.assertEqual(error.stage, "build_test_catalog")
        self.assertIs(error.session.status, TaskStatus.FAILED)
        self.assertEqual(error.session.workspace.task_id, "two")
        self.assertEqual(self.env.cleanup_calls, ["two"])
        self.assertIs(survivor.status, TaskStatus.READY)
        self.assertEqual(survivor.workspace.task_id, "one")
        self.env.run_result = replace(self.passed)
        self.assertEqual(self.runtime.run_registered_test(survivor, "parse"), self.passed)
        self.assertEqual(self.env.calls[-1], ("run", "one", "parse", 15))
        self.assertEqual(self.env.cleanup_calls, ["two"])

    def test_wrong_commit_after_valid_result(self):
        task = self.runtime.create_task(REPO, ISSUE, SHA)
        self.env.run_result = replace(self.passed)
        self.runtime.run_registered_test(task, "parse")
        self.env.run_result = replace(self.passed, commit_id="b" * 40)
        with self.assertRaises(TestResultValidationError):
            self.runtime.run_registered_test(task, "parse")
        self.assertEqual(task.test_results, [self.passed])
        self.assertIs(task.status, TaskStatus.FAILED)
        self.assert_quota(task, 2)

    def test_finalization_reserve(self):
        task = self.runtime.create_task(REPO, ISSUE)
        for remaining in (20, 1):
            with self.subTest(remaining=remaining):
                self.now = task.deadline_monotonic - remaining
                self.assertFalse(task.budget.is_expired())
                self.assert_local_rejection(task, "parse", 0)
        self.assertEqual(self.env.cleanup_calls, [])
