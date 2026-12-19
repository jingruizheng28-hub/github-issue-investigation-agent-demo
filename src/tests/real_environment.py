"""Opt-in Step 4B checks. Run only with an approved isolated adapter and fixture."""

import unittest
from dataclasses import dataclass

from agent import TaskRuntime
from agent.ports import EnvironmentPort, IssueClient
from shared import ExecutionStatus, TaskStatus, TestOutcome


@dataclass(frozen=True)
class RealFixture:
    repo_url: str
    issue_url: str
    commit: str
    other_commit: str
    passing_group: str
    failing_group: str
    timeout_group: str
    error_group: str
    verbose_group: str


def real_environment_suite(
    environment: EnvironmentPort, issues: IssueClient, fixture: RealFixture
) -> unittest.TestSuite:
    """Developer B supplies registered groups and the configured real service."""

    class RealEnvironmentTests(unittest.TestCase):
        def setUp(self):
            self.runtime = TaskRuntime(environment, issues)

        def prepare(self, commit):
            task = self.runtime.create_task(fixture.repo_url, fixture.issue_url, commit)
            self.addCleanup(environment.cleanup_workspace, task.task_id)
            self.assertIs(task.status, TaskStatus.READY)
            self.assertEqual(task.workspace.task_id, task.task_id)
            self.assertEqual(task.workspace.commit_id, commit)
            return task

        def execute(self, task, group, status, outcome):
            self.assertIn(group, [entry.test_id for entry in task.catalog])
            commit = task.workspace.commit_id
            used = task.budget.consumed_test_runs
            result = self.runtime.run_registered_test(task, group)
            self.assertEqual((result.task_id, result.test_id, result.commit_id),
                             (task.task_id, group, commit))
            self.assertEqual(task.workspace.commit_id, commit)
            self.assertIs(result.execution_status, status)
            self.assertIs(result.test_outcome, outcome)
            self.assertIs(task.test_results[-1], result)
            self.assertEqual(task.budget.reserved_test_slots, 0)
            self.assertEqual(task.budget.consumed_test_runs, used + int(result.started is not False))
            return result

        def test_registered_and_unknown(self):
            task = self.prepare(fixture.commit)
            unknown = "unregistered_step4b_probe"
            self.assertNotIn(unknown, [entry.test_id for entry in task.catalog])
            rejected = self.runtime.run_registered_test(task, unknown)
            self.assertIs(rejected.execution_status, ExecutionStatus.REJECTED)
            self.assertIs(rejected.test_outcome, TestOutcome.INCONCLUSIVE)
            self.assertFalse(rejected.started)
            self.assertEqual(task.budget.consumed_test_runs, 0)
            self.execute(task, fixture.passing_group, ExecutionStatus.COMPLETED, TestOutcome.PASSED)
            self.execute(task, fixture.failing_group, ExecutionStatus.COMPLETED, TestOutcome.FAILED)

        def test_timeout(self):
            task = self.prepare(fixture.commit)
            self.execute(task, fixture.timeout_group, ExecutionStatus.TIMED_OUT, TestOutcome.INCONCLUSIVE)

        def test_runner_error(self):
            task = self.prepare(fixture.commit)
            self.execute(task, fixture.error_group, ExecutionStatus.ERROR, TestOutcome.INCONCLUSIVE)

        def test_truncation(self):
            task = self.prepare(fixture.commit)
            result = self.execute(task, fixture.verbose_group, ExecutionStatus.COMPLETED, TestOutcome.PASSED)
            self.assertTrue(result.truncated)
            self.assertLessEqual(sum(map(len, (result.summary, result.stdout, result.stderr))), 4000)

        def test_two_pins_and_cleanup_retry(self):
            first = self.prepare(fixture.commit)
            second = self.prepare(fixture.other_commit)
            self.assertNotEqual(first.task_id, second.task_id)
            self.assertNotEqual(first.workspace.workspace_path, second.workspace.workspace_path)
            self.assertNotEqual(first.workspace.commit_id, second.workspace.commit_id)
            self.execute(first, fixture.passing_group, ExecutionStatus.COMPLETED, TestOutcome.PASSED)
            environment.cleanup_workspace(first.task_id)
            # addCleanup retries first's cleanup after the surviving task runs.
            self.execute(second, fixture.passing_group, ExecutionStatus.COMPLETED, TestOutcome.PASSED)

    return unittest.defaultTestLoader.loadTestsFromTestCase(RealEnvironmentTests)
