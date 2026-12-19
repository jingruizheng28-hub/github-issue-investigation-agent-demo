from typing import Protocol

from shared import IssueInfo, TestCatalogEntry, TestResult, WorkspaceResult


class EnvironmentOperationError(Exception):
    """Environment setup failed during workspace preparation or catalog construction."""


class EnvironmentPort(Protocol):
    """Task-scoped operations. Setup may raise EnvironmentOperationError.

    Execution returns structured outcomes.
    """

    def prepare_workspace(
        self, task_id: str, repo_url: str, requested_version: str | None
    ) -> WorkspaceResult: ...

    def build_test_catalog(
        self, task_id: str, issue: IssueInfo
    ) -> list[TestCatalogEntry]: ...

    def run_tests(self, task_id: str, test_id: str, timeout_seconds: int) -> TestResult: ...

    def cleanup_workspace(self, task_id: str) -> None: ...


class IssueClient(Protocol):
    def fetch_issue(self, issue_url: str, *, timeout: float) -> IssueInfo: ...
