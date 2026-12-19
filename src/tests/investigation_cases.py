"""Synthetic public issues and scripted decisions. No repository code is executed."""

import json
from dataclasses import dataclass
from unittest.mock import Mock

from agent import TaskRuntime
from agent.context import digest
from agent.investigation import investigate
from agent.model import ModelResponse, ModelToolCall
from shared import ExecutionStatus, IssueInfo, TestCatalogEntry, TestOutcome, TestResult
from tests.fake_exploration import FakeRepositoryExplorationPort
from tests.fake_model import FakeModel
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient


def control(action, **fields):
    return ModelResponse(json.dumps({"action": action, **fields}))


def plan(*tools, revise=False):
    return control("revise_plan" if revise else "plan", plan={
        "objective": "Compare the reported behavior to the pinned implementation",
        "steps": [{"id": f"s{i}", "description": f"Inspect with {tool}", "tool": tool,
                   "expected": "Relevant source or test observation"} for i, tool in enumerate(tools)],
        "completion_criteria": ["Identify a supported explanation or report uncertainty"],
    })


def tool(name, **args):
    return ModelResponse("", (ModelToolCall(name, args),))


def read(path="src/parser.py"):
    return tool("read_file", path=path, start_line=1, end_line=10)


def hypothesis(key, text, pro=(), con=(), status="open", reason="Needs more evidence"):
    return dict(id=key, text=text, supporting=list(pro), contradicting=list(con),
                status=status, reason=reason, questions=[])


def evaluate(*updates):
    return control("evaluate", hypotheses=updates)


def stop(sufficient=False):
    return control("stop", sufficient=sufficient)


def ref(n):
    # Expected fixture ID only. Production validation requires an actual recorded row.
    return digest(["one", "example/parser", SHA])[:16] + f"-{n}.0"


class Run:
    def __init__(self, *responses, body="Parser fails", title="Empty input"):
        self.clock = Mock(return_value=0)
        self.env = FakeEnvironment([TestCatalogEntry("baseline", "Existing suite", "repository")])
        self.env.run_result = TestResult(
            "one", "baseline", SHA, ExecutionStatus.COMPLETED, TestOutcome.FAILED,
            1, 35, "Baseline assertion", "", "", False, True, 1,
        )
        self.repo = FakeRepositoryExplorationPort()
        self.model = FakeModel(*responses)
        client = FakeIssueClient()
        client.fetch_issue = Mock(return_value=IssueInfo("example/parser", 7, title, body, ISSUE))
        self.runtime = TaskRuntime(self.env, client, clock=self.clock,
                                   task_id_factory=iter(("one", "two")).__next__)
        self.task = self.runtime.create_task(REPO, ISSUE, SHA)

    async def start(self, **options):
        return await investigate(self.task, self.runtime, self.repo, self.model, **options)


@dataclass(frozen=True)
class Case:
    title: str
    body: str
    path: str
    source: str
    responses: tuple[ModelResponse, ...]
    expected_tools: tuple[str, ...]
    expected_hypotheses: tuple[str, ...]
    expected_reason: str
    expected_observation: str
    allow_tests: bool = False

    def fixture(self):
        run = Run(*self.responses, title=self.title, body=self.body)
        run.repo.files = {self.path: self.source}
        return run


SYMBOL = Case(
    "Empty parse result", "Expected: []\nActual: None\nSteps to reproduce: parse('')",
    "src/parser.py", "def parse(value):\n    if not value: return None",
    (plan("search_code", "read_file"), tool("search_code", query="def parse"), read(),
     evaluate(hypothesis("empty", "Empty input may hit the None branch", [ref(2)],
                         reason="The guard returns None for false values"),
              hypothesis("caller", "Caller may transform input")),
     stop(True)),
    ("search_code", "read_file"), ("empty", "caller"), "sufficient_evidence", "return None",
)

PAGES = Case(
    "Page two repeats page one",
    "Expected behavior: items 11-20\nActual behavior: items 1-10\nRepro: page(2,10)",
    "pages.py", "def page(number, size):\n    offset = (number - 2) * size\n    return offset",
    (plan("search_code", "read_file"),
     evaluate(hypothesis("size", "The size may be fixed"),
              hypothesis("offset", "Index conversion may be wrong")),
     tool("search_code", query="offset ="), read("pages.py"),
     evaluate(hypothesis("size", "The size may be fixed", con=[ref(2)], status="rejected",
                         reason="The expression uses the size argument"),
              hypothesis("offset", "Page two may compute offset zero", [ref(1), ref(2)],
                         status="revised", reason="Subtracting two yields zero at page two")),
     stop(True)),
    ("search_code", "read_file"), ("size", "offset"), "sufficient_evidence", "number - 2",
)

BASELINE = Case(
    "Unexpected parser crash", "Actual: sometimes fails", "parser.py", "def parse(): pass",
    (plan("get_test_catalog", "run_registered_test"), tool("get_test_catalog"),
     tool("run_registered_test", test_id="baseline"),
     evaluate(hypothesis("prior", "An unrelated baseline failure is possible", [ref(2)]),
              hypothesis("input", "A specific input may trigger the issue")),
     control("request_clarification", question="Which input reproduces the crash?")),
    ("get_test_catalog", "run_registered_test"), ("prior", "input"),
    "user_clarification_required", "completed / failed", True,
)
