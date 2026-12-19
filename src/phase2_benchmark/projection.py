"""Cross-check A #11's actual report types and projection, without running a loop.

Only PR7, with the live TaskSession, can run ReportValidator.validate. Offline
we check the frozen shape, identities, deterministic Markdown and cross-links.
"""
from dataclasses import asdict, fields as members, is_dataclass
from enum import Enum
import types
from typing import get_args, get_origin

from agent.context import digest as a_digest, sanitize
from agent.exploration import valid_path
from agent.investigation import understand
from agent.loop import observed_fact
from agent.report import InvestigationReport, _markdown
from shared import IssueInfo

from .samples import issue
from .storage import (Invalid, decode, fields, hexstr, identifier, integer, matches,
                      number, require, safe, same)


SOURCES = {"search_code": "match", "read_file": "file", "list_repository_files": "listing",
           "get_repository_metadata": "metadata", "get_test_catalog": "catalog",
           "run_registered_test": "test"}


def _unpack(value, schema):
    """Exact JSON types, including bool versus integer. No extra Report fields."""
    if get_origin(schema) is types.UnionType:
        for variant in get_args(schema):
            try:
                return _unpack(value, variant)
            except Invalid:
                pass
        raise Invalid("report_union")
    if get_origin(schema) is tuple:
        require(type(value) is list, "report_array")
        return tuple(_unpack(item, get_args(schema)[0]) for item in value)
    if is_dataclass(schema):
        fields(value, [m.name for m in members(schema)], "report_fields", closed=True)
        return schema(**{m.name: _unpack(value[m.name], m.type) for m in members(schema)})
    if issubclass(schema, Enum):
        require(type(value) is str and value in {e.value for e in schema}, "report_enum")
        return schema(value)
    if schema is float:
        require(number(value), "report_duration")
    else:
        require(type(value) is schema, "report_type")
    return value


def as_report(document):
    return _unpack(document, InvestigationReport)


def _hypotheses(report, evidence):
    """A appends revisions in order, and carries old references forward."""
    latest = {}
    for h in report.hypotheses:
        old = latest.get(h.id)
        require(matches(h.id, r"[a-z][a-z0-9_]{0,23}") and h.text.strip() and h.reason.strip()
                and all(safe(t, 240) for t in (h.text, h.reason, *h.questions)), "hypothesis_text")
        refs = h.supporting + h.contradicting
        require(len(set(refs)) == len(refs) and set(refs) <= evidence.keys(), "hypothesis_refs")
        if old is None:
            require(h.status == "open", "initial_hypothesis")
        else:
            require(old.status != "rejected" and (
                h.status != "open" or (old.status == "open" and h.text == old.text)
            ), "hypothesis_transition")
            for name in ("supporting", "contradicting"):
                before = getattr(old, name)
                require(getattr(h, name)[:len(before)] == before, "dropped_references")
        require(h.status != "rejected" or h.contradicting, "unexplained_rejection")
        latest[h.id] = h
    return latest


def _source(e, action, args):
    require(e.source_type == SOURCES.get(action.tool) and e.tool == action.tool
            and e.invocation_id == action.invocation_id and e.summary == action.summary
            and hexstr(e.fingerprint) and len(e.excerpt) <= (4000 if e.source_type == "test" else 512), "source_binding")
    if e.source_type in ("file", "match", "listing"):
        require(valid_path(e.path), "unsafe_source_path")
    else:
        require(e.path is None, "unexpected_path")
    if e.source_type in ("file", "match"):
        require(integer(e.start_line, 1) and integer(e.end_line, e.start_line)
                and e.end_line < e.start_line + 100, "source_lines")
        if e.source_type == "file":
            require(e.path == args.get("path") and integer(args.get("start_line"), 1)
                    and integer(args.get("end_line"), 1)
                    and args["start_line"] <= e.start_line <= e.end_line <= args["end_line"]
                    and args["end_line"] - args["start_line"] < 100, "read_range")
    else:
        require(e.start_line is e.end_line is None, "unexpected_lines")
    if e.source_type != "test":
        require(e.test_run_id is None, "unexpected_test_run")
        if e.source_type != "catalog":
            require(e.test_id is None, "unexpected_test_id")


def _fingerprint(e, item):
    expected = a_digest([e.repository, e.commit_id, e.tool, a_digest(item), e.test_run_id])
    require(expected == e.fingerprint, "source_fingerprint")


def _test(e, action, args, citation, row):
    t = citation
    require(t.evidence_id == e.evidence_id and t.invocation_id == action.invocation_id
            and args == {"test_id": t.test_id} and t.test_id == e.test_id == row["test_id"]
            and integer(row["test_result_index"])
            and t.result_index == action.test_result_index == row["test_result_index"]
            and e.test_run_id == (action.invocation_id if t.started else None), "test_index")
    require(integer(t.duration_ms) and (integer(t.tests_run) or t.tests_run is None) and identifier(t.test_id)
            and t.summary.strip() and safe(t.summary, 300), "test_citation")
    expected = {k: v for k, v in asdict(t).items() if k in (
        "test_id", "execution_status", "test_outcome", "started", "exit_code",
        "tests_run", "duration_ms")}
    # A's digest preserves normalized tool row insertion order.
    expected = {"source_type": "test", **expected}
    expected["text"] = t.summary
    require(same(decode(e.excerpt), expected)
            and e.summary == f"{t.execution_status.value} / {t.test_outcome.value}",
            "test_tool_projection")
    if t.started is None:
        require(t.execution_status == "error" and t.tests_run is None and t.exit_code is None
                and t.test_outcome == "inconclusive", "unknown_start")
    elif not t.started:
        require(t.exit_code is None and t.tests_run == 0 and t.test_outcome == "inconclusive",
                "not_started_result")
    if t.execution_status == "completed":
        require(t.started and integer(t.tests_run) and t.exit_code is not None, "completed_result")
    if t.execution_status == "rejected":
        require(not t.started and t.test_outcome == "inconclusive", "rejected_result")
    if t.test_outcome == "passed":
        require(t.execution_status == "completed" and t.tests_run > 0 and t.exit_code == 0,
                "pass_without_success")
    if t.test_outcome == "failed":
        require(t.started and (t.tests_run is None or t.tests_run > 0) and (
            t.execution_status != "completed" or t.exit_code != 0), "failure_without_assertion")
    return expected


def check_report(bundle, case, target):
    r = as_report(bundle.report)
    run = bundle.run
    require(r.version == 1 and all(getattr(r, k) == run[k] for k in (
        "task_id", "repository", "issue_number", "commit_id")), "report_identity")
    expected_issue = understand(IssueInfo(repository_full_name=r.repository,
                                         issue_number=r.issue_number, **issue(case),
                                         html_url=target["issue_url"]))
    require(r.issue == expected_issue, "issue_projection")
    require(r.state in ("completed", "stopped", "failed") and r.reason == run["stop_reason"]
            and r.state == run["status"] and r.sufficient == (r.state == "completed")
            and (r.state == "failed") == (r.reason == "unrecoverable_error")
            and r.sufficient == (r.reason == "sufficient_evidence"), "stop_mismatch")
    require(all(integer(x) for x in (r.elapsed_ms, r.model_calls, r.tool_calls, r.consumed_runs))
            and r.tool_calls == len(r.actions) and same(asdict(r.config), run["budget"]),
            "report_usage")
    require(len(bundle.markdown) <= 256000 and len(r.timeline) <= 128
            and len(r.actions) <= 128 and len(r.evidence) <= 1024, "report_size")
    accepted = sum(t.action == "evaluate" and t.outcome == "accepted" for t in r.timeline)
    require(accepted <= len(r.hypotheses) <= 4 * accepted, "evaluation_inventory")
    require([t.invocation_id for t in r.timeline if t.invocation_id] ==
            [h.invocation_id for h in r.actions if h.status != "cancelled"], "timeline")
    # A #11 records the offered tool name for each successful call. Checking
    # just the invocation ID would allow a different action to stand in for it.
    events = {t.invocation_id: t for t in r.timeline if t.invocation_id}
    require(all(events[a.invocation_id].action == a.tool
                and events[a.invocation_id].outcome == a.summary
                for a in r.actions if a.status == "ok"), "turn_tool_mismatch")
    require(r.initial_plan == next((t.plan for t in r.timeline if t.plan), None), "initial_plan")
    ev = {e.evidence_id: e for e in r.evidence}
    rows = {row["evidence_id"]: row for row in bundle.rows}
    require(len(ev) == len(r.evidence) and ev.keys() == rows.keys()
            and [k for a in r.actions for k in a.evidence_ids] == list(ev), "evidence_inventory")
    prefix = a_digest([r.task_id, r.repository, r.commit_id])[:16]
    tests = {t.invocation_id: t for t in r.tests}
    require(len(tests) == len(r.tests) and list(tests) == [
        a.invocation_id for a in r.actions if a.status == "ok" and a.tool == "run_registered_test"
    ] and [t.result_index for t in r.tests] == list(range(len(tests))), "test_inventory")
    observations, findings = [], []
    for n, a in enumerate(r.actions, 1):
        require(a.task_id == r.task_id and a.commit_id == r.commit_id
                and a.invocation_id == f"{prefix}-{n}" and not a.rows and not a.fingerprints
                and integer(a.duration_ms) and len(a.arguments_json.encode()) <= 2048
                and len(a.summary) <= 300, "invocation_binding")
        require(a.tool in SOURCES or (a.tool == "unknown" and a.status != "ok"), "unknown_tool")
        args = decode(a.arguments_json)
        require(type(args) is dict and (a.status == "ok" or not a.evidence_ids), "action_shape")
        if "position" in args:
            require(a.tool in ("search_code", "list_repository_files")
                    and args["position"] == "[withheld]", "tool_arguments")
        if a.status == "ok":
            allowed = {"read_file": {"path", "start_line", "end_line"},
                       "search_code": {"query", "limit", "position"},
                       "list_repository_files": {"path", "limit", "position"},
                       "run_registered_test": {"test_id"}}
            require(args.keys() <= allowed.get(a.tool, set())
                    and integer(args.get("limit", 10), 1)
                    and args.get("limit", 10) <= 20, "tool_arguments")
            if a.tool == "search_code":
                require(type(args.get("query")) is str and 1 <= len(args["query"]) <= 160,
                        "search_arguments")
        if a.invocation_id in tests:
            require(len(a.evidence_ids) == 1, "test_evidence_count")
        else:
            require(a.test_result_index is None, "unexpected_test_index")
        for i, key in enumerate(a.evidence_ids):
            e, row = ev[key], rows[key]
            require(key == f"{a.invocation_id}.{i}" and e.repository == r.repository
                    and e.task_id == r.task_id and e.commit_id == r.commit_id, "evidence_key")
            require(row.get("test_run_id", e.test_run_id) == e.test_run_id, "test_run_identity")
            _source(e, a, args)
            require(row["invocation_id"] == a.invocation_id and row["source_type"] == e.source_type
                    and all(same(row.get(f), getattr(e, f)) for f in ("path", "start_line", "end_line"))
                    and (not a.truncated or row["truncated"]), "source_coordinates")
            item = {}
            if e.source_type == "test":
                item = _test(e, a, args, tests[a.invocation_id], row)
                _fingerprint(e, item)
            elif not a.truncated and not e.excerpt.endswith("[truncated]"):
                if e.source_type in ("file", "match"):
                    _fingerprint(e, dict(source_type=e.source_type, path=e.path,
                                         start_line=e.start_line, end_line=e.end_line, text=e.excerpt))
                elif e.source_type == "catalog":
                    _fingerprint(e, dict(source_type="catalog", test_id=e.test_id,
                                         description=e.excerpt))
                else:
                    _fingerprint(e, decode(e.excerpt))
            fact = sanitize(observed_fact(e, item))
            observations.append((fact, (key,)))
            if item.get("execution_status") == "completed":
                findings.append((fact, (key,)))
    require(observations == [(o.text, o.evidence_ids) for o in r.observations]
            and findings == [(f.text, f.evidence_ids) for f in r.findings], "auto_facts")
    latest = _hypotheses(r, ev)
    if r.sufficient:
        require(any(ev[k].source_type == "file" for h in latest.values()
                    if h.status != "rejected" and not h.contradicting for k in h.supporting),
                "insufficient_support")
    require(bundle.markdown.replace("\r\n", "\n") == _markdown(r), "markdown_projection")
    return r
