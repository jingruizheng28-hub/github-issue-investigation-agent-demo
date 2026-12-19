import unittest
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from unittest.mock import Mock

import agent
from agent import BudgetConfig, BudgetState, TaskSession
from shared import (
    ExecutionStatus, IssueInfo, TaskRequest, TaskStatus, TestCatalogEntry,
    TestOutcome, TestResult, WorkspaceResult,
)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=10.0)
        self.budget = BudgetState(clock=self.clock)
        repo = "https://github.com/example/parser"
        self.request = TaskRequest("a", repo, f"{repo}/issues/7")
        self.issue = IssueInfo("example/parser", 7, "Empty input", "", self.request.issue_url)
        self.workspace = WorkspaceResult("a", "/tmp/a", "a" * 40, "main")

    def test_fields(self):
        self.assertTrue(is_dataclass(TaskSession))
        self.assertEqual([(f.name, f.type) for f in fields(TaskSession)], [
            ("task_id", str),
            ("request", TaskRequest),
            ("issue", IssueInfo),
            ("budget", BudgetState),
            ("workspace", WorkspaceResult | None),
            ("catalog", list[TestCatalogEntry]),
            ("test_results", list[TestResult]),
            ("status", TaskStatus),
            ("created_at", datetime),
            ("deadline_monotonic", float),
        ])

    def test_defaults_and_original_deadline(self):
        self.clock.return_value = 35
        session = TaskSession("a", self.request, self.issue, self.budget)
        self.assertEqual(session.task_id, "a")
        self.assertIs(session.request, self.request)
        self.assertIs(session.issue, self.issue)
        self.assertIs(session.budget, self.budget)
        self.assertIsNone(session.workspace)
        self.assertEqual(session.catalog, [])
        self.assertEqual(session.test_results, [])
        self.assertIs(session.status, TaskStatus.CREATED)
        self.assertIs(session.created_at.tzinfo, UTC)
        self.assertEqual(session.deadline_monotonic, self.budget.deadline_monotonic)
        self.assertEqual(session.deadline_monotonic, 130)
        self.assertEqual(self.budget.remaining_seconds(), 95)

    def test_mismatched_ids(self):
        with self.assertRaisesRegex(ValueError, "Request"):
            TaskSession("b", self.request, self.issue, self.budget)
        wrong = WorkspaceResult("b", "/tmp/b", "b" * 40, "main")
        with self.assertRaisesRegex(ValueError, "Workspace"):
            TaskSession("a", self.request, self.issue, self.budget, wrong)

    def test_isolation(self):
        first = TaskSession("a", self.request, self.issue, self.budget, self.workspace)
        repo = self.request.repo_url
        request = TaskRequest("b", repo, f"{repo}/issues/8")
        issue = IssueInfo("example/parser", 8, "Unicode input", "", request.issue_url)
        second = TaskSession("b", request, issue, BudgetState(clock=self.clock))
        self.assertIs(first.workspace, self.workspace)
        first.catalog.append(TestCatalogEntry("parser", "Parser tests", "repository"))
        first.status = TaskStatus.READY
        self.assertTrue(first.budget.reserve_test_slot())
        first.budget.settle_test_slot(started=True)
        first.test_results.append(TestResult(
            "a", "parser", self.workspace.commit_id, ExecutionStatus.COMPLETED,
            TestOutcome.PASSED, 0, 42, "3 passed", "OK", "", False, True, 3,
        ))
        self.assertEqual(first.budget.consumed_test_runs, 1)
        self.assertEqual(second.budget.available_test_slots, 2)
        self.assertIsNone(second.workspace)
        self.assertEqual(second.catalog, [])
        self.assertEqual(second.test_results, [])
        self.assertIs(second.status, TaskStatus.CREATED)

    def test_exports(self):
        self.assertCountEqual(agent.__all__, ["BudgetConfig", "BudgetState", "TaskSession"])
        self.assertIs(agent.budget.BudgetConfig, BudgetConfig)
        self.assertIs(agent.budget.BudgetState, BudgetState)
        self.assertIs(agent.session.TaskSession, TaskSession)
