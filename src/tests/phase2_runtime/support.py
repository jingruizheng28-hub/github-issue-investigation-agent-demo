"""Only local interface fixtures. Never instantiate an SDK client or run an agent."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from agent.context import InvestigationContext
from agent.model import ModelResponse, ModelToolCall
from agent.orchestrator import InvestigationResult as Proposal
from agent.tools import ToolExecutor
from shared import ExecutionStatus, TestCatalogEntry, TestOutcome, TestResult
from tests.fakes import FakeEnvironment, FakeIssueClient, ISSUE, REPO, SHA
from tests.fake_exploration import FakeRepositoryExplorationPort

from phase2_runtime.admission import Control, Target
from phase2_runtime.explorer import ObservedExploration
from phase2_runtime.lifecycle import BoundRuntime, BudgetLink, TaskPort
from phase2_runtime.safety import encode, sha

TID = "1" * 32
RID = "2" * 32
IMAGE = "sha256:" + "3" * 64
GROUP = "repo_001"
CONTROL = Control("example/parser", 7, SHA, sha(encode(["Empty input", "Parser fails"])),
                  "approved-model", (IMAGE,), True, "5" * 64, "6" * 64)


def temporary():
    return TemporaryDirectory(dir=Path(__file__).resolve().parent)


def policy():
    return dict(scope="controlled_public_fixture", provider="cortensor_portal",
                repository=CONTROL.repository, issue_number=7, commit_id=SHA,
                issue_sha256=CONTROL.issue_sha256, model=CONTROL.model, images=[IMAGE],
                tests_permitted=True, environment_permitted=True, transfer_permitted=True,
                charges_permitted=True, pr6=CONTROL.pr6, pr7=CONTROL.pr7)


def test_result(**updates):
    return replace(TestResult(TID, GROUP, SHA, ExecutionStatus.COMPLETED, TestOutcome.FAILED,
                              1, 22, "HTTP 422 missing field", "RAW_STDOUT", "RAW_STDERR",
                              False, True, 2), **updates)


class Boundary:
    """A #11 TaskRuntime and ToolExecutor with its existing interface doubles."""

    def __init__(self, allow=True, *, tid=TID, target=None, group=True, control=CONTROL):
        self.now = 10.0
        self.target = target or Target(REPO, ISSUE, SHA, allow)
        self.link = BudgetLink(tid, lambda: self.now)
        self.issues = FakeIssueClient()
        self.env = FakeEnvironment([TestCatalogEntry(GROUP, "run a group", "repository")] if group else [])
        self.env.run_result = test_result(task_id=tid)
        self.manifest = SimpleNamespace(task_id=tid, workspace_id="7"*32, commit_id=SHA)
        self.env.manifest = Mock(return_value=self.manifest)
        self.repo = FakeRepositoryExplorationPort()
        self.repo.bind_issue = Mock(return_value=None)
        self.repo.before_test = Mock(return_value=None)
        self.repo.close_task = Mock(return_value=None)
        self.ledger = Mock()
        self.ledger.pinned = False  # No real checkout. Never present this as a real run.
        self.ledger.finish.return_value = dict(ledger_checked=None, executions=[])
        self.port = TaskPort(self.target, control, self.link, self.env, self.env, self.repo, self.ledger)
        self.rt = BoundRuntime(self.port, self.issues)
        self.explorer = ObservedExploration(self.port)

    def create(self):
        t = self.target
        self.task = self.rt.create_task(t.repo_url, t.issue_url, t.requested_version)
        self.port.bind_session(self.task)
        self.ctx = InvestigationContext(self.task)
        self.executor = ToolExecutor(self.rt, self.task, self.explorer, self.ctx, allow_tests=t.allow_tests)
        return self.task

    async def tool(self, name, **args):
        response = ModelResponse("", (ModelToolCall(name, args),))
        return await self.executor.execute(Proposal(self.task.task_id, SHA, response))

    def remaining(self, seconds):
        self.now = self.task.deadline_monotonic - seconds
