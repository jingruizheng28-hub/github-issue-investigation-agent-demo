from shared import IssueInfo, TestCatalogEntry, TestResult, WorkspaceResult

REPO = "https://github.com/example/parser"
ISSUE = REPO + "/issues/7"
SHA = "a1" * 20


class FakeIssueClient:
    def __init__(self):
        self.calls = []
        self.error = None

    def fetch_issue(self, issue_url: str, *, timeout: float) -> IssueInfo:
        self.calls.append((issue_url, timeout))
        if self.error:
            raise self.error
        return IssueInfo("example/parser", 7, "Empty input", "Parser fails", ISSUE)


class FakeEnvironment:
    def __init__(self, catalog=None):
        self.catalog = [] if catalog is None else catalog
        self.calls = []
        self.prepare_error = None
        self.catalog_error = None
        self.cleanup_calls = []
        self.cleanup_error = None
        self.workspace = None
        self.run_result = None
        self.run_error = None

    def prepare_workspace(
        self, task_id: str, repo_url: str, requested_version: str | None
    ) -> WorkspaceResult:
        self.calls.append(("prepare", task_id, repo_url, requested_version))
        if self.prepare_error:
            raise self.prepare_error
        return self.workspace or WorkspaceResult(
            task_id, f"/tasks/{task_id}", requested_version or SHA, "main", requested_version
        )

    def build_test_catalog(
        self, task_id: str, issue: IssueInfo
    ) -> list[TestCatalogEntry]:
        self.calls.append(("catalog", task_id, issue))
        if self.catalog_error:
            raise self.catalog_error
        return self.catalog

    def cleanup_workspace(self, task_id: str) -> None:
        self.cleanup_calls.append(task_id)
        if self.cleanup_error is not None:
            raise self.cleanup_error

    def run_tests(self, task_id: str, test_id: str, timeout_seconds: int) -> TestResult:
        self.calls.append(("run", task_id, test_id, timeout_seconds))
        if self.run_error is not None:
            raise self.run_error
        return self.run_result
