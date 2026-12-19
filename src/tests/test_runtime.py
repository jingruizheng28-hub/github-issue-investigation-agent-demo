import unittest
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

from agent import BudgetConfig, EnvironmentOperationError, TaskInitializationError, TaskRuntime
from shared import IssueInfo, TaskRequest, TaskStatus, TestCatalogEntry, WorkspaceResult
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=5.0)
        self.now = datetime(2026, 12, 15, tzinfo=UTC)
        self.ids = Mock(side_effect=["one", "two"])
        self.env = FakeEnvironment([TestCatalogEntry("parse", "Parser tests", "repository")])
        self.client = FakeIssueClient()
        self.runtime = TaskRuntime(
            self.env, self.client, clock=self.clock, task_id_factory=self.ids,
            utc_now=lambda: self.now,
        )

    def failure(self, stage, status=TaskStatus.FAILED, version=None):
        with self.assertRaises(TaskInitializationError) as caught:
            self.runtime.create_task(REPO, ISSUE, version)
        error = caught.exception
        self.assertEqual(error.task_id, "one")
        self.assertEqual(error.stage, stage)
        self.assertIs(error.status, status)
        self.assertIsNotNone(error.__cause__)
        if error.session is not None:
            self.assertIs(error.session.status, status)
            self.assertEqual(error.session.test_results, [])
            self.assertEqual(error.session.catalog, [])
            self.assertEqual(error.session.budget.consumed_test_runs, 0)
            self.assertEqual(error.session.budget.reserved_test_slots, 0)
        return error

    def test_ready(self):
        fetch = self.client.fetch_issue

        def delayed(url, *, timeout):
            self.clock.return_value = 30
            return fetch(url, timeout=timeout)

        self.client.fetch_issue = delayed
        task = self.runtime.create_task(REPO, ISSUE, SHA)
        self.assertEqual(task.task_id, "one")
        self.assertEqual(task.request, TaskRequest("one", REPO, ISSUE, SHA))
        self.assertEqual(task.created_at, self.now)
        self.assertEqual(task.budget.started_monotonic, 5)
        self.assertEqual(task.deadline_monotonic, 125)
        self.assertEqual(task.budget.remaining_seconds(), 95)
        self.assertEqual(self.client.calls, [(ISSUE, 10)])
        self.assertEqual(task.issue, IssueInfo("example/parser", 7, "Empty input", "Parser fails", ISSUE))
        self.assertEqual(task.workspace, WorkspaceResult("one", "/tasks/one", SHA, "main", SHA))
        self.assertEqual(self.env.calls, [("prepare", "one", REPO, SHA), ("catalog", "one", task.issue)])
        self.assertEqual(task.catalog, self.env.catalog)
        self.assertEqual(task.test_results, [])
        self.assertIs(task.status, TaskStatus.READY)
        self.assertEqual(self.env.cleanup_calls, [])

    def test_empty_catalog_and_timeout_cap(self):
        self.env.catalog = []
        self.runtime.config = BudgetConfig(task_timeout_seconds=23)
        task = self.runtime.create_task(REPO, ISSUE)
        self.assertEqual(self.client.calls, [(ISSUE, 3)])
        self.assertIs(task.status, TaskStatus.READY)
        self.assertEqual(task.catalog, [])
        self.assertEqual(task.test_results, [])
        self.assertEqual(task.workspace.commit_id, SHA)
        self.assertEqual(task.issue.html_url, ISSUE)
        self.assertEqual(self.env.cleanup_calls, [])

    def test_invalid_before_acceptance(self):
        for args in [("bad", ISSUE), (REPO, ISSUE + "?x"), (REPO, ISSUE, "main")]:
            with self.assertRaises(ValueError):
                self.runtime.create_task(*args)
        self.ids.assert_not_called()
        self.clock.assert_not_called()
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.env.calls, [])

    def test_issue_failure(self):
        self.client.error = OSError("sensitive detail")
        error = self.failure("fetch_issue")
        self.assertIs(error.__cause__, self.client.error)
        self.assertNotIn("sensitive detail", str(error))
        self.assertIsNone(error.session)
        self.assertEqual(self.env.calls, [])
        self.assertEqual(self.env.cleanup_calls, [])

    def test_workspace_failure(self):
        self.env.prepare_error = EnvironmentOperationError("prepare failed")
        error = self.failure("prepare_workspace")
        self.assertIs(error.__cause__, self.env.prepare_error)
        self.assertIsNone(error.session.workspace)
        self.assertEqual(len(self.env.calls), 1)
        self.assertEqual(self.env.cleanup_calls, [])

    def test_catalog_failure(self):
        self.env.catalog_error = EnvironmentOperationError("catalog failed")
        error = self.failure("build_test_catalog")
        self.assertIs(error.__cause__, self.env.catalog_error)
        self.assertEqual(error.session.workspace.commit_id, SHA)
        self.assertEqual(error.session.catalog, [])
        self.assertEqual(self.env.cleanup_calls, ["one"])

    def test_cleanup_failure_preserves_catalog_error(self):
        self.env.catalog_error = EnvironmentOperationError("original error")
        self.env.cleanup_error = OSError("/private/path token=secret")
        cleanup = self.env.cleanup_workspace

        def delayed_cleanup(task_id):
            self.clock.return_value = 130
            cleanup(task_id)

        self.env.cleanup_workspace = delayed_cleanup
        with self.assertLogs("agent.runtime", level="WARNING") as logs:
            error = self.failure("build_test_catalog")
        self.assertIs(error.__cause__, self.env.catalog_error)
        self.assertEqual(self.env.cleanup_calls, ["one"])
        self.assertEqual(logs.output, [
            "WARNING:agent.runtime:Workspace cleanup failed after build_test_catalog"
        ])

    def test_invalid_workspaces(self):
        workspace = WorkspaceResult("one", "/tmp/task", SHA, "main")
        for value, expected in [
            (object(), []),
            (replace(workspace, task_id="other"), []),
            (replace(workspace, commit_id="bad"), ["one"]),
            (replace(workspace, commit_id="b" * 40), ["one"]),
        ]:
            with self.subTest(workspace=value):
                self.ids.side_effect = ["one"]
                self.env.cleanup_calls.clear()
                self.env.workspace = value
                error = self.failure("prepare_workspace", version=SHA)
                self.assertIsNone(error.session.workspace)
                self.assertEqual(self.env.cleanup_calls, expected)
        self.assertEqual([call[0] for call in self.env.calls], ["prepare"] * 4)

    def test_workspace_metadata(self):
        workspace = WorkspaceResult("one", "/tmp/task", SHA, "main")
        for field in ("workspace_path", "resolved_default_branch"):
            for value in ("", "  ", None, 1):
                with self.subTest(field=field, value=value):
                    self.ids.side_effect = ["one"]
                    self.env.cleanup_calls.clear()
                    self.env.workspace = replace(workspace, **{field: value})
                    self.assertIsNone(self.failure("prepare_workspace").session.workspace)
                    self.assertEqual(self.env.cleanup_calls, ["one"])

    def test_invalid_catalog_is_atomic(self):
        valid = self.env.catalog[0]
        other = TestCatalogEntry("pages", "Pagination", "adapter")
        for invalid in (
            replace(other, test_id=""), replace(other, test_id="  "),
            replace(other, test_id=7), replace(other, test_id=valid.test_id),
            replace(other, source="custom"), replace(other, source=None),
            replace(other, description=None), object(),
        ):
            with self.subTest(entry=invalid):
                self.ids.side_effect = ["one"]
                self.env.cleanup_calls.clear()
                self.env.catalog = [valid, invalid]
                error = self.failure("build_test_catalog")
                self.assertIsInstance(error.__cause__, ValueError)
                self.assertEqual(self.env.cleanup_calls, ["one"])

    def test_non_list_catalog(self):
        self.env.catalog = tuple(self.env.catalog)
        self.failure("build_test_catalog")
        self.assertEqual(self.env.cleanup_calls, ["one"])

    def test_no_time_for_issue(self):
        self.runtime.config = BudgetConfig(task_timeout_seconds=20)
        self.assertIsNone(self.failure("fetch_issue").session)
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.env.cleanup_calls, [])

    def test_reserve_before_workspace(self):
        self.clock.side_effect = [5, 5, 105, 105]
        self.assertIsNone(self.failure("prepare_workspace").session.workspace)
        self.assertEqual(self.env.calls, [])
        self.assertEqual(self.env.cleanup_calls, [])

    def test_reserve_before_catalog(self):
        self.clock.side_effect = [5, 5, 5, 105, 105]
        error = self.failure("build_test_catalog")
        self.assertEqual(error.session.workspace.commit_id, SHA)
        self.assertEqual(len(self.env.calls), 1)
        self.assertEqual(self.env.cleanup_calls, ["one"])

    def test_expired_during_catalog(self):
        self.clock.side_effect = [5, 5, 5, 5, 125, 125]
        error = self.failure("build_test_catalog", TaskStatus.TIMED_OUT)
        self.assertTrue(error.session.workspace)
        self.assertEqual(len(self.env.calls), 2)
        self.assertEqual(self.env.cleanup_calls, ["one"])

    def test_isolation(self):
        one = self.runtime.create_task(REPO, ISSUE)
        self.clock.return_value = 9
        two = self.runtime.create_task(REPO, ISSUE)
        self.assertNotEqual(one.task_id, two.task_id)
        self.assertIsNot(one.request, two.request)
        self.assertIsNot(one.budget, two.budget)
        self.assertNotEqual(one.deadline_monotonic, two.deadline_monotonic)
        self.assertIsNot(one.test_results, two.test_results)
        self.assertIsNot(one.catalog, two.catalog)
        self.assertIsNot(one.catalog[0], two.catalog[0])
        self.assertIsNot(one.catalog[0], self.env.catalog[0])
        self.assertIsNot(two.catalog[0], self.env.catalog[0])
        one.catalog[0].test_id = "changed"
        one.catalog[0].description = "Changed description"
        original = TestCatalogEntry("parse", "Parser tests", "repository")
        self.assertEqual(two.catalog, [original])
        self.assertEqual(self.env.catalog, [original])
        one.catalog.clear()
        self.assertEqual(len(two.catalog), 1)
        self.assertEqual(self.env.cleanup_calls, [])
