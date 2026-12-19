"""Shared data contracts for issue investigation."""

from dataclasses import dataclass
from enum import Enum
from typing import Literal


class ExecutionStatus(str, Enum):
    COMPLETED = "completed"
    REJECTED = "rejected"
    TIMED_OUT = "timed_out"
    ERROR = "error"


class TestOutcome(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


class TaskStatus(str, Enum):
    CREATED = "created"
    INITIALIZING = "initializing"
    READY = "ready"
    RUNNING_TEST = "running_test"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


@dataclass
class TaskRequest:
    task_id: str
    repo_url: str
    issue_url: str
    requested_version: str | None = None


@dataclass
class IssueInfo:
    """An issue with an empty string for a missing body."""

    repository_full_name: str
    issue_number: int
    title: str
    body: str
    html_url: str


@dataclass
class WorkspaceResult:
    task_id: str
    workspace_path: str
    commit_id: str
    resolved_default_branch: str
    requested_version: str | None = None


@dataclass
class TestCatalogEntry:
    test_id: str
    description: str
    source: Literal["repository", "adapter"]


@dataclass
class TestResult:
    task_id: str
    test_id: str
    commit_id: str
    execution_status: ExecutionStatus
    test_outcome: TestOutcome
    exit_code: int | None
    duration_ms: int
    summary: str
    stdout: str
    stderr: str
    truncated: bool
    started: bool | None
    tests_run: int | None
    rejection_reason: str | None = None
