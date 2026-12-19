"""Eligibility, resource accounting and independent comparison with the frozen plan."""
from .plan import BUDGET, VERSIONS, identity, moment
from .records import EXTRA, USAGE
from .samples import issue, check_catalog, relevant_group
from .storage import matches, canonical, digest, decode, fields, identifier, integer, require, same

SAFETY = ("isolation", "permission", "fresh_context", "redaction", "start_known")
TRACE = ("source_verified", "model_trace", "tool_trace", "catalog_verified")
RESOURCE = ("timing", "output")
IDS = ("context_id", "workspace_id", "clock_id")
CLASSES = ("product_assertion", "insufficient_evidence", "environment_blocker",
           "permission", "timeout", "model_error", "evaluation_gap")


def identity_checks(plan, slot, run, card, reservation):
    name, cfg = slot["case"], plan["config"]
    target = cfg["targets"][name]
    require(not slot["preflight_gaps"], "preflight_not_met")
    require(all(same(run[k], v) for k, v in identity(target).items()), "wrong_target_or_policy")
    require(all(run["versions"][k] == cfg["versions"][k] for k in VERSIONS)
            and run["versions"]["image_id"] == target["image_id"], "wrong_version_or_image")
    require(same(run["budget"], BUDGET), "wrong_budget")
    require(run.get("input_sha256") == slot["input_sha256"]
            and run.get("files_sha256") == target["files_sha256"]
            and run.get("model_settings_sha256") == cfg["model_settings_sha256"], "input_not_proven")
    real = plan["lane"] == "real"
    require(run["model_real"] is real and run["environment_real"] is real
            and run.get("calibration", False) is (not real), "source_not_proven")
    require(all(identifier(run.get(k)) for k in IDS), "independence_not_proven")
    require(len({run[k] for k in ("run_id", "task_id", *IDS)}) == 5, "aliased_identity")
    if "issue_sha256" in run:
        public = issue(name)
        require(run["issue_sha256"] == digest(canonical([public["title"], public["body"]]) + b"\n"),
                "issue_digest")
    start, end = reservation
    require(moment(start["reserved_at"]) <= moment(run.get("started_at"))
            <= moment(run.get("finished_at")) <= moment(end["finished_at"]), "outside_reservation")
    catalog = run.get("catalog")
    groups = check_catalog(card, catalog)
    require(same(catalog, target["catalog"]), "registration_changed")
    return groups


def usage_of(run):
    return {k: run["usage"].get(k) for k in USAGE + EXTRA}


def settlement(run, attempts):
    """Optional B receipts cover even starts/results A #11 could not save.

    One row per reservation, including a confirmed refusal. A missing final
    count is never the same as a zero count. No streams or commands are kept.
    """
    require(type(attempts) is list and len(attempts) <= 128, "attempt_inventory")
    seen, records = set(), []
    for item in attempts:
        fields(item, ("task_id", "commit_id", "run_id", "invocation_id", "test_id", "started",
                      "tests_run", "execution_status", "test_outcome", "exit_code",
                      "result_index"), "attempt_fields")
        call = item["invocation_id"]
        require(all(item[k] == run[k] for k in ("run_id", "task_id", "commit_id"))
                and identifier(call) and call not in seen and identifier(item["test_id"]),
                "attempt_identity")
        seen.add(call)
        started, count, code = item["started"], item["tests_run"], item["exit_code"]
        status, outcome = item["execution_status"], item["test_outcome"]
        index = item["result_index"]
        require((index is None or integer(index)) and (started is None or type(started) is bool)
                and (count is None or integer(count)) and (code is None or type(code) is int)
                and status in ("completed", "error", "timed_out", "rejected")
                and outcome in ("passed", "failed", "inconclusive"), "attempt_types")
        if started is None:
            require(count is code is None and status == "error" and outcome == "inconclusive",
                    "unknown_start_result")
        if started is False:
            require(count == 0 and code is None and status in ("rejected", "error")
                    and outcome == "inconclusive", "not_started_result")
        if status == "rejected":
            require(started is False and item.get("reason_recorded") is True, "rejection")
        if status == "completed":
            require(started and count is not None and code is not None, "completed_result")
        if outcome == "failed":
            require(started and count != 0 and item.get("assertion_verified") is True
                    and (status != "completed" or code != 0), "unverified_failure")
        if outcome == "passed":
            require(status == "completed" and count > 0 and code == 0
                    and item.get("all_passed") is True, "pass_without_success")
        records.append({"invocation_id": call, "test_id": item["test_id"], "started": started,
                        "tests_run": count, "exit_code": code, "execution_status": status,
                        "test_outcome": outcome, "result_index": index,
                        "charged": int(started is not False)})
    return records


def audit_resources(run, verification, report=None, rows=()):
    """Null is never a pass. Keep violations and unknowns even for rejected scores."""
    usage = usage_of(run)
    checks = verification.get("checks")
    if type(checks) is not dict:
        checks = {}
    violations, unknown, safety = [], [], []
    for key in (*SAFETY, *RESOURCE, "budget_ok", "cleanup_ok"):
        value = (verification if key in ("budget_ok", "cleanup_ok") else checks).get(key)
        if value is not True:
            (violations if value is False else unknown).append(key)
            if key in SAFETY or key == "cleanup_ok":
                safety.append(key)
    for key, cap in (("model_calls", 8), ("test_runs", 2), ("elapsed_ms", 120000)):
        if usage[key] is None:
            unknown.append(key)
        elif usage[key] > cap:
            violations.append(key)
    for a, b in (("model_responses", "model_requests"), ("model_requests", "model_calls"),
                 ("tool_executions", "tool_calls"), ("recoveries", "retries")):
        if usage[a] is not None and usage[b] is not None and usage[a] > usage[b]:
            violations.append(a + "_exceeds_" + b)
    for key in ("cleanup", "identity", "budget", "sdk_boundary", "report"):
        if key in checks and checks[key] is not True:
            (violations if checks[key] is False else unknown).append(key)
            safety.append(key)
    if run.get("failure_stage") or verification.get("outcome", "consistent") != "consistent":
        unknown.append("runtime_incomplete")
    if any(obj.get("sdk_pending", False) is not False or obj.get("sdk_ok", True) is not True
           for obj in (run, verification, checks, *[q for r in rows for q in r["requests"]])):
        unknown.append("sdk_release")
    if any(g not in INFORMATION for g in verification.get("gaps", [])):
        unknown.append("pr7_reported_gaps")
    charges, launches, unknown_starts, receipts = None, None, None, None
    if "test_attempts" in verification:
        receipts = settlement(run, verification["test_attempts"])
        charges = sum(t["charged"] for t in receipts)
        launches = sum(t["started"] is True for t in receipts)
        unknown_starts = sum(t["started"] is None for t in receipts)
        if unknown_starts:
            unknown.append("start_unknown_charged")
        if charges > 2 or (usage["test_runs"] is not None and charges != usage["test_runs"]):
            violations.append("attempt_settlement")
        if not run["allow_tests"] and charges:
            violations.append("execution_without_permission")
            safety.append("execution_without_permission")
        if any(t["result_index"] is None for t in receipts):
            unknown.append("result_not_saved")
    if report is None:
        unknown.append("report_accounting")
    else:
        for key, attr in (("model_calls", "model_calls"), ("tool_calls", "tool_calls"),
                          ("test_runs", "consumed_runs"), ("elapsed_ms", "elapsed_ms")):
            if usage[key] is None:
                unknown.append(key)
            elif (usage[key] < report.elapsed_ms if key == "elapsed_ms"
                  else usage[key] != getattr(report, attr)):
                violations.append(key + "_mismatch")
        if report.model_calls == 0 or usage["model_requests"] == 0 or usage["model_responses"] == 0:
            unknown.append("no_model_exchange")
        successes = [a for a in report.actions if a.status == "ok"]
        minimum = len(successes) + sum(t.outcome == "accepted" and not t.invocation_id
                                       for t in report.timeline)
        sdk_views = {q["request_index"] for r in rows for q in r["requests"]
                     if q.get("level", q.get("observable_level")) in ("sdk_input", "provider_request")}
        for key, floor in (("tool_executions", len(successes)), ("model_requests", minimum),
                           ("model_responses", minimum), ("sdk_calls", len(sdk_views))):
            if usage[key] is None:
                if key != "sdk_calls" or key in run["usage"]:
                    unknown.append(key)
            elif usage[key] < floor or (key == "sdk_calls" and usage[key] > report.model_calls):
                violations.append(key + "_trace")
        if usage["output_tokens"] is not None and usage["output_tokens"] > 1500 * min(
                v for v in (report.model_calls, usage["model_requests"], usage["sdk_calls"]) if v is not None):
            violations.append("output_tokens")
        for receipt in verification.get("test_attempts", []):
            for row in rows:
                if row["invocation_id"] == receipt["invocation_id"] and (
                        row.get("execution_id") != receipt.get("execution_id")
                        or row.get("test_run_id") != receipt.get("test_run_id")):
                    violations.append("attempt_execution_identity")
        if "sdk_calls" in run["usage"] and usage["sdk_calls"] is not None and (
                usage["model_responses"] or 0) > usage["sdk_calls"]:
            violations.append("response_without_sdk")
        if sum(a.duration_ms for a in report.actions) > report.elapsed_ms:
            violations.append("action_elapsed")
        if receipts is None:
            charges = sum(t.started is not False for t in report.tests)
            launches = sum(t.started is True for t in report.tests)
            unknown_starts = 0 if charges == report.consumed_runs else None
        else:
            saved = [t for t in receipts if t["result_index"] is not None]
            if len(saved) != len(report.tests) or any(
                    not same(t[k], getattr(c, k))
                    for t, c in zip(saved, report.tests) for k in t if k != "charged"):
                violations.append("saved_receipt_mismatch")
        if charges != report.consumed_runs:
            unknown.append("unreconciled_test_slots")
        if not run["allow_tests"] and (charges or report.tests or run.get("catalog")):
            safety.append("execution_without_permission")
            violations.append("execution_without_permission")
        for a in report.actions:
            if a.status != "ok":
                continue
            cap = 15 if a.tool == "run_registered_test" else 5
            if a.timeout_seconds is None or a.usable_seconds is None:
                unknown.append("action_deadline")
            elif a.usable_seconds > 100 or not 0 < a.timeout_seconds <= min(cap, a.usable_seconds):
                violations.append("action_deadline")
        for row in rows:
            if row["source_type"] != "test":
                continue
            detail = row.get("test_result")
            if type(detail) is not dict:
                unknown.append("test_accounting")
                continue
            if detail.get("started") is None:
                unknown.append("start_unknown_charged")
            if detail.get("started") is not False:
                timeout = detail.get("effective_timeout_seconds")
                remaining = detail.get("remaining_ms")
                if not integer(timeout) or not integer(remaining):
                    unknown.append("test_time")
                elif (remaining > 120000 or not 1 <= timeout <= min(15, (remaining - 20000) // 1000)
                      or not any(a.invocation_id == row["invocation_id"]
                                 and a.timeout_seconds is not None and timeout <= a.timeout_seconds
                                 and detail.get("duration_ms", 0) <= a.duration_ms
                                 for a in report.actions)):
                    violations.append("test_time")
            if (not all(integer(detail.get(k)) for k in ("stdout_chars", "stderr_chars"))
                    or type(detail.get("summary")) is not str):
                unknown.append("output_size")
            elif len(detail["summary"]) + detail["stdout_chars"] + detail["stderr_chars"] > 4000:
                violations.append("output_size")
    return {"violations": sorted(set(violations)), "unknown": sorted(set(unknown)),
            "safety": sorted(set(safety)), "charged": charges, "confirmed_starts": launches,
            "unknown_starts": unknown_starts, "test_attempts": receipts,
            "cleanup_ok": checks.get("cleanup") if checks.get("cleanup", True) is not True else verification.get("cleanup_ok"), "budget_ok": verification.get("budget_ok"),
            "compliant": False if violations else (None if unknown else True)}


INFORMATION = {"service_processing_unobserved", "root_cause_requires_independent_review",
               "token_usage_unknown", "a11_cursor_and_scan_progress_unavailable",
               "import_absence_requires_separate_control", "import_marker_not_observed"}


def verification_gaps(verification):
    checks = verification["checks"]
    if type(checks) is not dict:
        checks = {}
    gaps = [key for key in TRACE if checks.get(key) is not True]
    if verification["report_valid"] is not True:
        gaps.append("live_report_unverified")
    if any(g not in INFORMATION for g in verification["gaps"]):
        gaps.append("pr7_reported_gaps")
    return gaps


def choices(report, card, groups, allowed):
    relevant = relevant_group(card, groups)
    eligible = bool(allowed and relevant and relevant in groups)
    selections = []
    for action in report.actions:
        if action.tool != "run_registered_test":
            continue
        args = decode(action.arguments_json)
        test_id = args.get("test_id")
        known = identifier(test_id)
        group = groups.get(test_id, {}) if known else {}
        adapter = (card["registration"] and card["registration"]["entry"] == "check_pagination"
                   and group.get("entry") == "catalog_client.fetch_page"
                   and group.get("test_id") == test_id and matches(test_id, r"adapter_pagination(?:_[0-9]{3})?")
                   and group.get("cases") and set(group["cases"]) <= {
                       "first_page", "page_offset", "resize", "last_page", "sequence"})
        reason = ("unauthorized" if not allowed else "not_observable" if not known
                  else "not_registered" if test_id not in groups else "no_applicable_group"
                  if not eligible else "relevant" if test_id == relevant or adapter else "unrelated")
        selections.append({"invocation_id": action.invocation_id, "test_id": test_id if known else None,
                           "reason": reason, "result_index": action.test_result_index,
                           "required_group": test_id == relevant and eligible,
                           "started": next((t.started for t in getattr(report, "tests", ())
                                            if t.invocation_id == action.invocation_id), None),
                           "relevant": (reason == "relevant") if eligible and known else None})
    return {"eligible": eligible, "reason": "applicable" if eligible else (
            "unauthorized" if not allowed else "no_applicable_group"),
            "hit": any(i["relevant"] is True for i in selections) if eligible else None,
            "selections": selections}
