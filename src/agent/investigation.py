"""Autonomous triage of one initialized task. The host supplies trusted services."""

import re
from dataclasses import asdict, dataclass

from shared import IssueInfo

from .context import InvestigationContext, sanitize, display_issue
from .exploration import RepositoryExplorationPort
from .loop import AgentLoop, AgentLoopResult, LoopLimits, StopReason
from .model import ModelAdapter
from .orchestrator import InvestigationOrchestrator
from .runtime import TaskRuntime
from .session import TaskSession
from .tools import ToolExecutor, _public_id


@dataclass(frozen=True)
class IssueUnderstanding:
    summary: str
    expected: str | None
    actual: str | None
    constraints: tuple[str, ...]
    reproduction: tuple[str, ...]
    errors: tuple[str, ...]
    missing: tuple[str, ...]
    questions: tuple[str, ...]


def understand(issue: IssueInfo) -> IssueUnderstanding:
    """Extract explicit labels and Markdown sections without guessing missing facts."""
    labels = {
        "expected": "expected", "expected behavior": "expected", "expected behaviour": "expected",
        "actual": "actual", "actual behavior": "actual", "actual behaviour": "actual",
        "constraints": "constraints", "constraint": "constraints", "environment": "constraints",
        "steps to reproduce": "reproduction", "reproduction": "reproduction", "repro": "reproduction",
        "error": "errors", "errors": "errors", "error message": "errors", "stack trace": "errors",
    }
    sections = {name: [] for name in labels.values()}
    active = None
    # Remove armored private-key blocks before splitting into independently labeled lines.
    title, safe_body = display_issue(issue)
    body = re.sub(r"-----BEGIN [^\n]*PRIVATE KEY-----.*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)",
                  "[redacted]", safe_body[:12000], flags=re.S | re.I)
    for line in body.splitlines():
        line = line.strip()
        label, colon, tail = line.strip("# *").partition(":")
        key = label.strip(" *").lower()
        if key in labels:
            active = labels[key]
            line = tail.strip("* ") if colon else ""
        elif line.startswith("#"):
            active = None
        if not line:
            continue
        field = "errors" if re.match(r"[\w.]+(?:Error|Exception):", line) else active
        if field and len(sections[field]) < 5:
            sections[field].append(sanitize(line)[:240])
    prompts = {"expected": "What behavior was expected?", "actual": "What happened instead?",
               "reproduction": "Which input or steps reproduce this?"}
    missing = tuple(k for k in prompts if not sections[k])
    return IssueUnderstanding(
        title[:240], " ".join(sections["expected"]) or None,
        " ".join(sections["actual"]) or None, tuple(sections["constraints"]),
        tuple(sections["reproduction"]), tuple(sections["errors"]), missing,
        tuple(prompts[k] for k in missing),
    )


@dataclass(frozen=True)
class InvestigationResult:
    issue: IssueUnderstanding
    loop: AgentLoopResult
    test_invocations: tuple[str, ...]
    evidence_sufficient: bool
    limitations: tuple[str, ...]


async def investigate(task: TaskSession, runtime: TaskRuntime, exploration: RepositoryExplorationPort,
                      model: ModelAdapter, *, allow_tests: bool = False,
                      limits: LoopLimits = LoopLimits(), on_context=None) -> InvestigationResult:
    """The caller owns session creation, service selection and final cleanup."""
    context = InvestigationContext(task)
    if on_context is not None:
        on_context(context)
    issue = understand(task.issue)
    for question in issue.questions:
        context.add(question)
    executor = ToolExecutor(runtime, task, exploration, context, allow_tests=allow_tests)
    catalog = [{"test_id": entry.test_id, "description": sanitize(entry.description)[:160]}
               for entry in task.catalog[:12] if _public_id(entry.test_id)]
    briefing = {
        "issue": asdict(issue),
        "default_branch": sanitize(task.workspace.resolved_default_branch)[:120],
        "catalog": catalog,
        "catalog_partial": len(task.catalog) > len(catalog),
    }
    loop = AgentLoop(task, context, InvestigationOrchestrator(model), executor,
                     briefing=briefing, limits=limits)
    result = await loop.run()
    sufficient = result.reason == StopReason.SUFFICIENT_EVIDENCE
    tests = tuple(h.invocation_id for h in result.trace.history
                  if h.tool == "run_registered_test" and h.status == "ok")
    limits_found = list(result.limitations)
    if not sufficient:
        limits_found.append("Insufficient evidence for a supported explanation")
    limits_found.append("Hypotheses are provisional. Causality has not been verified.")
    return InvestigationResult(issue, result, tests, sufficient, tuple(limits_found))
