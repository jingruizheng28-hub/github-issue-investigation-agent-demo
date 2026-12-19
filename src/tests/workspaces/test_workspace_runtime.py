from subprocess import CompletedProcess
from unittest.mock import patch

from agent import TaskInitializationError, TaskRuntime
from agent.ports import EnvironmentOperationError
from shared.contracts import TaskStatus, WorkspaceResult
from tests.fakes import ISSUE, REPO, FakeIssueClient

from .support import Clock, WorkspaceCase, note


class CatalogAdapter:
    """Only catalog discovery is simulated. B owns all preparation and cleanup."""

    def __init__(self, manager, *, fail=False):
        self.prepare_workspace = manager.prepare_workspace
        self.fail = fail
        self.calls = []

    def build_test_catalog(self, task_id, issue):
        self.calls.append((task_id, issue))
        if self.fail:
            raise EnvironmentOperationError("catalog unavailable")
        return []


class RuntimeIntegration(WorkspaceCase):
    def assert_no_quota(self, session):
        self.assertEqual(session.budget.consumed_test_runs, 0)
        self.assertEqual(session.budget.reserved_test_slots, 0)
        self.assertEqual(session.test_results, [])
        note(status=session.status.value, consumed=session.budget.consumed_test_runs,
             reserved=session.budget.reserved_test_slots, results=len(session.test_results))

    def test_A01_real_shared_result_in_session(self):
        first, _ = self.versions()
        adapter = CatalogAdapter(self.manager)
        client = FakeIssueClient()
        runtime = TaskRuntime(adapter, client, task_id_factory=lambda: "task")
        session = runtime.create_task(REPO, ISSUE, first.upper())
        self.assertIs(session.status, TaskStatus.READY)
        self.assertIs(type(session.workspace), WorkspaceResult)
        self.assertEqual(session.catalog, [])
        self.assertEqual(adapter.calls, [("task", session.issue)])
        self.assertEqual(client.calls, [(ISSUE, 10)])
        self.assert_no_quota(session)
        path = self.verified(session.workspace, first, "V1")
        with self.manager.use_workspace("task") as ready:
            self.assertEqual(path, ready)
        self.manager.cleanup_workspace(session.task_id)

    def test_A02_preparation_error_chain(self):
        self.versions()
        adapter = CatalogAdapter(self.manager)
        runtime = TaskRuntime(adapter, FakeIssueClient(), task_id_factory=lambda: "task")
        with self.assertRaises(TaskInitializationError) as caught:
            runtime.create_task(REPO, ISSUE, "e" * 40)
        error = caught.exception
        self.assertEqual(error.stage, "prepare_workspace")
        self.assertIsInstance(error.__cause__, EnvironmentOperationError)
        self.assertIn("VERSION_ERROR", str(error.__cause__))
        self.assertIsNone(error.session.workspace)
        self.assert_no_quota(error.session)
        self.assertEqual(adapter.calls, [])
        self.archived(status="failed")

    def test_A03_task_deadline_and_no_quota(self):
        for elapsed, status in [(20, TaskStatus.FAILED), (121, TaskStatus.TIMED_OUT)]:
            with self.subTest(elapsed=elapsed):
                clock = Clock()
                manager = self.new_manager(clock=clock)
                runtime = TaskRuntime(CatalogAdapter(manager), FakeIssueClient(), clock=clock,
                                      task_id_factory=lambda: status.value)

                def delayed(*args):
                    clock.seconds += elapsed
                    return CompletedProcess([], 0, b"", b"")

                with patch("environment.checkout.run_process", delayed), self.assertRaises(
                        TaskInitializationError) as caught:
                    runtime.create_task(REPO, ISSUE)
                error = caught.exception
                self.assertEqual(error.stage, "prepare_workspace")
                self.assertIn("WORKSPACE_TIMEOUT", str(error.__cause__))
                self.assertIs(error.status, status)
                self.assertIs(error.session.status, status)
                self.assert_no_quota(error.session)
                self.assertEqual(error.session.budget.remaining_seconds(), max(0, 120 - elapsed))
                self.archived(status.value, "failed")

    def test_A04_caller_cleanup_on_catalog_failure(self):
        _, second = self.versions()
        runtime = TaskRuntime(CatalogAdapter(self.manager, fail=True), FakeIssueClient(),
                              task_id_factory=lambda: "task")
        try:
            with self.assertRaises(TaskInitializationError) as caught:
                runtime.create_task(REPO, ISSUE)
            error = caught.exception
            self.assertEqual(error.stage, "build_test_catalog")
            self.assertIsInstance(error.__cause__, EnvironmentOperationError)
            self.assertIs(error.status, TaskStatus.FAILED)
            self.assert_no_quota(error.session)
            path = self.verified(error.session.workspace, second, "V2")
            self.assertIsNone(error.session.workspace.requested_version)
        finally:
            # PR3 has no close hook yet. Runtime's caller owns this explicit step.
            self.manager.cleanup_workspace("task")
        self.assertFalse(path.parent.exists())
        self.archived()
