"""One live model turn against a synthetic issue. No repository or tools run."""

import asyncio
import os

from agent import BudgetState, TaskSession
from agent.model import ModelError
from agent.openminion_adapter import OpenMinionAdapter
from agent.orchestrator import InvestigationOrchestrator
from shared import IssueInfo, TaskRequest, TaskStatus, TestCatalogEntry, WorkspaceResult


async def main() -> int:
    if not os.environ.get("CORTENSOR_API_KEY", "").strip():
        print("Live smoke test requires CORTENSOR_API_KEY.")
        return 2
    repo = "https://github.com/example/catalog"
    request = TaskRequest("demo", repo, repo + "/issues/7")
    task = TaskSession(
        request.task_id, request,
        IssueInfo("example/catalog", 7, "Page two repeats page one",
                  "Both requests return HTTP 200, but their IDs are identical.", request.issue_url),
        BudgetState(), WorkspaceResult("demo", "/synthetic", "ab" * 20, "main"),
        status=TaskStatus.READY,
    )
    task.catalog.append(TestCatalogEntry("pagination", "Compare page IDs", "adapter"))
    try:
        result = await InvestigationOrchestrator(OpenMinionAdapter()).investigate(task)
    except ModelError as exc:
        print(type(exc).__name__)
        return 1
    print("Model response received for", result.task_id, result.commit_id)
    print("Usage", result.response.usage)
    print("Proposed tests", [call.arguments["test_id"] for call in result.response.tool_calls])
    print("Summary", ascii(result.response.text))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
