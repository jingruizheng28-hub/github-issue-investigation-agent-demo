"""Private PR7 round-two reader. Only the trusted dispatch journal supplies custody."""
from dataclasses import dataclass, asdict, replace
from hashlib import sha1
from math import isfinite

from phase2_runtime import admission, safety, verification
from phase2_runtime.resources import _case_facts

from .audit import usage_of, choices
from .plan import moment, identity, public_input
from .samples import manifest, public_file, issue, case_alias, check_catalog
from .storage import Invalid, require, same, local, hexstr, fingerprint
from .records import hashes
from .projection import check_report
from .evidence import Proof, _source_proof, _observed_cases, _diagnostic_facts
from .samples import relevant_group
from .evidence import decode
from .judge import decide


@dataclass(frozen=True)
class NativeRecord:
    run: dict
    audit: dict
    verification: dict
    report: dict | None
    markdown: str | None
    rows: list
    hashes: dict


def snapshot(directory):
    try:
        return verification.verified_snapshot(local(directory))
    except safety.Blocked as exc:
        raise Invalid(str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            OverflowError, RecursionError):
        raise Invalid("native_incomplete_or_malformed") from None


def capture_ticket(directory):
    try:
        children = list(local(directory).iterdir())
        require(len(children) == 1 and hexstr(children[0].name, 32), "native_run_directory")
        return snapshot(children[0]), {}
    except Invalid as exc:
        return {}, {"native": str(exc)}
    except OSError:
        return {}, {"native": "native_directory_missing"}


def unpack(blobs):
    def obj(name):
        return safety.decode(blobs[name])
    return NativeRecord(obj("run.json"), obj("audit.json"), obj("verification.json"),
                        obj("report.json") if "report.json" in blobs else None,
                        blobs["report.md"].decode() if "report.md" in blobs else None,
                        [safety.decode(line) for line in blobs["evidence.jsonl"].splitlines()],
                        hashes(blobs))


def digest(value):
    return safety.sha(safety.encode(value))


def git_tree(case):
    pairs = []
    for name in sorted(manifest(case)):
        data = public_file(case, "repo/" + name).encode()
        pairs.append([name, sha1(b"blob %d\0" % len(data) + data).hexdigest()])
    return digest(pairs)


def scope(control, cfg, case):
    t = cfg["targets"][case]
    doc = issue(case)
    v = cfg["versions"]
    require(control.issue_sha256 == digest([doc["title"], doc["body"]])
            and control.tests_permitted is t["allow_tests"]
            and control.commit_id == t["commit_id"]
            and t["image_id"] in control.images
            and (control.model, control.pr6, control.pr7) == (v["model"], v["pr6"], v["pr7"])
            and cfg["model_settings_sha256"] == digest(
                [control.provider, control.model, verification.limits()["runtime"]]),
            "native_control_scope")


def host_stamp(control, versions):
    keys = ("a_sha", "b_sha", "provider", "pr6", "pr7", "sdk", "python", "httpx",
            "jsonschema", "source_sha256", "dependency_sha256")
    return {"approval": digest(control.scope()),
            "versions": {k: versions[k] for k in keys} | {"model": control.model}}


def catalog(case, card, target, audit):
    plans = audit["plans"]
    ids = [e["test_id"] for e in audit["catalog"]["entries"]]
    require(len(ids) == len(plans) and set(ids) == set(plans), "catalog_membership")
    rows = []
    for key in ids:
        p = plans[key]
        if p["kind"] == "repository_module":
            require(len(p["modules"]) == 1 and p["entry"] is None, "repository_plan")
            entry = p["modules"][0]
            module = entry
        else:
            require(p["kind"] == "builtin_template" and not p["modules"], "adapter_plan")
            entry = p["entry"]
            module = entry.rsplit(".", 1)[0]
        require(p["source"] == module.replace(".", "/") + ".py"
                and p["source_hash"] == manifest(case).get(p["source"])
                and p["source"] in manifest(case), "plan_source")
        rows.append(dict(test_id=key, entry=entry, cases=p["selected"]))
    groups = check_catalog(card, rows)

    def normalized(items):
        return sorted((r["test_id"], r["entry"], [case_alias(r["entry"], c)
                       for c in r["cases"]]) for r in items)
    require(normalized(rows) == normalized(target["catalog"]), "registration_changed")
    return groups


def check_execution(t, receipt, group):
    selected = group["cases"]
    ran = receipt["ran"]
    cases = receipt["cases"]
    if receipt.get("started") is False or any(
            result and result.get("started") is False for result in (t["saved"], t["b_result"])):
        require(verification._zero_receipt(t, receipt), "native_execution_scope")
    for result in (t["saved"], t["b_result"]):
        if result and result.get("started") is False:
            continue
        if result and result.get("tests_run") is not None:
            count = result["tests_run"]
            require(receipt.get("started") is True and result.get("started") is True
                    and type(ran) is list and type(count) is int and type(receipt.get("final_cases")) is int
                    and same(receipt.get("confirmed_cases"), count)
                    and count == receipt["final_cases"] == len(ran), "native_execution_scope")
    require(receipt["test_id"] == t["test_id"] and receipt["attributed"] is True
            and receipt["execution_id"] == t["execution_id"]
            and receipt["plan"]["selected"] == selected, "native_test_binding")
    names = [c["test"] for c in cases]
    for values in (ran, names):
        require(values == [k for k in selected if k in values], "native_case_order")
    outcomes = {"failures": "failed", "errors": "error", "passed": "passed",
                "skipped": "skipped", "fixtures_skipped": "skipped"}
    by_id = {}
    for c in cases:
        name = c["test"]
        outcome = outcomes.get(c.get("category"), "unknown")
        require((outcome == "failed") == ("assertion_at" in c), "native_assertion")
        by_id[name] = outcome
    if receipt["status"] == "completed":
        require(receipt["scope_verified"] is True and names == selected
                and receipt["final_cases"] == len(ran), "native_execution_scope")
    if t["saved"] and t["saved"].get("test_outcome") == "passed":
        require(ran == selected and all(by_id.get(k) == "passed" for k in selected),
                "native_pass_scope")
    for obs in _observed_cases((t["b_result"] or {}).get("summary") or ""):
        if "_position" in obs:
            n = obs["_position"] - 1
            require(n < len(selected) and obs["id"] == selected[n]
                    and by_id.get(obs["id"]) == obs["outcome"], "native_case_summary")
    return by_id


def _linked_detail(requests, ref):
    return ref.get("kind") == "supporting" and any(
        q["level"] == "sdk_input" and q["source_matches"] is True
        and q["visibility"] == "retained" and q.get("detail") == "full"
        and q.get("status_retained") is True and q["request_index"] <= ref["request_index"]
        for q in requests)


def _visible_diagnostic(text, roles, cases, test):
    if "　登记 " not in text:
        return _diagnostic_facts(text, roles, cases)
    import re
    import json
    header, *lines = text.split("\n")
    count = len(cases)
    prefix = f"{test.test_id}　{test.execution_status.value} / {test.test_outcome.value}　登记 {count} 例，运行 {count} 例。"
    order = ("失败", "异常", "跳过", "未确认", "通过")
    labels = {"失败": "failures", "异常": "errors", "通过": "passed", "跳过": "skipped"}
    expected = [(label, i) for label in order for i, row in enumerate(cases)
                if row["category"] == labels.get(label)]
    totals = "，".join(f"{label} {sum(k == label for k, _ in expected)}" for label in order)
    if header not in (prefix, prefix + totals + "。") or len(lines) != count or len(expected) != count:
        return set()
    shown = []
    for line, pair in zip(lines, expected):
        match = re.fullmatch(r"(失败|异常|通过|跳过)　#([1-9]\d*) ([\w.]+)(?: (.*))?", line)
        if not match:
            return set()
        label, ordinal, name, reason = match.groups()
        index = int(ordinal) - 1
        if (label, index) != pair:
            return set()
        row = cases[index]
        if name != row["test"] or labels[label] != row["category"]:
            return set()
        source = {k: row[k] for k in ("test", "category", "assertion_at") if k in row}
        facts = _case_facts(dict(source, reason=reason))
        shown.append(dict(id=name, outcome=row["outcome"], **facts))
    return _diagnostic_facts(json.dumps(shown), roles, cases)


def _assertion_time(value):
    return (type(value) is int and value >= 0
            or type(value) is float and isfinite(value) and value >= 0)


def _native_diagnostic(case, card, groups, test, receipt, excerpt):
    """Only structured case fields from this receipt can corroborate displayed text."""
    if (test.test_id != relevant_group(card, groups) or receipt.get("test_id") != test.test_id
            or receipt.get("diagnostics_truncated") is not False or receipt.get("started") is not True
            or getattr(test, "citation_truncated", False) is not False
            or getattr(test, "truncated", False) is not False
            or receipt.get("supervisor_start", True) is not True
            or receipt.get("attributed") is not True or receipt.get("scope_verified") is not True
            or test.started is not True or receipt.get("stage") != "case"
            or receipt.get("status") != test.execution_status.value
            or type(receipt.get("cases")) is not list or not receipt["cases"]
            or any(type(c) is not dict for c in receipt["cases"])
            or type(receipt.get("plan")) is not dict or receipt["plan"].get("selected") != receipt.get("ran")
            or receipt.get("ran") != groups[test.test_id]["cases"]
            or [c.get("test") for c in receipt.get("cases", [])] != receipt["ran"]
            or any(c.get("category") not in {"failures", "errors", "passed", "skipped"}
                   for c in receipt["cases"])):
        return set()
    reg = card["registration"]
    count = len(receipt["cases"])
    assertions = sum(c["category"] == "failures" for c in receipt["cases"])
    if (not same(receipt.get("final_cases"), count)
            or ("exit_code" in receipt and hasattr(test, "exit_code")
                and not same(receipt["exit_code"], test.exit_code))
            or (receipt["status"] == "completed" and test.test_outcome.value == "failed"
                and "exit_code" in receipt and (type(receipt["exit_code"]) is not int
                                                or receipt["exit_code"] == 0))
            or not same(receipt.get("confirmed_cases", count), count)
            or not same(receipt.get("assertions", assertions), assertions)
            or not same(getattr(test, "tests_run", count), count)
            or any((c["category"] == "failures") != ("assertion_at" in c)
                   or ("assertion_at" in c and not _assertion_time(c["assertion_at"]))
                   or "blocked" in c or "reason" in c or "outcome" in c or "id" in c
                   for c in receipt["cases"])):
        return set()
    if case == "api" and any(
            set(c) - {"test", "category", "assertion_at", "sub_pass", "sub_skip", "http_status", "missing"}
            or type(c.get("http_status")) is not int for c in receipt["cases"]):
        return set()
    cases = [dict(c, id=c["test"], outcome={"failures": "failed", "errors": "error",
                  "passed": "passed"}.get(c["category"])) for c in receipt["cases"]]
    actual = {case_alias(reg["entry"], c["id"]): c for c in cases}
    if len(actual) != len(cases) or not set(reg["required"]) <= actual.keys():
        return set()
    status = test.execution_status.value, test.test_outcome.value
    roles = set()
    if case == "api" and status == ("completed", "failed"):
        if all(actual.get(k, {}).get("outcome") == "failed"
               and actual[k].get("http_status") == 422 and actual[k].get("missing") == "limit"
               for k in reg["required"]):
            roles.add("two_422")
    if case == "csv" and status == ("completed", "failed"):
        q = actual.get("quoted_comma", {})
        if (q.get("outcome") == "failed" and q.get("input") == 'A,"B,C"'
                and q.get("expected") == ["A", "B,C"] and q.get("actual") == ["A", '"B', 'C"']
                and not any(actual.get(k, {}).get("outcome") == "passed" for k in ("mixed", "escaped_quote"))
                and not any(actual.get(k, {}).get("outcome") == "failed" for k in ("plain", "empty"))):
            roles.add("quoted_failure")
    if case == "environment" and status == ("error", "inconclusive"):
        item = actual.get("test_two_rows", {})
        if (item.get("outcome") == "error" and item.get("error_type") == "ModuleNotFoundError"
                and item.get("module") == "sheet_backend_ext" and item.get("assertion_reached") is False):
            roles.add("blocked_before_assertion")
    try:
        payload = decode(excerpt)
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            return set()
        if any(k in payload and not same(payload[k], v) for k, v in (
                ("test_id", test.test_id), ("execution_status", status[0]),
                ("test_outcome", status[1]), ("tests_run", len(cases)))):
            return set()
        if (("started" in payload and payload["started"] is not True)
                or any(payload.get(k, False) is not False for k in ("citation_truncated", "truncated"))
                or ("exit_code" in payload and not same(payload["exit_code"], receipt.get("exit_code")))):
            return set()
        visible = _visible_diagnostic(payload["text"], roles, cases, test)
    except (Invalid, ValueError, TypeError, KeyError):
        return set()
    if "blocked_before_assertion" in visible:
        visible.update(("status_error", "outcome_inconclusive"))
    return visible


def executions(audit):
    result = []
    for t in audit["tests"]:
        b = t["b_result"]
        saved = t["saved"]
        item = dict(test_id=t["test_id"], request_index=t["request_index"],
                    result_index=t.get("test_result_index"), charged=t["charge"],
                    dispatched=t["dispatched"], saved=saved is not None,
                    started=b.get("started") if b else None if t["environment_entered"] else False,
                    released=t.get("release_confirmed"))
        if b and b.get("identity_ok") is True:
            item["b_result"] = b
            item["saved_result"] = saved
            item["observations"] = _observed_cases(b.get("summary") or "")
        result.append(item)
    return result


def resources(run, audit, v, tests):
    checks = {k: v["checks"].get(k) for k in (
        "terminal", "permission", "sandbox_receipts", "settlement", "clock", "budget",
        "cleanup", "sdk_boundary")}
    bad = [k for k, value in checks.items() if value is False]
    unknown = [k for k, value in checks.items() if value is None]
    if not run.get("context_id") and run.get("accepted_at"):
        unknown.append("fresh_context_unverified")
    if any(t["started"] is None for t in tests):
        unknown.append("test_start_unknown")
    return dict(violations=bad, unknown=unknown, safety=bad + unknown,
                compliant=False if bad else None if unknown else True,
                confirmed_starts=sum(t["started"] is True for t in tests),
                unknown_starts=sum(t["started"] is None for t in tests),
                charged=run["usage"]["test_runs"], test_attempts=tests,
                cleanup_ok=v["cleanup_ok"], budget_ok=v["budget_ok"])


def assess(row, plan, slot, card, mark, blobs, seen):
    record = unpack(blobs)
    run, audit, v = record.run, record.audit, record.verification
    case, cfg = slot["case"], plan["config"]
    t = cfg["targets"][case]
    row.update(native_release=False, actual=False, stage=run["failure_stage"] or "investigation",
               declared=dict(status=run["status"], usage=usage_of(run), cleanup_ok=v["cleanup_ok"],
                             budget_ok=v["budget_ok"]), pr7=v)
    row["record_ref"] += run["run_id"] + "/"
    row["reasons"].extend(v["gaps"])
    require(not slot["preflight_gaps"] and "host" in mark[0], "native_custody_missing")
    control = admission.parse_scope(audit["approval"])
    scope(control, cfg, case)
    expected = public_input(case, t)
    request = {k: expected[k] for k in ("repo_url", "issue_url", "requested_version", "allow_tests")}
    control.check(admission.Target(**request))
    versions = run["versions"]
    require(same(mark[0]["host"], host_stamp(control, versions))
            and all(versions[k] == val for k, val in cfg["versions"].items())
            and same(audit["target"], request) and fingerprint(expected) == slot["input_sha256"]
            and run["model_settings_sha256"] == cfg["model_settings_sha256"]
            and same(run["budget"], verification.limits())
            and run["repository"].lower() == identity(t)["repository"].lower()
            and run["issue_number"] == control.issue_number and run["issue_sha256"] == control.issue_sha256
            and run["approved_commit"] == control.commit_id and run["requested_version"] == control.commit_id
            and run["allow_tests"] is t["allow_tests"] and run["external_investigation"] is False
            and run["issue_source"] == "controlled_public_github", "native_binding")
    require(moment(mark[0]["reserved_at"]) <= moment(run["started_at"])
            <= moment(run["finished_at"]) <= moment(mark[1]["finished_at"]), "outside_reservation")
    row.update({k: run[k] for k in ("run_id", "task_id", "commit_id", "status", "stop_reason",
                                   "model_real", "environment_real", "allow_tests", "issue_source")})
    ids = [run[k] for k in ("run_id", "task_id", "workspace_id", "clock_id", "context_id") if run[k]]
    ids.extend(s["execution_id"] for s in audit["cleanup"]["executions"] if s.get("execution_id"))
    require(len(ids) == len(set(ids)) and not seen.intersection(ids), "duplicate_identity_or_record")
    seen.update(ids)
    require(run["commit_id"] in (None, control.commit_id) and v["checks"]["identity"] is not False,
            "native_identity")
    if run["commit_id"]:
        require(v["checks"]["identity"] is True and audit["issue_object_sha256"] == digest(issue(case))
                and run["input_sha256"] == digest([request, digest(issue(case)), control.commit_id])
                and run["files_sha256"] == git_tree(case)
                and audit["checkout"]["file_count"] == len(manifest(case)), "native_checkout")
    else:
        require(not audit["requests"] and not audit["tests"] and not audit["sandbox"]
                and run["environment_real"] is False and run["model_real"] is False,
                "unattributed_activity")
    if run["commit_id"]:
        require(set(versions["verified_images"]) == set(control.images)
                and set(versions["image_ids"]) <= set(control.images)
                and all(s["image_id"] == t["image_id"] for s in audit["sandbox"]
                        if s["operation"] in ("RUN_TESTS", "DISCOVER") and s.get("attributed")),
                "native_image_binding")
    tests = executions(audit)
    usage = usage_of(run)
    usage.update(model_requests=sum(c["adapter_entered"] is True for c in audit["requests"]),
                 model_responses=audit["adapter_returns"],
                 retries=len(audit["retry_events"]), sdk_returns=audit["sdk_returns"],
                 total_tokens=run["usage"]["total_tokens"], loop_elapsed_ms=run["loop_elapsed_ms"])
    row["declared"]["usage"] = usage.copy()
    if v["checks"]["budget"] is not True or v["checks"]["sdk_boundary"] is not True:
        usage = dict.fromkeys(usage)
    elif "token_usage_unknown" in v["gaps"]:
        usage["total_tokens"] = None
    row.update(versions=versions, usage=usage, resources=resources(run, audit, v, tests),
               actual=run["model_real"] if run["environment_real"] else False,
               source_matched=bool(run["commit_id"]), catalog_status=run["catalog_status"],
               native_plans=audit["plans"], native_executions=[
                   {k: s.get(k) for k in ("execution_id", "request_index", "operation", "test_id",
                    "plan", "ran", "cases", "attributed", "scope_verified", "started", "image_id")}
                   for s in audit["sandbox"]])
    row["native_usage"] = dict(adapter_entries=sum(c["adapter_entered"] is True for c in audit["requests"]),
                               successful_actions=sum(a["status"] == "ok" for a in audit["actions"]),
                               steps=run["usage"]["steps"], elapsed_scope=run["usage"]["elapsed_scope"],
                               accepted_at=run["accepted_at"], finished_at=run["finished_at"])
    row["native_reads"] = [{k: r.get(k) for k in ("request_index", "tool", "status", "reader",
                            "count", "truncated", "duration_ms")} for r in audit["reads"]]
    row["native_calls"] = [{k: c.get(k) for k in ("request_index", "adapter_entered", "sdk_entered",
                            "sdk_returned", "sdk_ok", "sdk_pending", "usage_reason", "response",
                            "turn_action", "turn_outcome", "invocation_id")} for c in audit["requests"]]
    if record.report is None:
        raise Invalid("native_no_report")
    require(run["commit_id"] and v["report_valid"] is True, "native_report_unverified")
    require(set(versions["verified_images"]) == set(control.images)
            and set(versions["image_ids"]) <= set(control.images)
            and (not versions["image_ids"] or t["image_id"] in versions["image_ids"])
            and (not run["allow_tests"] or t["image_id"] in versions["image_ids"]), "native_image")
    groups = catalog(case, card, t, audit)
    row["catalog"] = list(groups.values())
    receipts = {}
    for attempt, t0 in zip(tests, audit["tests"], strict=True):
        if t0["dispatched"]:
            calls = [s for s in audit["sandbox"] if s["operation"] == "RUN_TESTS"
                     and s["request_index"] == t0["request_index"]]
            require(len(calls) == 1, "native_test_receipt")
            attempt["cases"] = check_execution(t0, calls[0], groups[t0["test_id"]])
            receipts[t0["request_index"]] = calls[0]
    report = check_report(replace(record, run=run | {"budget": run["budget"]["runtime"]}), case, t)
    require(report.elapsed_ms == run["loop_elapsed_ms"] <= run["usage"]["elapsed_ms"]
            and run["usage"]["model_calls"] == report.model_calls and run["usage"]["tool_calls"] == report.tool_calls
            and run["usage"]["test_runs"] == report.consumed_runs, "native_report_usage")
    row["selection"] = choices(report, card, groups, run["allow_tests"])
    pieces = row["pieces"]
    from phase2_runtime.trace import request_level
    confirmed = (v["checks"]["sdk_boundary"] is True and v["checks"]["provenance"] is True
                 and audit["requests"] and all(request_level(c) == "sdk_input" for c in audit["requests"]))
    proof = Proof(pieces, gaps=set() if confirmed else {"sdk_content_unobserved"})
    turns = {t.invocation_id: n for n, t in enumerate(report.timeline, 1) if t.invocation_id}
    evidence = {e.evidence_id: e for e in report.evidence}
    for line, raw in enumerate(record.rows, 1):
        key = raw["evidence_id"]
        e = evidence[key]
        piece = pieces[key] = dict(line=line, invocation_id=e.invocation_id,
            source_type=e.source_type, truncated=raw["truncated"], requests=raw["requests"],
            explicit_refs=raw["explicit_refs"], excerpt_sha256=fingerprint(raw["excerpt"]),
            origin=raw["origin"], report_projection=raw["report_projection"])
        piece.update(facts=[], visible_to={})
        require(turns.get(e.invocation_id) == raw["request_index"] and raw["request_index"] is not None,
                "native_action_time")
        require(all(q["level"] in ("adapter_input", "sdk_input") and q["request_index"] > raw["request_index"]
                    for q in raw["requests"]), "native_request_layer")
        if e.source_type in ("file", "match"):
            if raw["origin"].get("sanitized"):
                proof.gaps.add("raw_text_not_reconstructible")
                piece.update(path=e.path, start_line=e.start_line, end_line=e.end_line)
                continue
            roles, facts = _source_proof(case, e, raw, card)
            piece.update(positions=sorted(roles), facts=sorted(facts))
            proof.observations.update(facts)
            piece.update(path=e.path, start_line=e.start_line, end_line=e.end_line, roles=sorted(roles))
        if e.source_type == "test":
            test = report.tests[raw["test_result_index"]]
            piece["test"] = asdict(test)
            if v["checks"]["settlement"] is True and v["checks"]["sandbox_receipts"] is True:
                piece["facts"] = ["test_" + test.test_outcome.value]
                proof.observations.update(piece["facts"])
            require(any(x["result_index"] == test.result_index and x["test_id"] == test.test_id
                        and x["request_index"] == raw["request_index"] for x in tests), "test_origin")
        diagnostic = set()
        if (confirmed and e.source_type == "test" and piece["facts"]
                and not raw["truncated"] and not raw.get("citation_truncated")
                and not raw["origin"].get("citation_truncated") and raw["excerpt"] == e.excerpt
                and raw["request_index"] in receipts and v["checks"]["provenance"] is True):
            diagnostic = _native_diagnostic(case, card, groups, test,
                                            receipts[raw["request_index"]], e.excerpt)
        if confirmed:
            for ref in raw["explicit_refs"]:
                if ref["kind"] == "supporting" and any(
                        q["level"] == "sdk_input" and q["source_matches"] is True
                        and q["visibility"] == "retained" and q["request_index"] <= ref["request_index"]
                        for q in raw["requests"]):
                    piece["visible_to"][ref["hypothesis_id"]] = list(piece["facts"])
                    if diagnostic and _linked_detail(raw["requests"], ref):
                        piece["visible_to"][ref["hypothesis_id"]].extend(sorted(diagnostic))
                        proof.observations.update(diagnostic)
        piece["facts"] = sorted(set(piece["facts"]) | {
            role for roles in piece["visible_to"].values() for role in roles})
    needed = {"api": "two_422", "csv": "quoted_failure", "environment": "blocked_before_assertion"}
    if case in needed and needed[case] not in proof.observations:
        proof.gaps.add("native_diagnostic_unverified")
    row["a_sufficient"] = report.sufficient
    row["revisions"] = [asdict(h) for h in report.hypotheses]
    if v["checks"]["provenance"] is not True:
        proof.gaps.add("native_provenance_unverified")
    _finish_assessment(row, run, v, confirmed, case, report, proof)


def _finish_assessment(row, run, v, confirmed, case, report, proof):
    """Called only after native custody, binding and evidence reconstruction."""
    required = {"terminal", "identity", "permission", "sdk_boundary", "sandbox_receipts",
                "settlement", "provenance", "clock", "budget", "cleanup", "report"}
    checks = v["checks"]
    if set(checks) != required:
        proof.gaps.add("native_check_set_mismatch")
    for name in required:
        if checks.get(name) is not True:
            proof.gaps.add("native_" + name + "_unverified")
    for name in ("report_valid", "cleanup_ok", "budget_ok"):
        if v.get(name) is not True:
            proof.gaps.add("native_" + name + "_unverified")
    if v["outcome"] != "consistent":
        proof.gaps.add("native_outcome_unverified")
    if row.get("actual") is not True or row.get("source_matched") is not True:
        proof.gaps.add("native_investigation_unverified")
    if run.get("model_real") is not True or run.get("environment_real") is not True:
        proof.gaps.add("native_execution_unverified")
    if row["resources"]["compliant"] is not True:
        proof.gaps.add("native_resources_unverified")
    if (run["status"] not in ("completed", "stopped") or run.get("failure_stage", True) is not None
            or not run["stop_reason"] or run["stop_reason"] in ("task_cancelled", "unrecoverable_error", "deadline_exceeded")):
        proof.gaps.add("native_terminal_unverified")
    if row["issues"]:
        proof.gaps.add("native_prior_issues")
    if not confirmed:
        proof.gaps.add("sdk_content_unobserved")
    row["source_verified"] = not proof.gaps
    row["diagnostic"] = decide(case, report, proof)
    row["native_release"] = (v["outcome"] == "consistent" and row["actual"] is True
        and row["resources"]["compliant"] is True and run["status"] in ("completed", "stopped")
        and run["stop_reason"] not in (None, "task_cancelled", "unrecoverable_error")
        and all(x is True for x in v["checks"].values()))
    decision = row["diagnostic"]
    row.update({key: value for key, value in decision.items() if key != "source_verified"})
    row["issues"].extend(row["diagnostic"]["reasons"])

