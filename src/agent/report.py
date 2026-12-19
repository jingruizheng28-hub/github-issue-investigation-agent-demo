"""Deterministic projections of a trusted Runtime session and its M5 trace."""

import json
import re
from dataclasses import asdict, dataclass, replace

from shared import ExecutionStatus, TestOutcome

from .budget import BudgetConfig
from .context import (
    ConfirmedFinding, EvidenceRecord, Hypothesis, HypothesisStatus, InvestigationContext,
    Observation, PlanSnapshot, ToolHistory, sanitize,
)
from .exploration import valid_path
from .github import parse_repo_url, parse_issue_url
from .investigation import InvestigationResult, IssueUnderstanding, understand
from .loop import State, StopReason, Turn, observed_fact
from .runtime import _validate_result, TestResultValidationError
from .session import TaskSession


class ReportError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"Invalid investigation report ({code})")


def require(ok, code):
    if not ok:
        raise ReportError(code)


@dataclass(frozen=True)
class TestCitation:
    evidence_id: str
    invocation_id: str
    result_index: int
    test_id: str
    execution_status: ExecutionStatus
    test_outcome: TestOutcome
    started: bool | None
    exit_code: int | None
    tests_run: int | None
    duration_ms: int
    summary: str
    truncated: bool


@dataclass(frozen=True)
class InvestigationReport:
    version: int
    task_id: str
    repository: str
    commit_id: str
    issue_number: int
    issue: IssueUnderstanding
    initial_plan: PlanSnapshot | None
    final_plan: PlanSnapshot | None
    timeline: tuple[Turn, ...]
    actions: tuple[ToolHistory, ...]
    evidence: tuple[EvidenceRecord, ...]
    tests: tuple[TestCitation, ...]
    observations: tuple[Observation, ...]
    findings: tuple[ConfirmedFinding, ...]
    hypotheses: tuple[Hypothesis, ...]
    questions: tuple[str, ...]
    limitations: tuple[str, ...]
    next_actions: tuple[str, ...]
    sufficient: bool
    state: State
    reason: StopReason
    model_calls: int
    tool_calls: int
    consumed_runs: int
    elapsed_ms: int
    budget_exhausted: bool
    config: BudgetConfig


def _test(task, event, item):
    i = event.test_result_index
    require(type(i) is int and 0 <= i < len(task.test_results), "missing_test")
    result = task.test_results[i]
    _validate_result(task, item["test_id"], result)
    require(json.loads(event.arguments_json) == {"test_id": result.test_id}, "test_arguments")
    from .context import test_row, digest
    expected, clipped = test_row(result)
    require(event.truncated is clipped and event.fingerprints == (digest(expected),), "test_mismatch")
    require(json.dumps(item, sort_keys=True) == json.dumps(expected, sort_keys=True)
            and event.summary == f"{result.execution_status.value} / {result.test_outcome.value}",
            "test_mismatch")
    summary = sanitize(result.rejection_reason or result.summary)
    return TestCitation(event.evidence_ids[0], event.invocation_id, i, result.test_id,
                        result.execution_status, result.test_outcome, result.started,
                        result.exit_code, result.tests_run, result.duration_ms,
                        expected["text"], clipped)


_SOURCES = {"search_code": "match", "read_file": "file", "list_repository_files": "listing",
            "get_repository_metadata": "metadata", "get_test_catalog": "catalog",
            "run_registered_test": "test"}


def _project(task, result):
    loop, trace = result.loop, result.loop.trace
    repo, number = parse_issue_url(task.request.issue_url)
    require(re.fullmatch(r"[\w.-]{1,128}", task.task_id) and sanitize(task.task_id) == task.task_id
            and loop.task_id == task.task_id == trace.task_id
            and repo.lower() == trace.repository.lower() == parse_repo_url(task.request.repo_url).lower()
            and number == task.issue.issue_number and result.issue == understand(task.issue)
            and re.fullmatch("[0-9a-fA-F]{40}", trace.commit_id)
            and (task.request.requested_version or trace.commit_id).lower() == trace.commit_id.lower(),
            "identity")
    require(task.workspace and task.workspace.commit_id == trace.commit_id, "pin")
    returned_repo, returned_number = parse_issue_url(task.issue.html_url)
    require(returned_repo.lower() == repo.lower() and returned_number == number, "issue_url")
    require(isinstance(loop.reason, StopReason) and isinstance(loop.state, State)
            and loop.tool_calls == len(trace.history) and loop.model_calls == task.budget.model_calls
            and loop.elapsed_ms >= 0 and result.evidence_sufficient ==
            (loop.reason == StopReason.SUFFICIENT_EVIDENCE) == (loop.state == State.COMPLETED),
            "metadata")
    context = InvestigationContext.restore(task, trace)
    require(tuple(context.evidence) == loop.evidence_ids and context.snapshot() == trace, "evidence_index")
    refs = [t.invocation_id for t in loop.turns if t.invocation_id]
    require(refs == [h.invocation_id for h in trace.history if h.status != "cancelled"], "timeline")
    facts, tests, findings = [], [], []
    limits = list(result.limitations)
    for h in trace.history:
        require(h.duration_ms >= 0 and len(h.summary) <= 300 and len(h.arguments_json) <= 2048
                and (h.tool in _SOURCES or (h.tool == "unknown" and h.status != "ok")), "action")
        if h.status == "ok" and h.tool == "run_registered_test":
            require(len(h.rows) == 1, "missing_test")
        for key, raw in zip(h.evidence_ids, h.rows, strict=True):
            e = context.evidence[key]
            item = json.loads(raw)
            require(e.source_type == _SOURCES.get(h.tool) and len(raw) <= 4000
                    and sanitize(e.excerpt) == e.excerpt, "source")
            if e.source_type in ("file", "match", "listing"):
                require(valid_path(e.path), "path")
                if e.source_type != "listing":
                    require(type(e.start_line) is int and type(e.end_line) is int
                            and 1 <= e.start_line <= e.end_line < e.start_line + 100, "lines")
                    if e.source_type == "file":
                        args = json.loads(h.arguments_json)
                        require(e.path == args["path"] and args["start_line"] <= e.start_line
                                and e.end_line <= args["end_line"], "range")
                else:
                    limits.append("Listings identify paths only. Line locations unavailable.")
            if e.source_type not in ("file", "match"):
                require(e.start_line is None and e.end_line is None, "unexpected_lines")
            if e.source_type == "metadata":
                require(item["repository"] == trace.repository and item["commit"] == trace.commit_id,
                        "metadata_identity")
            fact = sanitize(observed_fact(e, item))
            facts.append(Observation(fact, (key,)))
            if e.source_type == "test":
                citation = _test(task, h, item)
                tests.append(citation)
                if citation.execution_status == ExecutionStatus.COMPLETED:
                    findings.append(ConfirmedFinding(fact, (key,)))
    require(tuple(facts) == trace.observations and tuple(findings) == trace.findings, "claims")
    require(tuple(t.invocation_id for t in tests) == result.test_invocations
            and len({t.result_index for t in tests}) == len(tests), "test_references")
    for h in trace.hypotheses:
        ids = h.supporting + h.contradicting
        require(isinstance(h.status, HypothesisStatus) and len(set(ids)) == len(ids)
                and (h.status != HypothesisStatus.REJECTED or h.contradicting), "hypothesis")
    if result.evidence_sufficient:
        latest = {h.id: h for h in trace.hypotheses}
        require(any(context.evidence[k].source_type == "file" for h in latest.values()
                    if h.status != HypothesisStatus.REJECTED and not h.contradicting
                    for k in h.supporting), "insufficient")
    initial = next((t.plan for t in loop.turns if t.plan), None)
    next_steps = ("Verify the proposed explanation against a controlled reproduction.",) if (
        result.evidence_sufficient) else ("Resolve open questions and collect missing evidence.",)
    if any(t.test_outcome != TestOutcome.PASSED for t in tests):
        next_steps += ("Compare against a known baseline and check runner diagnostics.",)
    # Do not serialize raw rows, private search terms, fingerprints of requests or streams.
    actions = tuple(replace(h, rows=(), fingerprints=()) for h in trace.history)
    return InvestigationReport(
        1, trace.task_id, trace.repository, trace.commit_id, number, result.issue,
        initial, trace.plan, loop.turns, actions, tuple(context.evidence.values()), tuple(tests),
        trace.observations, trace.findings, trace.hypotheses, trace.questions,
        tuple(dict.fromkeys(limits)), next_steps, result.evidence_sufficient,
        loop.state, loop.reason, loop.model_calls, loop.tool_calls, task.budget.consumed_test_runs,
        loop.elapsed_ms, loop.budget_exhausted, task.budget.config,
    )


def _json(report):
    return json.dumps(asdict(report), sort_keys=True, indent=2, ensure_ascii=True,
                      allow_nan=False).replace("<", "\\u003c").replace(">", "\\u003e")


def _quote(value):
    # Keep every external string on one line, inside a code span with no delimiter escapes.
    text = " ".join(sanitize(str(value)).split()).replace(chr(96), "ˋ")
    return chr(96) + "".join(c for c in text if c.isprintable()).replace(
        "<", "‹").replace(">", "›") + chr(96) if text else "unavailable"


def _markdown(r):
    q = _quote
    def cite(ids):
        return " ".join(f"[{key}](#ev-{key.replace('.', '-')})" for key in ids)

    lines = ["# Investigation report", "",
             f"**{q(r.repository)} · {q(r.commit_id)}**", "",
             f"Task {q(r.task_id)} · Issue #{r.issue_number} · {q(r.issue.summary)}", "",
             "## Executive summary", "",
             "Provisional explanation supported for triage." if r.sufficient else
             "**Insufficient evidence for a supported explanation.**",
             f"State {q(r.state)} · Stop reason {q(r.reason)}", "",
             "## Reported behavior", "",
             f"- Expected {q(r.issue.expected or '')}", f"- Actual {q(r.issue.actual or '')}"]
    for name in ("constraints", "reproduction", "errors", "missing"):
        lines.append(f"- {name.title()} {q(' | '.join(getattr(r.issue, name)))}")
    for name, plan in (("Initial plan", r.initial_plan), ("Final plan", r.final_plan)):
        lines.extend(["", f"## {name}", "", q(plan.objective) if plan else "Unavailable"])
        if plan:
            for s in plan.steps:
                lines.append(f"- {q(s.id)} {q(s.description)} · {q(s.tool)} · {q(s.status)} · "
                             f"Expected {q(s.expected)}")
            lines.append(f"- Criteria {q(' | '.join(plan.completion_criteria))}")
    lines.extend(["", "## Timeline", ""])
    for i, t in enumerate(r.timeline, 1):
        lines.append(f"{i}. {q(t.action)} · {q(t.outcome)}" +
                     (f" · {q(t.invocation_id)}" if t.invocation_id else ""))
    for h in r.actions:
        lines.append(f"- {q(h.invocation_id)} {q(h.tool)} {q(h.arguments_json)} "
                     f"{q(h.status)} · {h.duration_ms} ms {cite(h.evidence_ids)}")
    lines.extend(["", "## Evidence at the pinned commit", ""])
    for e in r.evidence:
        location = q(e.path) if e.path else ""
        if e.start_line:
            location += f" lines {e.start_line}–{e.end_line}"
        lines.extend([f"### ev-{e.evidence_id.replace('.', '-')}", "",
                      f"{q(e.evidence_id)} · {q(e.tool)} · {q(e.invocation_id)} {location}", "",
                      q(e.excerpt), ""])
    if not r.evidence:
        lines.append("No recorded evidence.")
    lines.extend(["", "## Test requests", ""])
    if not r.tests:
        lines.append("No matching test results recorded.")
    for t in r.tests:
        lines.append(f"- {q(t.test_id)} · {q(t.invocation_id)} · {q(t.execution_status)} / "
                     f"{q(t.test_outcome)} · started {t.started} · cases {t.tests_run if t.tests_run is not None else '未知'} · "
                     f"exit {t.exit_code if t.exit_code is not None else 'unavailable'} · "
                     f"{t.duration_ms} ms · {q(t.summary)} {cite([t.evidence_id])}")
    for name, claims in (("Observations", r.observations), ("Confirmed facts", r.findings)):
        lines.extend(["", "## " + name, ""])
        lines.extend([f"- {q(c.text)} {cite(c.evidence_ids)}" for c in claims] or ["None recorded."])
    lines.extend(["", "## Hypotheses in revision order", ""])
    for h in r.hypotheses:
        label = "rejected" if h.status == HypothesisStatus.REJECTED else (
            "provisional" if h.supporting and not h.contradicting else "open question")
        lines.append(f"- {q(h.id)} · {label} ({h.status.value}) · {q(h.text)} · {q(h.reason)} · "
                     f"support {cite(h.supporting) or 'none'} · contrary {cite(h.contradicting) or 'none'}")
    if not r.hypotheses:
        lines.append("None proposed.")
    for name, items in (("Unresolved questions", r.questions + tuple(
            question for h in r.hypotheses for question in h.questions)),
            ("Confidence and limitations", r.limitations), ("Recommended next actions", r.next_actions)):
        lines.extend(["", "## " + name, ""] + ([f"- {q(v)}" for v in items] or ["None recorded."]))
    lines.extend(["", "## Execution statistics", "",
                  f"Model attempts {r.model_calls}/{r.config.max_model_calls} · "
                  f"Tool requests {r.tool_calls} · Test slots consumed {r.consumed_runs}/{r.config.max_test_runs} · "
                  f"Elapsed {r.elapsed_ms} ms · Budget exhausted {r.budget_exhausted}"])
    return "\n".join(lines) + "\n"


class ReportValidator:
    """Validate against host records at investigation close, before reusing the session."""

    def __init__(self, task: TaskSession, result: InvestigationResult, max_chars=256000):
        self.task, self.result, self.max_chars = task, result, max_chars

    def build(self) -> InvestigationReport:
        try:
            report = _project(self.task, self.result)
            require(max(len(_json(report)), len(_markdown(report))) <= self.max_chars, "size")
            return report
        except ReportError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, TestResultValidationError):
            raise ReportError("invalid_trace") from None

    def validate(self, report: InvestigationReport):
        expected = self.build()
        require(isinstance(report, InvestigationReport) and report == expected
                and _json(report) == _json(expected), "record_mismatch")

    def json(self, report: InvestigationReport) -> str:
        self.validate(report)
        return _json(report)

    def markdown(self, report: InvestigationReport) -> str:
        self.validate(report)
        return _markdown(report)
