"""Correlate the sealed A trace with observations on the caller's own boundaries."""

from __future__ import annotations

from dataclasses import asdict

from agent.context import InvestigationContext, project_source, digest, encode, sanitize
from agent.tools import ToolResult

from .observer import TEST, usage_reason
from .safety import decode, encode as canonical, public, require, same, sha, signals

READS = {"read_file": "file", "list_repository_files": "listing", "search_code": "match"}


def request_level(call):
    return ("sdk_input" if call.get("sdk_entered") is True and call.get("sdk_calls") == 1
            and call.get("sdk_input_matches") is True and call.get("sdk_input_sha256")
            and call["sdk_input_sha256"] == call.get("adapter_input_sha256") else "adapter_input")


def request_projection(e, request, detail=None, *, tool_has_text=False, records=None):
    """Compare one same-source row. Presence in an Issue or history is irrelevant."""
    view = dict(request_index=request["request_index"], level=request_level(request),
                sdk_entered=request["sdk_entered"], visibility="unobserved",
                retained_chars=None, ids=[], http_status=None, detail=None,
                status_retained=None, count_retained=None, source_matches=None,
                history_id=None)
    if request["rows"] is None or not request["adapter_entered"]:
        return view
    key = e.evidence_id
    view["history_id"] = key in request.get("history_ids", ())
    src = request["rows"].get(key)
    if src is None:
        view.update(visibility="missing", retained_chars=0)
        return view
    rep = (records or {}).get(src["ids"][0], e)
    expected = {k: v for k, v in asdict(rep).items() if v is not None and k not in {
        "task_id", "repository", "commit_id", "fingerprint", "evidence_id", "invocation_id", "excerpt"
    }}
    actual = {k: v for k, v in src.items() if k not in ("ids", "excerpt")}
    text = src.get("excerpt", "")
    merged = src["ids"][0] != key
    if merged and records is None:
        # A caller with just one historic row cannot verify the latest summary.
        actual.pop("summary", None)
        expected.pop("summary", None)
    old = e.excerpt[:501] if e.excerpt.endswith("[truncated]") and merged and text != e.excerpt else e.excerpt
    overlap = min(len(text), len(old))
    ok = (key in src["ids"] and same(actual, expected) and type(text) is str
          and text[:overlap] == old[:overlap]
          and (records is None and (merged or not text) or text in (rep.excerpt, rep.excerpt[:64]))
          and (records is None or all(x in records and records[x].fingerprint == e.fingerprint and records[x].excerpt == e.excerpt
                                      for x in src["ids"])))
    view.update(representative=src["ids"][0], displayed_chars=len(text),
                displayed_sha256=sha(canonical(text)))
    text = text[:overlap]
    view.update(ids=src["ids"], source_matches=ok)
    if not ok:
        view.update(visibility="mismatch")
        return view
    visibility = "retained" if text and text == e.excerpt else ("partial" if text else "id_only")
    view.update(visibility=visibility, retained_chars=len(text),
                http_status=signals(text) if e.source_type in {"file", "match"} else [])
    if e.source_type == "test":
        view["status_retained"] = src.get("summary") == e.summary
        # Without a text field the excerpt is A's JSON projection. A digit
        # sequence in an ID, count or duration is never a diagnostic message.
        if not tool_has_text:
            view["detail"] = "missing"
            if visibility == "retained":
                view["count_retained"] = "tests_run" in decode(text)
        else:
            diagnostic = decode(text)["text"] if visibility == "retained" else ""
            view.update(http_status=signals(diagnostic), detail=(
                "full" if diagnostic and diagnostic == detail else "partial" if diagnostic else "missing"),
                count_retained=True if visibility == "retained" else None)
    return view


def _read_origin(event, row, index, read):
    if read is None or read["page"] is None or read["tool"] != event.tool:
        return {"matches": False}
    page = read["page"]
    if index >= len(page.items):
        return {"matches": False}
    src = page.items[index]
    expected = {"source_type": READS[event.tool], "path": src.path}
    if event.tool != "list_repository_files":
        expected.update(start_line=src.start_line, end_line=src.end_line, text=project_source(src.text))
    fingerprint_ok = digest(expected) == event.fingerprints[index]
    text = expected.get("text", "")
    shortened = text != row.get("text", "")
    if shortened and event.truncated and text.startswith(row.get("text", "")):
        expected["text"] = row["text"]
    return dict(page_index=index, source_sha256=event.fingerprints[index],
                matches=fingerprint_ok and same(row, expected), text_shortened=shortened,
                page_truncated=page.truncated, original_chars=len(text),
                raw_chars=len(src.text), sanitized=src.text != text,
                tool_chars=len(row.get("text", "")), tool_http_status=signals(row.get("text", "")),
                original_http_status=signals(text), raw_http_status=signals(src.text))


def _test_origin(event, row, observed, task):
    i = event.test_result_index
    if (not observed or type(i) is not int or not 0 <= i < len(task.test_results)
            or observed["test_result_index"] != i or not observed["saved"]):
        return {"matches": False}, None
    result = task.test_results[i]
    from agent.context import test_row
    expected, clipped = test_row(result)
    detail = sanitize(result.rejection_reason or result.summary)
    text = row.get("text")
    ok = same(row, expected) and event.fingerprints == (digest(expected),) and event.truncated is clipped
    return dict(matches=ok, b_result=observed["b_result"], saved=observed["saved"],
                dispatched=observed["dispatched"], execution_id=observed.get("execution_id"),
                tool_has_text=text is not None, tool_http_status=signals(text or "")), detail


def action_view(event, request_index):
    response = ToolResult(event.tool, event.invocation_id, event.commit_id,
                          tuple(decode(r) for r in event.rows), event.summary, event.evidence_ids,
                          event.truncated, None if event.status == "ok" else event.status)
    args = decode(event.arguments_json)
    public(args)
    require("query" not in args or args["query"] == "[withheld]", "unredacted_query")
    return dict(invocation_id=event.invocation_id, request_index=request_index, arguments=args,
                tool=event.tool, status=event.status, duration_ms=event.duration_ms,
                truncated=event.truncated, evidence_ids=list(event.evidence_ids),
                timeout_seconds=event.timeout_seconds, usable_seconds=event.usable_seconds,
                test_result_index=event.test_result_index, output_chars=len(encode(asdict(response))))


def _link_tests(tests, receipts):
    for test in tests:
        matching = [s for s in receipts if s["operation"] == "RUN_TESTS"
                    and s["request_index"] == test["request_index"] and s["test_id"] == test["test_id"]]
        if len(matching) == 1 and test["dispatched"]:
            test["execution_id"] = matching[0].get("execution_id")


def audit_snapshot(calls, reads, tests, receipts):
    """Never persist messages, original pages, model text, private arguments or logs."""
    _link_tests(tests, receipts)
    requests = [{k: v for k, v in call.items() if k not in ("rows", "decision")} for call in calls]
    for row, call in zip(requests, calls, strict=True):
        d = call["decision"] or {}
        row.update(action=d.get("action"), input_bytes=d.get("input_bytes"),
                   proposed_stop=d.get("sufficient"), explicit_ref_count=len(d.get("refs", [])),
                   hypothesis_updates=d.get("updates", []), usage_reason=usage_reason(row))
    return dict(requests=requests, actions=[], tests=tests, sandbox=receipts,
                reads=[{k: v for k, v in r.items() if k != "page"} for r in reads])


def correlate(run_id, task, result, calls, reads, audit, report):
    """This routine is purely retrospective. It never touches the workspace."""
    loop = result.loop
    ctx = InvestigationContext.restore(task, loop.trace)
    require(loop.task_id == task.task_id and tuple(ctx.evidence) == loop.evidence_ids,
            "trace_identity")
    # Compare the A result *before* automatic report additions, including
    # plan changes and unanswered questions, without another text export.
    limitations = list(result.limitations)
    if any(e.source_type == "listing" for e in ctx.evidence.values()):
        limitations.append("Listings identify paths only. Line locations unavailable.")
    source_fields = dict(issue=asdict(result.issue), questions=loop.trace.questions,
                         final_plan=asdict(loop.trace.plan) if loop.trace.plan else None,
                         timeline=[asdict(t) for t in loop.turns],
                         hypotheses=[asdict(h) for h in loop.trace.hypotheses],
                         limitations=list(dict.fromkeys(limitations)), budget_exhausted=loop.budget_exhausted)
    audit["report_source_sha256"] = {k: sha(canonical(v)) for k, v in source_fields.items()}
    by_invocation = {t.invocation_id: i for i, t in enumerate(loop.turns, 1) if t.invocation_id}
    by_read = {r["request_index"]: r for r in reads}
    by_test = {t["request_index"]: t for t in audit["tests"]}
    citations = {t.evidence_id: t for t in report.tests} if report else {}
    rows = []
    for call in audit["requests"]:
        i = call["request_index"]
        if i <= len(loop.turns):
            turn = loop.turns[i - 1]
            call.update(turn_action=turn.action, turn_outcome=turn.outcome, invocation_id=turn.invocation_id)
    for h in loop.trace.history:
        index = by_invocation.get(h.invocation_id)
        action = action_view(h, index)
        action["evidence_sha256"] = [sha(canonical(asdict(ctx.evidence[k]))) for k in h.evidence_ids]
        audit["actions"].append(action)
        read = by_read.get(index)
        test = by_test.get(index)
        if h.tool in READS and read and read["count"] is not None:
            # "9" is the next unprojected position on this page, not a cursor.
            retained = len(h.rows)
            action.update(returned_count=read["count"], retained_count=retained,
                          page_truncated=read["truncated"], next_unprojected=(
                              retained + 1 if retained < read["count"] else None),
                          more_pages=read.get("more_pages"), scan_complete=(read["scanned"]==read["total"] if "scanned" in read else None))
        if h.tool == TEST and test:
            test["invocation_id"] = h.invocation_id
        for j, (key, raw) in enumerate(zip(h.evidence_ids, h.rows, strict=True)):
            e, item = ctx.evidence[key], decode(raw)
            public(item)
            detail = None
            if h.tool in READS:
                origin = _read_origin(h, item, j, read)
            elif h.tool == TEST:
                origin, detail = _test_origin(h, item, test, task)
            elif h.tool == "get_test_catalog":
                entry = next((x for x in task.catalog if x.test_id == e.test_id), None)
                origin = dict(matches=bool(entry and sanitize(entry.description).startswith(
                    item["description"]) and h.fingerprints[j] == digest(dict(
                        source_type="catalog", test_id=e.test_id, description=sanitize(entry.description)))))
            else:
                origin = dict(matches=item.get("repository") == e.repository
                              and item.get("commit") == e.commit_id
                              and item.get("default_branch") == sanitize(task.workspace.resolved_default_branch)
                              and h.fingerprints[j] == digest(item))
            following = [c for c in calls if index and c["request_index"] > index]
            views = [request_projection(e, c, detail, tool_has_text=origin.get("tool_has_text", False), records=ctx.evidence)
                     for c in following]
            explicit = []
            for c in following:
                k = c["request_index"]
                if k > len(loop.turns):
                    continue
                turn = loop.turns[k - 1]
                if turn.action != "evaluate" or turn.outcome != "accepted":
                    continue
                for ref in (c["decision"] or {}).get("refs", []):
                    if ref["evidence_id"] == key:
                        explicit.append(dict(request_index=k, **ref))
            for ref in explicit:
                ref["first_request"] = min(r["request_index"] for r in explicit
                    if (r["hypothesis_id"], r["kind"]) == (ref["hypothesis_id"], ref["kind"]))
            citation = citations.get(key)
            projected = None if not report else dict(
                observation=any(key in o.evidence_ids for o in report.observations),
                finding=any(key in f.evidence_ids for f in report.findings),
                summary_from_result=citation is not None,
                http_status=signals(citation.summary) if citation else None)
            visibility = "no_followup" if index and not views else (
                "unobserved" if index is None else "per_request")
            projected_chars = len(raw) if h.tool == TEST else len(item.get("text", item.get("description", raw)))
            clipped = h.tool != TEST and projected_chars > 512
            rows.append(dict(schema_version=1, run_id=run_id, **asdict(e), request_index=index,
                             test_result_index=h.test_result_index,
                             truncated=h.truncated or clipped, tool_excerpt_chars=projected_chars,
                             projection_clipped=clipped, origin=origin,
                             requests=views, visibility=visibility, explicit_refs=explicit,
                             report_projection=projected))
    public(rows)
    return rows
