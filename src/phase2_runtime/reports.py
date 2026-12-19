"""A owns report construction. These additional read-only checks also work after cleanup."""

from __future__ import annotations

from dataclasses import asdict

from agent.budget import BudgetConfig
from agent.context import (ConfirmedFinding, EvidenceRecord, Hypothesis, HypothesisStatus,
                           Observation, PlanSnapshot, PlanStep, ToolHistory, sanitize)
from agent.investigation import IssueUnderstanding
from agent.loop import State, StopReason, Turn, observed_fact
from agent.report import InvestigationReport, ReportValidator, TestCitation, _markdown
from shared import ExecutionStatus, TestOutcome

from .lifecycle import consistent
from .safety import decode, encode, public, require, safe_path, same, sha, signals


def render(task, result):
    validator = ReportValidator(task, result)
    report = validator.build()
    raw = validator.json(report)
    markdown = validator.markdown(report)
    public(decode(raw))
    public(markdown)
    return report, {"report.json": raw.encode(), "report.md": markdown.encode()}


def _plan(p):
    if p is None:
        return None
    return PlanSnapshot(**{**p, "steps": tuple(PlanStep(**s) for s in p["steps"])})


def restore(r):
    """Rebuild A #11's immutable *projection* for an exact Markdown comparison.

    The original ReportValidator ran against the live session. This operation
    cannot recover raw streams, the whole trace or a new validation receipt.
    """
    return InvestigationReport(**{
        **r, "config": BudgetConfig(**r["config"]), "issue": IssueUnderstanding(**r["issue"]),
        "questions": tuple(r["questions"]), "limitations": tuple(r["limitations"]),
        "next_actions": tuple(r["next_actions"]),
        "initial_plan": _plan(r["initial_plan"]), "final_plan": _plan(r["final_plan"]),
        "timeline": tuple(Turn(**{**t, "plan": _plan(t["plan"])}) for t in r["timeline"]),
        "actions": tuple(ToolHistory(**a) for a in r["actions"]),
        "evidence": tuple(EvidenceRecord(**e) for e in r["evidence"]),
        "observations": tuple(Observation(**o) for o in r["observations"]),
        "findings": tuple(ConfirmedFinding(**f) for f in r["findings"]),
        "hypotheses": tuple(Hypothesis(**{**h, "status": HypothesisStatus(h["status"])})
                            for h in r["hypotheses"]),
        "tests": tuple(TestCitation(**{**t, "execution_status": ExecutionStatus(t["execution_status"]),
                                       "test_outcome": TestOutcome(t["test_outcome"])})
                       for t in r["tests"]),
        "state": State(r["state"]), "reason": StopReason(r["reason"]),
    })


def _test(citation, row, audit):
    index = citation.result_index
    records = [t for t in audit["tests"] if t["test_result_index"] == index]
    require(type(index) is int and index >= 0 and len(records) == 1, "missing_saved_test")
    record, origin = records[0], row["origin"]
    saved = record["saved"]
    require(saved is not None and consistent(saved) is not False and same(saved, origin.get("saved"))
            and same(record["b_result"], origin.get("b_result"))
            and record.get("execution_id") == origin.get("execution_id")
            and record["invocation_id"] == citation.invocation_id == row["invocation_id"]
            and citation.test_id == row["test_id"] == record["test_id"]
            and citation.evidence_id == row["evidence_id"] and index == row["test_result_index"]
            and row["test_run_id"] == (citation.invocation_id if citation.started else None),
            "test_citation")
    d = asdict(citation)
    require(all(same(d[k], saved[k]) for k in ("test_id", "execution_status", "test_outcome",
                                               "started", "exit_code", "tests_run", "duration_ms"))
            and d["summary"] == saved["citation_summary"]
            and d["truncated"] is saved["citation_truncated"], "test_projection")
    payload = decode(row["excerpt"])
    expected = {k: saved[k] for k in ("test_id", "execution_status", "test_outcome", "started",
                                      "exit_code", "tests_run", "duration_ms")}
    require(same(payload, dict(source_type="test", **expected, text=citation.summary)), "test_evidence")
    return payload


def _hypotheses(report, rows, requests):
    known = {}
    updates = [(c["request_index"], update) for c in requests
               if c.get("turn_action") == "evaluate" and c["turn_outcome"] == "accepted"
               for update in c["hypothesis_updates"]]
    for h, (request_index, update) in zip(report.hypotheses, updates, strict=True):
        require(update == dict(id=h.id, status=h.status.value), "hypothesis_order")
        previous = known.get(h.id)
        require(h.status is HypothesisStatus.OPEN if not previous
                else previous.status is not HypothesisStatus.REJECTED, "hypothesis_transition")
        require(not set(h.supporting) & set(h.contradicting)
                and (h.status is not HypothesisStatus.REJECTED or h.contradicting),
                "hypothesis_conflict")
        for kind in ("supporting", "contradicting"):
            ids = getattr(h, kind)
            inherited = getattr(previous, kind) if previous else ()
            require(len(set(ids)) == len(ids) and set(inherited) <= set(ids), "revision_conflict")
            for key in ids:
                require(key in rows and (key in inherited or any(
                    ref["request_index"] == request_index and ref["hypothesis_id"] == h.id
                    and ref["kind"] == kind and ref["status"] == h.status
                    for ref in rows[key]["explicit_refs"])), "unattributed_hypothesis")
        known[h.id] = h
    for key, row in rows.items():
        for ref in row["explicit_refs"]:
            h = known[ref["hypothesis_id"]]
            require(key in getattr(h, ref["kind"]), "unused_explicit_reference")
    if report.sufficient:
        require(requests and requests[-1]["proposed_stop"] is True
                and report.final_plan and report.final_plan.steps
                and all(s.status == "done" for s in report.final_plan.steps), "unsupported_stop")
        last_change = max((c["request_index"] for c in requests if c.get("invocation_id")
                           or c.get("turn_action") in ("plan", "revise_plan")), default=0)
        evaluated = {u["id"] for n, u in updates if n > last_change}
        require(any(h.id in evaluated and h.status != HypothesisStatus.REJECTED
                    and not h.contradicting and not h.questions and any(
                        rows[k]["source_type"] == "file" and rows[k]["excerpt"].strip()
                        and not rows[k]["truncated"] and "[redacted]" not in rows[k]["excerpt"]
                        and not rows[k]["excerpt"].endswith("[truncated]") for k in h.supporting)
                    for h in known.values()), "unsupported_conclusion")


def report_checks(run, audit, rows, raw, markdown):
    """Raise on an inconsistent or incomplete projection. Never add facts to the report."""
    r = restore(raw)
    require(same(raw, asdict(r)) and same(r.version, 1)
            and all(same(raw[k], run[k]) for k in ("task_id", "repository", "commit_id", "issue_number"))
            and r.reason == run["stop_reason"] and r.state == run["status"]
            and r.sufficient is (r.reason == StopReason.SUFFICIENT_EVIDENCE)
            and r.sufficient is (r.state == State.COMPLETED), "report_identity")
    require(all(sha(encode(raw[k])) == audit["report_source_sha256"][k] for k in (
        "issue", "timeline", "final_plan", "hypotheses", "limitations", "questions", "budget_exhausted")),
        "report_source_fields")
    require(_markdown(r) == markdown and same(asdict(r.config), run["budget"]["runtime"]),
            "markdown_or_config")
    usage = run["usage"]
    require(same((r.model_calls, r.tool_calls, r.consumed_runs, len(r.timeline)),
                 (usage["model_calls"], usage["tool_calls"], usage["test_runs"], usage["steps"]))
            and 0 <= r.elapsed_ms <= usage["elapsed_ms"], "report_counts")
    if "loop_elapsed_ms" in run:
        require(same(run["loop_elapsed_ms"], r.elapsed_ms), "loop_elapsed")
        for c, turn in zip(audit["requests"], r.timeline):
            require((c["turn_action"], c["turn_outcome"]) == (turn.action, turn.outcome), "turn_conflict")
    require(r.limitations and r.next_actions and
            (run["allow_tests"] or "Test execution disabled by host" in r.limitations)
            and "Hypotheses are provisional. Causality has not been verified." in r.limitations,
            "missing_limits")
    require([t.invocation_id for t in r.timeline if t.invocation_id]
            == [a.invocation_id for a in r.actions if a.status != "cancelled"], "timeline")
    require(r.initial_plan == next((t.plan for t in r.timeline if t.plan), None), "plan")
    for a, event in zip(r.actions, audit["actions"], strict=True):
        args = decode(a.arguments_json)
        public(args)
        require(same(args, event["arguments"]) and not a.rows and not a.fingerprints and a.task_id == r.task_id
                and a.commit_id == r.commit_id and all(
                    same(getattr(a, k), event[k]) for k in (
                        "invocation_id", "status", "tool", "evidence_ids", "test_result_index",
                        "duration_ms", "truncated", "timeout_seconds", "usable_seconds"))
                and ("query" not in args or args["query"] == "[withheld]"), "action")
        if "path" in args:
            require(safe_path(args["path"]), "unsafe_report_path")
        for key in a.evidence_ids:
            require(rows[key]["tool"] == a.tool and rows[key]["invocation_id"] == a.invocation_id,
                    "misattributed_action")
            if a.tool == "read_file":
                require(args["path"] == rows[key]["path"]
                        and args["start_line"] <= rows[key]["start_line"]
                        <= rows[key]["end_line"] <= args["end_line"], "read_range")
            if a.tool == "run_registered_test":
                require(args == {"test_id": rows[key]["test_id"]}, "test_arguments")
    for i, k in enumerate(audit["requests"]):
        if i < len(r.timeline):
            t = r.timeline[i]
            require((k["turn_action"], k["turn_outcome"], k["invocation_id"])
                    == (t.action, t.outcome, t.invocation_id), "turn_mismatch")
    require([x.evidence_id for x in r.evidence] == list(rows), "missing_report_evidence")
    citations = {t.evidence_id: t for t in r.tests}
    require(list(citations) == [k for k in rows if rows[k]["source_type"] == "test"]
            and len(citations) == len(r.tests) == audit["saved_count"]
            and [c.result_index for c in r.tests] == list(range(len(r.tests))), "test_indexes")
    facts, findings = [], []
    for e in r.evidence:
        key = e.evidence_id
        row = rows[key]
        require(all(same(v, row[k]) for k, v in asdict(e).items()), "report_evidence_changed")
        citation = citations.get(key)
        payload = _test(citation, row, audit) if citation else {}
        fact = sanitize(observed_fact(e, payload))
        facts.append(Observation(fact, (key,)))
        confirmed = bool(citation and citation.execution_status is ExecutionStatus.COMPLETED)
        if confirmed:
            findings.append(ConfirmedFinding(fact, (key,)))
        require(same(row["report_projection"], dict(observation=True, finding=confirmed,
                     summary_from_result=citation is not None,
                     http_status=signals(citation.summary) if citation else None)), "automatic_projection")
    require(same([asdict(o) for o in facts], raw["observations"])
            and same([asdict(f) for f in findings], raw["findings"]), "fact_promotion")
    _hypotheses(r, rows, audit["requests"])
    expected = ["Verify the proposed explanation against a controlled reproduction." if r.sufficient else
                "Resolve open questions and collect missing evidence."]
    if any(t.test_outcome != TestOutcome.PASSED for t in r.tests):
        expected.append("Compare against a known baseline and check runner diagnostics.")
    require(same(expected, r.next_actions), "changed_next_actions")
    return True
