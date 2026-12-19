"""Task context assembled once issue metadata is available."""

from dataclasses import dataclass, field
from datetime import UTC, datetime

from shared import (
    IssueInfo,
    TaskRequest,
    TaskStatus,
    TestCatalogEntry,
    TestResult,
    WorkspaceResult,
)

from .budget import BudgetState


@dataclass
class TaskSession:
    task_id: str
    request: TaskRequest
    issue: IssueInfo
    budget: BudgetState
    workspace: WorkspaceResult | None = None
    catalog: list[TestCatalogEntry] = field(default_factory=list, init=False)
    test_results: list[TestResult] = field(default_factory=list, init=False)
    status: TaskStatus = TaskStatus.CREATED
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    deadline_monotonic: float = field(init=False)

    def __post_init__(self) -> None:
        if self.request.task_id != self.task_id:
            raise ValueError("Request task_id does not match session task_id")
        if self.workspace is not None and self.workspace.task_id != self.task_id:
            raise ValueError("Workspace task_id does not match session task_id")
        self.deadline_monotonic = self.budget.deadline_monotonic
