import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from threading import Lock

from shared import (
    ExecutionStatus, IssueInfo, TaskRequest, TaskStatus, TestCatalogEntry,
    TestOutcome, TestResult, WorkspaceResult,
)

from .budget import BudgetConfig, BudgetState
from .github import validate_inputs, validate_version
from .ports import EnvironmentPort, IssueClient
from .session import TaskSession


class TaskExecutionError(Exception):
    """The task cannot execute a test or the adapter failed to return a result."""


class TestResultValidationError(TaskExecutionError):
    """The adapter returned a result outside the shared contract."""


def _validate_result(task: TaskSession, test_id: str, result: TestResult) -> None:
    if not isinstance(result, TestResult):
        raise TestResultValidationError("Expected TestResult")
    for name, expected in (
        ("task_id", task.task_id), ("test_id", test_id), ("commit_id", task.workspace.commit_id)
    ):
        value = getattr(result, name)
        if type(value) is not str or value != expected:
            raise TestResultValidationError(f"Mismatched {name}")

    status, outcome, code = result.execution_status, result.test_outcome, result.exit_code
    if not isinstance(status, ExecutionStatus) or not isinstance(outcome, TestOutcome):
        raise TestResultValidationError("Invalid execution_status or test_outcome")
    if code is not None and type(code) is not int:
        raise TestResultValidationError("Invalid exit_code")
    for name in ("duration_ms", "tests_run"):
        value = getattr(result, name)
        if name == "tests_run" and value is None:
            continue
        if type(value) is not int or value < 0:
            raise TestResultValidationError(f"Invalid {name}")
    if (result.started is not None and type(result.started) is not bool) or type(result.truncated) is not bool:
        raise TestResultValidationError("Invalid started or truncated flag")
    reason = result.rejection_reason
    if reason is not None and type(reason) is not str:
        raise TestResultValidationError("Invalid rejection_reason")
    output = (result.summary, result.stdout, result.stderr)
    if not all(type(text) is str for text in output):
        raise TestResultValidationError("Expected text output")
    if sum(map(len, output)) > task.budget.config.max_tool_output_chars:
        raise TestResultValidationError("Combined output exceeds limit")

    if status is not ExecutionStatus.REJECTED and reason is not None:
        raise TestResultValidationError("Unexpected rejection reason")
    if result.started is None:
        if (status is not ExecutionStatus.ERROR or outcome is not TestOutcome.INCONCLUSIVE
                or result.tests_run is not None or code is not None or reason is not None):
            raise TestResultValidationError("Invalid unknown start")
        return
    if not result.started and (result.tests_run != 0 or code is not None):
        raise TestResultValidationError("Tests reported without a process start")
    if status is ExecutionStatus.COMPLETED:
        if not result.started or result.tests_run is None or code is None:
            raise TestResultValidationError("Completed process never started")
        if outcome is TestOutcome.PASSED and (not result.tests_run or code != 0):
            raise TestResultValidationError("Passing requires tests and exit code zero")
        if outcome is TestOutcome.FAILED and (not result.tests_run or code in (None, 0)):
            raise TestResultValidationError("Failure requires tests and a nonzero exit code")
    elif (outcome is TestOutcome.FAILED and result.started is True
          and status in (ExecutionStatus.ERROR, ExecutionStatus.TIMED_OUT)
          and result.tests_run != 0 and reason is None):
        # B owns attribution of the trusted assertion before interruption.
        return
    elif outcome is not TestOutcome.INCONCLUSIVE:
        raise TestResultValidationError("Non-completed execution must be inconclusive")
    elif status is ExecutionStatus.REJECTED:
        if result.started or code is not None or not reason or not reason.strip():
            raise TestResultValidationError("Invalid pre-start rejection")
    elif status is ExecutionStatus.TIMED_OUT and not result.started:
        raise TestResultValidationError("Timed-out process never started")


def _reject(task: TaskSession, test_id: str, reason: str) -> TestResult:
    result = TestResult(
        task.task_id, test_id, task.workspace.commit_id,
        ExecutionStatus.REJECTED, TestOutcome.INCONCLUSIVE,
        exit_code=None, duration_ms=0, summary="", stdout="", stderr="",
        truncated=False, started=False, tests_run=0, rejection_reason=reason,
    )
    _validate_result(task, test_id, result)
    task.test_results.append(result)
    if task.budget.is_expired():
        task.status = TaskStatus.TIMED_OUT
    return result


class TaskInitializationError(Exception):
    def __init__(
        self, task_id: str, stage: str, session: TaskSession | None, status: TaskStatus
    ):
        super().__init__(f"Task initialization {status.value} during {stage}")
        self.task_id = task_id
        self.stage = stage
        self.session = session
        self.status = status


def _usable(budget: BudgetState) -> float:
    seconds = budget.usable_seconds()
    if seconds <= 0:
        raise TimeoutError("No usable initialization time remains")
    return seconds


def _copy_catalog(catalog: list[TestCatalogEntry]) -> list[TestCatalogEntry]:
    if not isinstance(catalog, list):
        raise ValueError("Expected a test catalog list")
    entries = []
    seen = set()
    for entry in catalog:
        if not isinstance(entry, TestCatalogEntry):
            raise ValueError("Invalid test catalog entry")
        if not isinstance(entry.test_id, str) or not entry.test_id.strip():
            raise ValueError("Expected a nonblank test ID")
        if entry.test_id in seen:
            raise ValueError("Duplicate test ID")
        if not isinstance(entry.description, str):
            raise ValueError("Invalid test description")
        if not isinstance(entry.source, str) or entry.source not in ("repository", "adapter"):
            raise ValueError("Invalid test source")
        seen.add(entry.test_id)
        entries.append(replace(entry))
    return entries


class TaskRuntime:
    def __init__(
        self,
        environment: EnvironmentPort,
        issue_client: IssueClient,
        config: BudgetConfig = BudgetConfig(),
        *,
        clock: Callable[[], float] = time.monotonic,
        task_id_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.environment = environment
        self.issue_client = issue_client
        self.config = config
        self.clock = clock
        self.task_id_factory = task_id_factory
        self.utc_now = utc_now
        self._admission = Lock()

    def create_task(
        self, repo_url: str, issue_url: str, requested_version: str | None = None
    ) -> TaskSession:
        validate_inputs(repo_url, issue_url, requested_version)
        task_id = self.task_id_factory()
        request = TaskRequest(task_id, repo_url, issue_url, requested_version)
        budget = BudgetState(self.config, clock=self.clock)
        session = None
        workspace_acquired = False
        stage = "acceptance"
        try:
            accepted = self.utc_now()
            if accepted.utcoffset() is None:
                raise ValueError("Acceptance timestamp must be timezone-aware")

            stage = "fetch_issue"
            issue = self.issue_client.fetch_issue(issue_url, timeout=min(10.0, _usable(budget)))
            if not isinstance(issue, IssueInfo):
                raise ValueError("Expected IssueInfo")
            session = TaskSession(
                task_id, request, issue, budget,
                status=TaskStatus.INITIALIZING, created_at=accepted.astimezone(UTC),
            )

            stage = "prepare_workspace"
            _usable(budget)
            workspace = self.environment.prepare_workspace(task_id, repo_url, requested_version)
            if not isinstance(workspace, WorkspaceResult) or workspace.task_id != task_id:
                raise ValueError("Invalid workspace or task identity")
            workspace_acquired = True
            if not isinstance(workspace.workspace_path, str) or not workspace.workspace_path.strip():
                raise ValueError("Invalid workspace path")
            branch = workspace.resolved_default_branch
            if not isinstance(branch, str) or not branch.strip():
                raise ValueError("Invalid resolved default branch")
            if not isinstance(workspace.commit_id, str):
                raise ValueError("Missing workspace commit")
            validate_version(workspace.commit_id)
            if requested_version and workspace.commit_id.lower() != requested_version.lower():
                raise ValueError("Workspace commit differs from requested commit")
            session.workspace = workspace

            stage = "build_test_catalog"
            _usable(budget)
            catalog = _copy_catalog(self.environment.build_test_catalog(task_id, issue))
            if budget.is_expired():
                raise TimeoutError("Deadline expired during catalog construction")
            session.catalog = catalog
            session.status = TaskStatus.READY
            return session
        except Exception as exc:
            status = TaskStatus.TIMED_OUT if budget.is_expired() else TaskStatus.FAILED
            if session is not None:
                session.status = status
            failure = TaskInitializationError(task_id, stage, session, status)
            if workspace_acquired:
                try:
                    self.environment.cleanup_workspace(task_id)
                except Exception:
                    logging.getLogger(__name__).warning("Workspace cleanup failed after %s", stage)
            raise failure from exc

    def run_registered_test(self, task: TaskSession, test_id: str) -> TestResult:
        # Make the READY check and transition atomic without locking adapter calls.
        with self._admission:
            if not isinstance(task, TaskSession) or task.status is not TaskStatus.READY:
                raise TaskExecutionError("Expected a ready task")
            workspace = task.workspace
            if (not isinstance(workspace, WorkspaceResult) or workspace.task_id != task.task_id
                    or task.request.task_id != task.task_id or not isinstance(workspace.commit_id, str)):
                raise TaskExecutionError("Missing or inconsistent task workspace")
            try:
                validate_version(workspace.commit_id)
            except ValueError as exc:
                raise TaskExecutionError("Invalid workspace commit") from exc
            if type(test_id) is not str:
                raise TaskExecutionError("Expected a string test ID")
            ids = set()
            for entry in task.catalog:
                if (not isinstance(entry, TestCatalogEntry) or type(entry.test_id) is not str
                        or not entry.test_id.strip() or entry.test_id in ids):
                    task.status = TaskStatus.FAILED
                    raise TaskExecutionError("Invalid or duplicate catalog ID")
                ids.add(entry.test_id)
            if test_id not in ids:
                return _reject(task, test_id, "Unknown test ID")

            budget = task.budget
            if budget.is_expired() or budget.effective_test_timeout() <= 0:
                return _reject(task, test_id, "No usable test time")
            if not budget.reserve_test_slot():
                return _reject(task, test_id, "No test slot available")
            timeout_seconds = budget.effective_test_timeout()
            if timeout_seconds <= 0:
                budget.settle_test_slot(started=False)
                return _reject(task, test_id, "No usable test time")
            task.status = TaskStatus.RUNNING_TEST

        # Only an explicit boolean False on a TestResult proves non-start.
        started = True
        try:
            result = self.environment.run_tests(task.task_id, test_id, timeout_seconds)
            if (isinstance(result, TestResult)
                    and all(type(getattr(result, k, None)) is str and getattr(result, k) == v
                            for k, v in (("task_id", task.task_id), ("test_id", test_id),
                                         ("commit_id", task.workspace.commit_id)))):
                if getattr(result, "started", None) is False:
                    started = not (type(result.execution_status) is ExecutionStatus
                                   and result.execution_status in (ExecutionStatus.ERROR, ExecutionStatus.REJECTED)
                                   and type(result.duration_ms) is int and result.duration_ms>=0
                                   and type(result.truncated) is bool
                                   and all(type(t) is str for t in (result.summary,result.stdout,result.stderr))
                                   and sum(map(len,(result.summary,result.stdout,result.stderr)))<=budget.config.max_tool_output_chars
                                   and result.test_outcome is TestOutcome.INCONCLUSIVE
                                   and result.exit_code is None and type(result.tests_run) is int
                                   and result.tests_run == 0
                                   and (result.rejection_reason is None if result.execution_status is ExecutionStatus.ERROR
                                        else type(result.rejection_reason) is str and result.rejection_reason.strip()))
        except Exception as exc:
            task.status = TaskStatus.FAILED
            raise TaskExecutionError("Environment failed to return a test result") from exc
        except BaseException:
            task.status = TaskStatus.FAILED
            raise
        finally:
            budget.settle_test_slot(started=started)

        try:
            _validate_result(task, test_id, result)
        except TestResultValidationError:
            task.status = TaskStatus.FAILED
            raise
        except AttributeError as exc:
            task.status = TaskStatus.FAILED
            raise TestResultValidationError("Incomplete TestResult") from exc
        task.test_results.append(result)
        task.status = TaskStatus.TIMED_OUT if budget.is_expired() else TaskStatus.READY
        return result
