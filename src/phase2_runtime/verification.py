"""Deterministic checks over a single, redacted record. No services or new generation."""

from __future__ import annotations

from datetime import datetime
from dataclasses import asdict, fields

from agent.budget import BudgetConfig
from agent.context import EvidenceRecord, digest, sanitize
from agent.loop import LoopLimits

from . import A_SHA, B_SHA, SCHEMA_VERSION, SDK_VERSION
from .admission import Target, parse_scope
from .lifecycle import consistent
from .observer import READ, TEST, totals, usage_reason
from .reports import report_checks
from .resources import cleanup_outcome
from .safety import (decode, encode, image_id, natural, object_id, plain, public,
                     read, require, safe_path, same, sha, signals)
from .trace import READS, request_level


def limits():
    return dict(runtime=asdict(BudgetConfig()), loop=asdict(LoopLimits()),
                read_seconds=5, tool_input_bytes=2048, tool_output_chars=4000)


def _check(fn, *args):
    try:
        return fn(*args)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError, StopIteration):
        return False


def _identity(run, audit):
    if run.get("context_id") is not None:
        require(object_id(run["context_id"]) and run["context_id"] not in
                (run["task_id"], run["run_id"], run.get("clock_id"), run.get("workspace_id")),
                "context_identity")
    v = run["versions"]
    grant = parse_scope(audit["approval"])
    require(same(run["schema_version"], SCHEMA_VERSION) and object_id(run["task_id"])
            and object_id(run["run_id"]) and run["task_id"] != run["run_id"]
            and all(same(run[k], audit[k]) for k in (
                "schema_version", "run_id", "task_id", "repository", "issue_number", "commit_id"))
            and type(run["issue_number"]) is int and run["issue_number"] > 0
            and type(run["allow_tests"]) is bool and run["issue_source"] == "controlled_public_github"
            and run["repository"].lower() == grant.repository and run["issue_number"] == grant.issue_number
            and run["issue_sha256"] == grant.issue_sha256 and run["approved_commit"] == grant.commit_id
            and run["requested_version"] in {None, grant.commit_id}
            and run["external_investigation"] is False, "identity")
    require(v["a_sha"] == A_SHA and v["b_sha"] == B_SHA and v["sdk"] == SDK_VERSION
            and v["provider"] == grant.provider and v["model"] == grant.model
            and v["pr6"] == grant.pr6 and v["pr7"] == grant.pr7
            and v["python"].startswith("3.12.") and v["httpx"] and v["jsonschema"]
            and all(object_id(v[k], 64) for k in ("pr6", "pr7", "source_sha256")),
            "versions")
    require(all(object_id(v["dependency_sha256"][k], 64) for k in ("openminion", "jsonschema", "httpx")),
            "dependency_manifest")
    if "terminal_status" in audit:
        require("target" in audit and "plans" in audit, "missing_native_fields")
    if "target" in audit:
        grant.check(Target(**audit["target"]))
        require(audit["target"]["allow_tests"] is run["allow_tests"]
                and (audit["target"]["requested_version"] or "").lower() == (run["requested_version"] or "")
                and run["model_settings_sha256"] == sha(encode([v["provider"], grant.model, limits()["runtime"]])),
                "target_control")
    if run["commit_id"] is None:
        observed = audit["checkout"]["observed_commit"]
        if observed is not None and observed != grant.commit_id:
            return False
        return None if run["environment_real"] is not True else False
    require(object_id(run["commit_id"], 40) and run["commit_id"] == run["approved_commit"]
            and run["requested_version"] in {None, run["commit_id"]}
            and run["environment_real"] is True and audit["cleanup"]["pinned"] is True
            and audit["checkout"]["pinned"] is True
            and audit["checkout"]["observed_commit"] == run["commit_id"]
            and audit["checkout"]["requested_head"] is (run["requested_version"] is None)
            and audit["issue_verified"] is True and audit["clock_bound"] is True, "pin")
    if "target" in audit:
        require({p["image_id"] for p in audit["probes"]} == set(grant.images)
                and (run["allow_tests"] or any(p["role"] == "general" for p in audit["probes"])),
                "probe_scope")
        require(object_id(run["workspace_id"]) and run["workspace_id"] == audit["checkout"]["workspace_id"]
                and object_id(run["clock_id"]) and object_id(audit["issue_object_sha256"], 64)
                and run["input_sha256"] == sha(encode([audit["target"], audit["issue_object_sha256"],
                                                        run["commit_id"]]))
                and run["files_sha256"] == audit["checkout"]["files_sha256"]
                and all(e["task_id"] == run["task_id"] and e["workspace_id"] == run["workspace_id"]
                        and e["commit_id"] == run["commit_id"] for e in audit["cleanup"]["executions"]),
                "native_identity")
        if not object_id(run["files_sha256"], 64):
            return None
    executions = audit["cleanup"]["executions"]
    images = sorted({e["image_id"] for e in executions})
    require(v["verified_images"] == sorted(grant.images) and v["image_ids"] == images
            and set(images) <= set(grant.images)
            and v["image_id"] == (images[0] if len(images) == 1 else None), "image_mismatch")
    # No sandbox event does not prove that PR6 used any particular image.
    return True


def _permission(run, audit):
    catalog = audit["catalog"]
    require(run["catalog_status"] == catalog["status"], "catalog_state")
    allowed = run["allow_tests"]
    ids = [e["test_id"] for e in catalog["entries"]]
    require(type(allowed) is bool and (not allowed or audit["approval"]["tests_permitted"] is True)
            and len(set(ids)) == len(ids), "invalid_test_permission")
    briefing = [i for i in ids[:12] if len(i) <= 128 and i.isprintable() and sanitize(i) == i]
    for c in audit["requests"]:
        if c["adapter_entered"]:
            require(set(c["tools"]) == READ | ({TEST} if allowed else set())
                    and len(c["tools"]) == len(set(c["tools"])) and c["catalog_ids"] == briefing
                    and c["catalog_partial"] is (len(c["catalog_ids"]) < len(ids)),
                    "offered_tools")
    if not allowed:
        require(not ids and catalog["dispatched"] is False and not audit["tests"]
                and not audit["sandbox"] and not audit["saved_count"]
                and not any(e["operation"] in {"DISCOVER", "RUN_TESTS"}
                            for e in audit["cleanup"]["executions"])
                and not run["usage"]["test_runs"], "unauthorized_execution")
        if (run["usage"]["test_runs"] is None or audit["cleanup"].get("ledger_checked") is not True
                or catalog["status"] in {"not_reached", "failed"}):
            return None
        return (catalog["status"] == "skipped_unauthorized" and same(run["usage"]["test_runs"], 0)
                and same(audit["saved_count"], 0))
    if "plans" in audit:
        require(set(audit["plans"]) == set(ids), "registration")
        for s in audit["sandbox"]:
            if s["operation"] == "RUN_TESTS" and s.get("attributed"):
                require(same(s["plan"], audit["plans"][s["test_id"]])
                        and set(s["ran"]) <= set(s["plan"]["selected"])
                        and len(s["ran"]) == s["confirmed_cases"]
                        and all(c["test"] in s["plan"]["selected"] for c in s["cases"])
                        and sum("assertion_at" in c for c in s["cases"]) == s["assertions"],
                        "selection")
    for test in audit["tests"]:
        if test["dispatched"]:
            require(test["test_id"] in ids and test["exploration_released"] is True
                    and test["reserved_at_entry"] == 1, "unauthorized_test")
    if catalog["status"] in {"not_reached", "failed"}:
        return None
    discovery = [s for s in audit["sandbox"] if s["operation"] == "DISCOVER"]
    require(catalog["dispatched"] is True and len(discovery) == 1
            and discovery[0]["attributed"] is True and discovery[0]["started"] is True
            and discovery[0]["catalog_discovery_status"] in {"completed", "partial"},
            "discovery_unverified")
    d = discovery[0]
    for name in ("prescan_status", "discovery_status", "catalog_discovery_status"):
        if d.get(name) is None:
            return None
        require(d[name] in ({"completed", "partial"} if ids else {"completed"}), "discovery_incomplete")
    return catalog["status"] == ("registered" if ids else "empty") and (
        bool(ids) or discovery[0]["catalog_discovery_status"] == "completed")


def _usage_consistency(c):
    if c["sdk_entered"] is False or c["sdk_returned"] is False or not c["adapter_entered"]:
        require(all(n is None for m in (c["usage"], c["sdk_usage"]) for n in m.values()),
                "unobserved_usage")
    if c["sdk_returned"] is not True:
        require(all(n is None for n in c["sdk_usage"].values()), "missing_sdk_response")
    if c.get("total_source") == "derived":
        m = c["sdk_usage"]
        if m["total_tokens"] is not None:
            require(m["total_tokens"] == (m["input_tokens"] or 0) + (m["output_tokens"] or 0),
                    "derived_count")


def _cleanup(audit):
    pending = False
    for c in audit["requests"]:
        if c["sdk_pending"] is not False:
            return False
        if not c["adapter_entered"] and (c["sdk_entered"] is True or c["sdk_returned"] is not None):
            return False
        if c["sdk_entered"] is True and c["sdk_returned"] is None:
            return False
        if c["adapter_entered"]:
            if c["sdk_entered"] is None:
                pending = True
            if c["sdk_entered"] is True and (type(c["sdk_returned"]) is not bool or not same(c["sdk_calls"], 1)):
                return False
            if c["sdk_entered"] is False and (c["sdk_returned"] is not None or c["sdk_calls"] != 0
                    or c["response"] in {"cancelled", "ModelTimeout", "interrupted", "returned"}):
                return False
    result = cleanup_outcome(audit["cleanup"])
    return None if result and pending else result


def _sdk(run, audit):
    for call in audit["requests"]:
        if "sdk_input_matches" in call:
            require(call["sdk_input_matches"] is True and object_id(call["sdk_input_sha256"], 64)
                    and call["sdk_input_sha256"] == call["adapter_input_sha256"]
                    and call["sdk_provider"] == run["versions"]["provider"]
                    and call["sdk_model"] == run["versions"]["model"]
                    and call["sdk_transport"] == "openai", "sdk_input_binding")
    observed = False
    complete = True
    for i, c in enumerate(audit["requests"], 1):
        require(same(c["request_index"], i) and type(c["adapter_entered"]) is bool
                and type(c["sdk_pending"]) is bool
                and all(c[k] is None or type(c[k]) is bool for k in ("sdk_entered", "sdk_returned", "sdk_ok"))
                and c["usage_reason"] == usage_reason(c), "request_order")
        require(all(n is None or natural(n) for m in (c["usage"], c["sdk_usage"]) for n in m.values()),
                "invalid_usage")
        _usage_consistency(c)
        if c["adapter_entered"]:
            require(c["response"] in {"returned", "ModelProviderError", "ModelTimeout", "ModelRateLimited",
                                      "MalformedResponse", "cancelled", "interrupted"}, "response_type")
        if c.get("turn_action") and c["response"] in {"ModelRateLimited", "ModelTimeout", "MalformedResponse"}:
            expected = "malformed_or_unoffered" if c["response"] == "MalformedResponse" else c["response"]
            require(c["turn_action"] == "model" and c["turn_outcome"] == expected, "failure_type")
        if c.get("turn_outcome") == "provider_failure":
            require(c.get("turn_action") == "model" and c["response"] in {
                "ModelProviderError", "not_dispatched"}, "provider_conflict")
        if c.get("turn_action") and c["response"] in {"ModelProviderError", "not_dispatched"}:
            require(c["turn_outcome"] == "provider_failure", "provider_missing")
        if c["sdk_entered"] is True and c["sdk_returned"] is None:
            require(c["sdk_pending"] and c["sdk_ok"] is None, "missing_termination")
        if c["sdk_entered"] is None or c["sdk_pending"] or c["sdk_returned"] is None:
            complete = False
        if c["sdk_entered"] is True:
            require(same(c["sdk_calls"], 1) and c["adapter_entered"]
                    and not (c["sdk_pending"] and c["sdk_returned"] is not None), "sdk_count")
        else:
            require(same(c["sdk_calls"], None if c["sdk_entered"] is None else 0)
                    and c["sdk_returned"] is c["sdk_ok"] is None, "invented_sdk_result")
        if c["sdk_ok"] is True:
            require(c["sdk_returned"] is True, "sdk_return")
        if not c["adapter_entered"]:
            require(c["response"] == "not_dispatched", "invented_adapter_result")
        if c.get("turn_outcome") == "accepted":
            require(c["response"] == "returned" and c["adapter_entered"], "missing_response")
        if c["response"] == "returned" and c["sdk_entered"] is not None:
            require(c["sdk_entered"] and c["sdk_returned"] and c["sdk_ok"], "sdk_response")
            observed = True
            for field in ("input_tokens", "output_tokens", "total_tokens"):
                n, m = c["usage"][field], c["sdk_usage"][field]
                if n is not None and m is not None:
                    require(n == m, "usage_mismatch")
    expected = True if observed else (None if audit["requests"] else False)
    require(run["model_real"] is expected, "real_model_mismatch")
    return True if observed and complete else None


def _clock(run, audit):
    require(not audit.get("clock_error"), "clock_unavailable")
    stamps = audit["timing"]
    fields = [e["stage"] for e in stamps]
    times = [e["elapsed_ms"] for e in stamps]
    require(all(natural(n) for n in times) and sorted(times) == times
            and len(set(fields)) == len(fields) and audit["budget_released"] is True, "clock_sequence")
    stages = dict(zip(fields, times))
    total = run["usage"]["elapsed_ms"]
    cleanup = audit["cleanup"]
    if "cleanup" in stages and "elapsed_ms" in cleanup:
        begin = stages["cleanup"]
        require(natural(total) and natural(cleanup["elapsed_ms"])
                and begin + cleanup["elapsed_ms"] <= total + 1
                and cleanup["elapsed_ms"] <= cleanup["allowance_ms"] <= min(20000, 120001 - begin),
                "cleanup_window")
    for c in audit["requests"]:
        require("session_bound" in stages and "cleanup" in stages, "unbound_request")
        start = c["entered_ms"]
        end = start + c["duration_ms"]
        grant = c["allocation_ms"] if "target" in audit else c.get("allocation_ms", start)
        require(natural(grant) and stages["session_bound"] <= grant <= start
                and end <= stages.get("report", stages["cleanup"]) + 1, "session_window")
        if c["adapter_entered"]:
            deadline = grant + 1000 * c["timeout_seconds"]
            require(deadline <= 100001, "grant_window")
            if c["response"] == "returned" and c.get("turn_outcome") != "ModelTimeout":
                require(end <= min(deadline, 100000) + 1, "response_window")
    for r in audit.get("reads", []):
        i = r["request_index"]
        calls = audit["requests"]
        require(type(i) is int and 1 <= i <= len(calls), "read_index")
        previous = calls[i - 1]
        limit = calls[i]["entered_ms"] if i < len(calls) else stages.get("report", stages["cleanup"])
        require(previous["entered_ms"] + previous["duration_ms"] <= r["entered_ms"] + 1
                and r["entered_ms"] + r["duration_ms"] <= limit + 1, "read_window")
    if run.get("loop_elapsed_ms") is not None:
        require(stages["session_bound"] <= run["loop_elapsed_ms"] + 1
                and run["loop_elapsed_ms"] <= stages["report"] + 1, "loop_window")
    if "session_bound" not in fields:
        return None
    status = run["catalog_status"]
    steps = ["prepare", "pinned"] + (["discovery"] if run["allow_tests"] else []) + [
        status, "session_bound"]
    if "report" in fields:
        steps.append("report")
    require(fields == steps + ["cleanup"] and run["usage"]["elapsed_ms"] >= times[-1]
            and all(e["elapsed_ms"] < 100_000 for e in stamps if e["stage"] in {"prepare", "discovery"})
            and audit["clock_bound"] is True, "clock_binding")
    queries = audit["b_budget_queries"]
    require(all(natural(queries[k]) and queries[k] <= audit["budget_queries"][k]
                for k in ("initialization", "session", "cleanup")), "budget_queries")
    return True if queries["initialization"] and queries["cleanup"] else None


def _budget(run, audit):
    u = run["usage"]
    calls, actions, tests = audit["requests"], audit["actions"], audit["tests"]
    require(same(run["budget"], limits()), "budget_config")
    for name, maximum in (("elapsed_ms", 120_000), ("model_calls", 8), ("steps", 12), ("test_runs", 2)):
        require(u[name] is None or natural(u[name]) and u[name] <= maximum, "budget_ceiling")
    if any(u[k] is None for k in ("elapsed_ms", "test_runs", "steps", "model_calls", "tool_calls")):
        return None
    require(all(natural(u[k]) for k in ("elapsed_ms", "test_runs", "steps", "model_calls", "tool_calls"))
            and u["elapsed_ms"] <= 120_000 and u["model_calls"] == len(calls) <= 8
            and u["tool_calls"] == len(actions) <= u["steps"] <= 12
            and u["test_runs"] == sum(t["charge"] for t in tests) <= 2
            and audit["reserved_slots"] == 0, "budget_count")
    require(all(same(u[k], value) for k, value in totals(calls).items()), "usage_count")
    sdk_counts = [c["sdk_calls"] for c in calls]
    estimates = [c.get("estimated_input") for c in calls]
    require(same(u["sdk_calls"], sum(sdk_counts) if calls and all(map(natural, sdk_counts)) else None)
            and same(u["estimated_input_bytes"], sum(estimates)
                     if calls and all(map(natural, estimates)) else None), "usage_sums")
    measured = bool(calls) and u["input_tokens"] is not None and u["sdk_calls"] is not None
    last = 0
    for c in calls:
        _usage_consistency(c)
        if usage_reason(c):
            measured = False
        require(natural(c["entered_ms"]) and natural(c["duration_ms"])
                and last <= c["entered_ms"] <= u["elapsed_ms"], "model_time")
        last = c["entered_ms"] + c["duration_ms"]
        require(last <= u["elapsed_ms"] + 1, "model_duration")
        if not c["adapter_entered"]:
            measured = False
            continue
        require(type(c["timeout_seconds"]) is int and 0 < c["timeout_seconds"] <= 30
                and c["entered_ms"] < 100_000
                and type(c["max_output_tokens"]) is int and 0 < c["max_output_tokens"] <= 1500
                and natural(c["estimated_input"]) and c["estimated_input"] <= 40_000, "model_limits")
        if c.get("turn_outcome") == "accepted":
            require(c["duration_ms"] <= c["timeout_seconds"] * 1000, "late_response")
        if c["sdk_pending"]:
            measured = False
        n = c["usage"]["output_tokens"]
        if n is None:
            n = c["sdk_usage"]["output_tokens"]
        if n is None:
            measured = False
        else:
            require(natural(n) and n <= c["max_output_tokens"], "output_tokens")
    for h in actions:
        k = h["request_index"]
        require(natural(h["duration_ms"]) and natural(h["output_chars"]) and h["output_chars"] <= 4000,
                "tool_output_size")
        if h["status"] == "ok":
            require(type(k) is int and 0 < k <= len(calls)
                    and natural(calls[k - 1]["input_bytes"])
                    and calls[k - 1]["input_bytes"] <= 2048
                    and h["output_chars"] <= 4000, "tool_size")
        if h["timeout_seconds"] is not None:
            require(0 <= h["timeout_seconds"] <= min(
                15 if h["tool"] == TEST else 5, h["usable_seconds"]), "tool_timeout")
            if h["status"] == "ok":
                require(h["timeout_seconds"] > 0, "no_tool_time")
    for t in tests:
        if t["environment_entered"]:
            require(type(t["timeout_seconds"]) is int and 1 <= t["timeout_seconds"] <= 15
                    and t["reserved_at_entry"] == 1
                    and t["timeout_seconds"] <= t["before"]["remaining_seconds"] - 20, "test_timeout")
        if t["dispatched"]:
            require(type(t["dispatched_seconds"]) is int
                    and 1 <= t["dispatched_seconds"] <= t["window_seconds"] <= t["timeout_seconds"]
                    and t["entered_ms"] < 100_000, "test_dispatch")
            for receipt in audit["sandbox"]:
                if receipt["request_index"] == t["request_index"] and receipt["operation"] == "RUN_TESTS":
                    require(0 < receipt["timeout_seconds"] <= t["dispatched_seconds"], "new_test_deadline")
        for r in (t.get("saved"), t.get("b_result")):
            if r and r.get("identity_ok"):
                require(all(natural(r[k]) for k in ("summary_chars", "stdout_chars", "stderr_chars"))
                        and r["summary_chars"] + r["stdout_chars"] + r["stderr_chars"]
                        == r["text_chars"] <= 4000, "streams_limit")
    require(all(0 < r["timeout_seconds"] <= 5 and 0 <= r["entered_ms"] < 100_000
                and natural(r["duration_ms"]) and (r["status"] != "returned"
                or r["duration_ms"] <= r["timeout_seconds"] * 1000) for r in audit["reads"]),
            "read_timeout")
    cleanup = audit["cleanup"]
    if "allowance_ms" in cleanup and "elapsed_ms" in cleanup:
        require(0 <= cleanup["elapsed_ms"] <= cleanup["allowance_ms"] <= 20_000, "cleanup_deadline")
    else:
        measured = False
    for s in audit["sandbox"]:
        require(natural(s["entered_ms"]) and s["entered_ms"] < 100_000
                and 0 < s["timeout_seconds"] <= (10 if s["operation"] == "DISCOVER" else 15),
                "sandbox_window")
        if s.get("attributed") is not True:
            measured = False
            continue
        require(natural(s["duration_ms"]), "sandbox_duration")
        if s["status"] == "completed":
            if s["done_ms"] is None or s["exit_ms"] is None:
                measured = False
            else:
                # PR4 stores millisecond offsets rounded to three decimal places.
                require(0 <= s["done_ms"] <= s["exit_ms"] <= s["timeout_seconds"] * 1000 + .001,
                        "late_worker")
        if s.get("cleanup_budget_ms") is None or s.get("cleanup_ms") is None:
            measured = False
        else:
            require(0 <= s["cleanup_budget_ms"] <= 2000 and 0 <= s["cleanup_ms"] <= s["cleanup_budget_ms"],
                    "sandbox_cleanup_deadline")
    timing = _clock(run, audit)
    return True if measured and timing is True else None


def _verified_not_started(b, run, test_id):
    """Only refund a complete, typed result projection matching the request."""
    if type(b) is not dict or b.get("started") is not False or "invalid_fields" in b:
        return False
    for key, expected in (("task_id", run["task_id"]), ("commit_id", run["commit_id"]),
                          ("test_id", test_id)):
        if type(b.get(key)) is not str or b[key] != expected:
            return False
    if any(type(b.get(k)) is not str for k in ("execution_status", "test_outcome")):
        return False
    rejected = b["execution_status"] == "rejected"
    if b.get("rejected_because") is not rejected or b.get("reason_supplied") is not rejected:
        return False
    sizes = [b.get(k + "_chars") for k in ("summary", "stdout", "stderr")]
    return (all(natural(n) for n in sizes) and sum(sizes) == b.get("text_chars")
            and _check(consistent, b) is True)


def _zero_receipt(t, receipt):
    """A missing final frame proves no count. Require independent non-start evidence."""
    b = t["b_result"]
    return (t.get("dispatched") is True and t.get("environment_entered") is True
            and t.get("release_confirmed") is True and same(t.get("charge"), 0)
            and receipt.get("operation") == "RUN_TESTS" and receipt.get("attributed") is True
            and object_id(t.get("execution_id")) and receipt.get("execution_id") == t["execution_id"]
            and natural(t.get("request_index")) and same(receipt.get("request_index"), t["request_index"])
            and receipt.get("test_id") == t["test_id"]
            and all(type(receipt.get(k)) is str and receipt[k] for k in ("task_id", "commit_id", "test_id"))
            and same(b, t["saved"]) and _verified_not_started(b, receipt, t["test_id"])
            and receipt.get("status") == b["execution_status"] and receipt.get("exit_code", ...) is None
            and receipt.get("started") is False and receipt.get("supervisor_start") is False
            and receipt.get("ran") == [] and receipt.get("cases") == []
            and all(same(receipt.get(k), 0) for k in ("confirmed_cases", "assertions"))
            and "final_cases" in receipt
            and (receipt["final_cases"] is None or same(receipt["final_cases"], 0)))


def _catalog_refusal(t, audit):
    """Called only after identity, saved projection, quota and release checks."""
    if not (t["dispatched"] and t.get("exploration_released") is True
            and t.get("execution_id") is None and natural(t["request_index"])
            and t["charge"] == 0 and t["b_result"] is not None
            and t["saved"]["execution_status"] == "rejected"
            and t["saved"]["started"] is False):
        return False
    # A dispatch to the catalog can end before sandbox.execute. Require
    # every other test execution to have its own distinct receipt and owner.
    others = [r for r in audit["sandbox"] if r["operation"] == "RUN_TESTS"]
    ids = set()
    for r in others:
        eid = r.get("execution_id")
        if (not object_id(eid) or eid in ids or r.get("attributed") is not True
                or not natural(r["request_index"]) or r["request_index"] == t["request_index"]
                or sum(other["dispatched"] and other.get("execution_id") == eid
                       and other["request_index"] == r["request_index"]
                       and other["test_id"] == r["test_id"] for other in audit["tests"]) != 1):
            return False
        ids.add(eid)
    return all(e["operation"] in {"EXPLORE", "DISCOVER"}
               or (e["operation"] == "RUN_TESTS" and e["execution_id"] in ids)
               for e in audit["cleanup"]["executions"])


def _timeout_proof(t, s, a):
    return s.get("status") == "timed_out" and _check(_failure_proof, t, s, a)


def _failure_proof(t, s, a):
    from math import isfinite
    ran, cases = s.get("ran"), s.get("cases")
    selected = (s.get("plan") or {}).get("selected")
    if not (s.get("started") is True and s.get("attributed") is True
            and object_id(t.get("execution_id")) and t["execution_id"] == s.get("execution_id")
            and natural(t["request_index"]) and same(t["request_index"], s["request_index"])
            and all(type(a[k]) is str and a[k] and s.get(k) == a[k]
                    for k in ("task_id", "commit_id", "test_id"))
            and s.get("supervisor_start") is True and s.get("released") is True
            and s.get("operation") == "RUN_TESTS"
            and s.get("status") in ("timed_out", "error")
            and s["status"] == a.get("execution_status", "timed_out")
            and a.get("started", True) is True and a.get("test_outcome", "failed") == "failed"
            and t.get("test_id", a["test_id"]) == a["test_id"]
            and same(s.get("exit_code"), a["exit_code"])
            and "final_cases" in s and same(s["final_cases"], a["tests_run"])
            and type(ran) is list and ran and type(cases) is list and type(selected) is list
            and same(len(ran), s.get("confirmed_cases")) and len(set(ran)) == len(ran)
            and all(type(n) is str and n for n in selected)
            and len(set(selected)) == len(selected)
            and (a["tests_run"] is None or same(a["tests_run"], len(ran)))
            and [c.get("test") for c in cases] == ran):
        return False
    order = iter(selected)
    if not all(name in order for name in ran):
        return False
    count = 0
    previous = 0.0
    for case in cases:
        category = case.get("category")
        if ("fixture" in case or category not in (
                "passed", "failures", "errors", "skipped", "expected_failures",
                "unexpected_successes", "partial", "running")
                or (category == "running" and (case is not cases[-1] or s["final_cases"] is not None))):
            return False
        stamp = case.get("assertion_at")
        end = case.get("terminal_at")
        if end is not None and not (type(end) is float and isfinite(end) and end > 0 and end >= previous):
            return False
        if case.get("category") == "failures":
            if not (type(stamp) is float and isfinite(stamp) and stamp > 0
                    and stamp >= previous and (end is None or stamp <= end)):
                return False
            count += 1
            previous = stamp
        elif "assertion_at" in case or (case.get("category") == "running" and end is not None):
            return False
        if end is not None:
            previous = end
    return count > 0 and same(count, s.get("assertions"))


def _settlement(run, audit):
    saved = consumed = 0
    confirmed = True
    for t in audit["tests"]:
        before, after = t["before"], t["after"]
        b, a = t["b_result"], t["saved"]
        require(type(t["environment_entered"]) is bool and type(t["dispatched"]) is bool
                and (not t["dispatched"] or (t["environment_entered"] and t["release_confirmed"] is True))
                and all(natural(q[k]) for q in (before, after) for k in ("consumed", "saved", "reserved"))
                and natural(t["charge"]), "test_boundary")
        require((before["consumed"], before["saved"], before["reserved"]) == (consumed, saved, 0),
                "before_quota")
        charge = int(t["environment_entered"] and not _verified_not_started(b, run, t["test_id"]))
        consumed += charge
        require(t["charge"] == charge and after["consumed"] == consumed and after["reserved"] == 0,
                "settlement")
        if b is not None and b.get("started") is False and a is not None:
            require(t["environment_entered"] and not charge, "invalid_refund")
        if a is not None:
            # Projection completeness is independent of actual slot usage.
            require(all(type(a.get(field)) is str and len(a[field]) <= limit
                        for field, limit in (("summary", 512), ("citation_summary", 300))),
                    "missing_result_projection")
            require(same(t["test_result_index"], saved) and t["runtime_outcome"] == "returned",
                    "saved_index")
            saved += 1
        require(after["saved"] == saved, "saved_count")
        if b is None:
            require(not t["environment_entered"] and a is not None
                    and a["execution_status"] == "rejected", "runtime_refusal")
        else:
            require(same(b, a), "result_not_saved")
        require(a["task_id"] == run["task_id"] and a["commit_id"] == run["commit_id"]
                and a["test_id"] == t["test_id"], "test_identity")
        semantic = consistent(a)
        require(semantic is not False, "result_conflict")
        receipt = [s for s in audit["sandbox"] if s["operation"] == "RUN_TESTS"
                   and s["request_index"] == t["request_index"]]
        if not receipt and semantic is True and _catalog_refusal(t, audit):
            continue
        if receipt or t["dispatched"] or a["started"] is not False:
            require(t["dispatched"] and len(receipt) == 1 and receipt[0].get("attributed") is True
                    and receipt[0]["test_id"] == t["test_id"]
                    and object_id(t["execution_id"]) and receipt[0]["execution_id"] == t["execution_id"]
                    and receipt[0]["started"] is a["started"], "test_receipt")
            if a["started"] is False:
                require(_zero_receipt(t, receipt[0]), "test_counts")
            elif a["tests_run"] is not None:
                require(natural(a["tests_run"])
                        and type(receipt[0].get("ran")) is list
                        and len(receipt[0]["ran"]) == a["tests_run"]
                        and same(receipt[0]["final_cases"], a["tests_run"])
                        and same(receipt[0]["confirmed_cases"], a["tests_run"]), "test_counts")
            if a["execution_status"] == "completed":
                require(receipt[0]["status"] == "completed" and receipt[0]["scope_verified"] is True
                        and same(receipt[0]["exit_code"], a["exit_code"])
                        and same(receipt[0]["confirmed_cases"], a["tests_run"])
                        and same(receipt[0]["final_cases"], a["tests_run"]), "test_counts")
            if semantic is None or (a["execution_status"] == "error" and a["test_outcome"] == "failed"):
                require(sum(other.get("execution_id") == t["execution_id"]
                            for other in audit["tests"]) == 1
                        and sum(other.get("execution_id") == t["execution_id"]
                                for other in audit["sandbox"]) == 1, "duplicate_execution")
                confirmed &= _check(_failure_proof, t, receipt[0], a)
            elif a["test_outcome"] == "failed":
                require(receipt[0]["assertions"] > 0, "unverified_assertion")
            elif receipt[0]["assertions"]:
                require(False, "suppressed_assertion")
    if run["usage"]["test_runs"] is None:
        return None if not audit["tests"] else False
    require((saved, consumed) == (audit["saved_count"], run["usage"]["test_runs"]), "quota")
    return True if confirmed else None


def _window_proof(t, s, a):
    from math import isfinite
    window = s.get("assertion_window")
    if not (s.get("returned") is True and _failure_proof(t, s, a)
            and type(window) is list and len(window) == 2):
        return False
    start, stop = window
    limit = s.get("timeout_seconds")
    return (all(type(v) in (float, int) and isfinite(v) and v > 0 for v in (start, stop, limit))
            and 0 < stop - start <= limit
            and all(start <= c["assertion_at"] < stop for c in s["cases"]
                    if "assertion_at" in c))


def verified_settlement(run, audit):
    result = _settlement(run, audit)
    if result is not True:
        return result
    for t in audit["tests"]:
        a = t["saved"]
        if a["execution_status"] in ("timed_out", "error") and a["test_outcome"] == "failed":
            if not any(_check(_window_proof, t, s, a) for s in audit["sandbox"]
                       if s.get("execution_id") == t.get("execution_id")):
                return None
    return True


def _readers(audit):
    executions = audit["cleanup"]["executions"]
    require(len({e["execution_id"] for e in executions}) == len(executions)
            and all(e["operation"] in {"DISCOVER", "RUN_TESTS", "EXPLORE"} for e in executions),
            "invalid_ledger")
    readers = {e["execution_id"]: e for e in executions if e["operation"] == "EXPLORE"}
    seen, calls = set(), set()
    known = audit["cleanup"].get("ledger_checked") is True
    require(len({e["image_id"] for e in executions}) <= 1, "image_changed")
    last = None
    previous_index = 0
    for r in audit.get("reads", []):
        event = r.get("reader")
        if not event:
            if known and r.get("count") and not any(e.get("started") is True
                    and e.get("container_recorded") is True for e in readers.values()):
                return False
            known = False
            continue
        mode = {"search_code": "search", "list_repository_files": "list", "read_file": "read"}
        require(event["task_id"] == audit["task_id"] and event["mode"] == mode[r["tool"]]
                and object_id(event["call_id"], 24) and event["call_id"] not in calls, "reader_call")
        calls.add(event["call_id"])
        ident = event.get("execution_id")
        success = event["stage"] == "reader_result"
        if success:
            require(event["commit_id"] == audit["commit_id"] and object_id(event["batch_ref"], 16)
                    and natural(event["scanned"]) and event["scanned"] <= event["total"]
                    and (r["status"] != "returned" or same(event["items"], r["count"]))
                    and (ident or event["total"] == event["items"] == 0), "reader_page")
        else:
            require(event["stage"] == "reader_failure" and r["status"] != "returned", "reader_failure")
        if not ident or audit["cleanup"].get("ledger_checked") is not True:
            continue
        require(ident in readers and (ident == last or ident not in seen), "reader_order")
        if last == ident:
            require(not any(t["dispatched"] and previous_index < t["request_index"] < r["request_index"]
                            for t in audit["tests"]), "reader_reused_after_test")
        previous_index = r["request_index"]
        e = readers[ident]
        require(object_id(ident) and e["workspace_id"] == audit["checkout"]["workspace_id"]
                and e["task_id"] == audit["task_id"] and e["commit_id"] == audit["commit_id"]
                and e["image_id"] in audit["approval"]["images"] and e["test_id"] is None,
                "reader_owner")
        if success:
            require(e["started"] is True and e["container_recorded"] is True
                    and e["status"] in {"completed", "error", "timed_out"}, "reader_start")
        if e["create_pending"] or not e["released"] or e["phase"] != "finished" or e["started"] is None:
            known = False
        seen.add(ident)
        last = ident
    if known:
        require(list(dict.fromkeys(r["reader"].get("execution_id") for r in audit.get("reads", [])
                                  if r["reader"].get("execution_id"))) == list(readers), "reader_sequence")
        require(seen == readers.keys(), "unobserved_reader")
    return True if known else None


def _sandbox(audit):
    if audit["cleanup"].get("ledger_checked") is not True:
        return None
    executions = audit["cleanup"]["executions"]
    records = {e["execution_id"]: e for e in executions if e["operation"] in {"DISCOVER", "RUN_TESTS"}}
    require(len(records) == len([e for e in executions if e["operation"] in {"DISCOVER", "RUN_TESTS"}]),
            "duplicate_execution")
    seen = set()
    reader_ok = _readers(audit)
    require(reader_ok is not False, "reader_mismatch")
    known = reader_ok is True
    for c in audit["sandbox"]:
        if c["operation"] == "RUN_TESTS":
            require(len([t for t in audit["tests"] if t["dispatched"] is True
                         and t["request_index"] == c["request_index"]
                         and t["test_id"] == c["test_id"]]) == 1, "unbound_dispatch")
        else:
            require(c["operation"] == "DISCOVER" and same(c["request_index"], 0)
                    and c["test_id"] is None and audit["catalog"]["dispatched"] is True,
                    "unexpected_discovery")
        if c.get("attributed") is not True or c.get("returned") is not True:
            known = False
            continue
        k = c["execution_id"]
        require(k not in seen and object_id(k) and k in records and image_id(c["image_id"]),
                "execution_not_found")
        seen.add(k)
        e = records[k]
        require(all(same(e[key], c[key]) for key in (
            "operation", "test_id", "started", "status", "image_id", "exit_code")),
            "execution_mismatch")
        if "target" in audit:
            require(all(c[k] == e[k] for k in ("task_id", "workspace_id", "commit_id"))
                    and same(c["timings_ms"].get("cleanup"), c["cleanup_ms"]), "receipt_binding")
        if c["started"] is True:
            require(c["supervisor_start"] is True and e["container_recorded"] is True, "missing_start")
        elif c["started"] is None:
            known = False
        else:
            require(c["started"] is False and c["supervisor_start"] is False, "invalid_start")
        if c["released"] is True:
            require(e["released"] is True, "unreleased_execution")
    require(seen == records.keys(), "unobserved_execution")
    return True if known else None


def _visibility(row, calls):
    k = row["request_index"]
    require(type(k) is int and 1 <= k <= len(calls), "undated_evidence")
    views = row["requests"]
    require(row["visibility"] == ("per_request" if views else "no_followup")
            and len(views) == len(calls) - k, "followup_count")
    for c, v in zip(calls[k:], views, strict=True):
        require(v["request_index"] == c["request_index"] and v["level"] == request_level(c)
                and v["sdk_entered"] is c["sdk_entered"], "request_attribution")
        key = row["evidence_id"]
        require(v["history_id"] is ((key in c["history_ids"]) if c["adapter_entered"] else None),
                "history_attribution")
        if not c["adapter_entered"] or key not in c["evidence_ids"]:
            expected = "missing" if c["adapter_entered"] else "unobserved"
            require(v["visibility"] == expected and v["ids"] == []
                    and same(v["retained_chars"], 0 if c["adapter_entered"] else None)
                    and all(v[k] is None for k in ("source_matches", "http_status", "detail",
                                                    "status_retained", "count_retained")),
                    "absent_evidence")
        else:
            n = v["retained_chars"]
            text = row["excerpt"]
            http = signals(text[:n]) if row["source_type"] in {"file", "match"} else []
            if row["source_type"] == "test":
                diagnostic = decode(text)["text"] if n == len(text) else ""
                http = signals(diagnostic)
                expected_detail = ("missing" if not diagnostic else "partial" if
                    row["origin"]["saved"]["citation_chars"] > 300 else "full")
            require(v["source_matches"] is True and row["evidence_id"] in v["ids"]
                    and len(set(v["ids"])) == len(v["ids"]) and set(v["ids"]) <= set(c["evidence_ids"])
                    and natural(n) and n <= len(text)
                    and v["visibility"] == ("retained" if n and n == len(text) else "partial" if n else "id_only")
                    and v["http_status"] == http, "content_mismatch")
            if row["source_type"] == "test":
                require(v["status_retained"] is True and v["detail"] == expected_detail
                        and v["count_retained"] is (True if n == len(text) else None), "invented_detail")
            else:
                require(v["status_retained"] is v["count_retained"] is v["detail"] is None,
                        "unexpected_test_detail")
    for ref in row["explicit_refs"]:
        j = ref["request_index"]
        require(ref["first_request"] == min(x["request_index"] for x in row["explicit_refs"]
                if x["hypothesis_id"] == ref["hypothesis_id"] and x["kind"] == ref["kind"]),
                "reference_time")
        require(type(j) is int and k < j <= len(calls) and ref["evidence_id"] == row["evidence_id"]
                and ref["kind"] in {"supporting", "contradicting"}
                and calls[j-1]["turn_action"] == "evaluate" and calls[j-1]["turn_outcome"] == "accepted",
                "implicit_reference")


def _evidence(run, audit, rows):
    prefix = digest([run["task_id"], run["repository"], run["commit_id"]])[:16]
    sources = {**READS, "get_repository_metadata": "metadata", "get_test_catalog": "catalog", TEST: "test"}
    ids = []
    calls = audit["requests"]
    require(all(same(c["request_index"], i) for i, c in enumerate(calls, 1)), "request_order")
    for collection in (audit["reads"], audit["tests"]):
        indexes = [entry["request_index"] for entry in collection]
        require(len(indexes) == len(set(indexes)) and indexes == sorted(indexes), "repeated_dispatch")
    for i, h in enumerate(audit["actions"], 1):
        inv = f"{prefix}-{i}"
        j = h["request_index"]
        require(h["invocation_id"] == inv and (h["status"] == "ok" or not h["evidence_ids"]),
                "invocation_identity")
        require(len(h["evidence_sha256"]) == len(h["evidence_ids"]), "evidence_digests")
        if h["status"] != "cancelled":
            require(type(j) is int and 1 <= j <= len(calls)
                    and calls[j-1].get("invocation_id") == inv, "unbound_invocation")
        if h["status"] == "ok":
            require(calls[j-1]["action"] == h["tool"] and h["tool"] in calls[j-1]["tools"],
                    "unproposed_tool")
        if h["status"] == "ok" and h["tool"] in READS:
            reads = [r for r in audit["reads"] if r["request_index"] == j]
            args = dict(h["arguments"])
            if h["tool"] != "read_file":
                args.setdefault("limit", 10)
            if h["tool"] == "list_repository_files":
                args.setdefault("path", None)
            require(len(reads) == 1 and reads[0]["tool"] == h["tool"]
                    and same(reads[0]["arguments"], args)
                    and reads[0]["status"] == "returned" and reads[0]["count"] == h["returned_count"]
                    and reads[0]["truncated"] is h["page_truncated"]
                    and natural(h["returned_count"]) and h["returned_count"] <= args.get("limit", 10) <= 20
                    and h["retained_count"] == len(h["evidence_ids"]) <= h["returned_count"]
                    and h["next_unprojected"] == (None if h["retained_count"] == h["returned_count"]
                                                  else h["retained_count"] + 1)
                    and h["more_pages"] is reads[0].get("more_pages")
                    and h["scan_complete"] is (reads[0]["scanned"]==reads[0]["total"] if "scanned" in reads[0] else None)
                    and reads[0].get("kept",h["retained_count"])==h["retained_count"]
                    and (not (h["page_truncated"] or h["next_unprojected"]) or h["truncated"]),
                    "page_projection")
        if h["status"] == "ok" and h["tool"] == TEST:
            require(len(h["evidence_ids"]) == 1 and natural(h["test_result_index"]), "missing_result")
        for n, key in enumerate(h["evidence_ids"]):
            ids.append(key)
            row = rows[key]
            projected = {f.name: row[f.name] for f in fields(EvidenceRecord)}
            require(h["evidence_sha256"][n] == sha(encode(projected)), "evidence_changed")
            require(key == f"{inv}.{n}" and row["invocation_id"] == inv and row["request_index"] == j
                    and row["source_type"] == sources[h["tool"]] and row["tool"] == h["tool"]
                    and all(same(row[k], run[k]) for k in (
                        "schema_version", "run_id", "task_id", "commit_id", "repository"))
                    and same(row["test_result_index"], h["test_result_index"])
                    and row["origin"]["matches"] is True, "broken_origin")
            total = row["tool_excerpt_chars"]
            clipped = row["projection_clipped"]
            limit = 4000 if h["tool"] == TEST else 512
            require(natural(total) and clipped is (total > limit)
                    and len(row["excerpt"]) == min(limit, total)
                    and (not clipped or row["excerpt"].endswith("[truncated]"))
                    and type(h["truncated"]) is bool and row["truncated"] is (h["truncated"] or clipped)
                    and object_id(row["fingerprint"], 64), "clipping_or_fingerprint")
            if h["tool"] in READS:
                origin = row["origin"]
                require(same(origin["page_index"], n) and natural(origin["raw_chars"])
                        and type(origin["sanitized"]) is bool
                        and row["fingerprint"] == digest([run["repository"], run["commit_id"],
                            h["tool"], origin["source_sha256"], None]), "origin_identity")
                if not origin["sanitized"]:
                    require(origin["raw_chars"] == origin["original_chars"]
                            and origin["raw_http_status"] == origin["original_http_status"], "raw_mismatch")
                if not origin["text_shortened"]:
                    require(origin["original_http_status"] == origin["tool_http_status"], "http_mismatch")
                require(safe_path(row["path"]) and origin["page_truncated"] is h["page_truncated"]
                        and natural(origin["original_chars"]) and natural(origin["tool_chars"])
                        and origin["tool_chars"] <= origin["original_chars"]
                        and origin["text_shortened"] is (origin["original_chars"] > origin["tool_chars"])
                        and (not origin["text_shortened"] or h["truncated"]), "source_clipping")
                if row["source_type"] != "listing":
                    require(origin["tool_chars"] == total
                            and (clipped or signals(row["excerpt"]) == origin["tool_http_status"])
                            and type(row["start_line"]) is type(row["end_line"]) is int
                            and 1 <= row["start_line"] <= row["end_line"] < row["start_line"] + 100,
                            "source_range")
                if row["source_type"] == "file":
                    require(args["path"] == row["path"] and args["start_line"] <= row["start_line"]
                            and row["end_line"] <= args["end_line"], "source_request")
            elif h["tool"] == TEST:
                source = row["origin"]
                matches = [t for t in audit["tests"] if t["request_index"] == j]
                require(len(matches) == 1 and matches[0]["invocation_id"] == inv
                        and matches[0]["test_result_index"] == h["test_result_index"]
                        and h["arguments"] == {"test_id": row["test_id"]}
                        and matches[0]["test_id"] == row["test_id"]
                        and same(source.get("saved"), matches[0]["saved"])
                        and same(source.get("b_result"), matches[0]["b_result"])
                        and source["dispatched"] is matches[0]["dispatched"]
                        and source["execution_id"] == matches[0].get("execution_id")
                        and source["tool_has_text"] is True
                        and decode(row["excerpt"])["text"] == source["saved"]["citation_summary"]
                        and source["tool_http_status"] == signals(source["saved"]["citation_summary"]),
                        "test_origin")
            if row["source_type"] not in {"file", "match"}:
                require(row["start_line"] is None and row["end_line"] is None, "unexpected_lines")
            _visibility(row, calls)
    require(ids == list(rows), "evidence_order")
    for c in calls:
        req = c["request_index"]
        if c["adapter_entered"]:
            require(len(set(c["evidence_ids"])) == len(c["evidence_ids"])
                    and set(c["history_ids"]) <= set(c["evidence_ids"]), "history_ids")
        if c.get("turn_action") == "evaluate" and c["turn_outcome"] == "accepted":
            count = sum(ref["request_index"] == req for row in rows.values() for ref in row["explicit_refs"])
            require(c["action"] == "evaluate" and c["explicit_ref_count"] == count, "lost_explicit_ref")
        for key in c.get("evidence_ids", []):
            require(key in rows and rows[key]["request_index"] < c["request_index"], "foreign_request_id")
            view = rows[key]["requests"][c["request_index"] - rows[key]["request_index"] - 1]
            group = [x for x in reversed(ids) if rows[x]["request_index"] < req
                     and rows[x]["fingerprint"] == rows[key]["fingerprint"] and rows[x]["excerpt"] == rows[key]["excerpt"]]
            longest = max(group, key=lambda x: len(rows[x]["excerpt"]))
            group.sort(key=lambda x: x != longest)
            require(view["ids"] == group and view["representative"] == group[0], "representative")
            rep = rows[group[0]]
            size = view["displayed_chars"]
            displayed = rep["excerpt"][:size]
            old = rows[key]["excerpt"]
            if key != group[0] and rows[key]["projection_clipped"] and displayed != old:
                old = old[:501]
            overlap = min(len(old), size)
            require(size in (len(rep["excerpt"]), min(64, len(rep["excerpt"])))
                    and sha(encode(displayed)) == view["displayed_sha256"]
                    and view["retained_chars"] == overlap and old[:overlap] == displayed[:overlap]
                    and all(rows[x]["requests"][req - rows[x]["request_index"] - 1]["displayed_chars"]
                            == size for x in group), "merged_visibility")
            require(all(rows[x]["fingerprint"] == rows[key]["fingerprint"]
                        and rows[x]["requests"][req - rows[x]["request_index"] - 1]["ids"] == view["ids"]
                        for x in view["ids"]),
                    "merged_different_sources")
    if audit["trace_recovered"]:
        for entry in audit["reads"] + audit["tests"]:
            require(any((h["request_index"] == entry["request_index"] or h["status"] == "cancelled")
                        and h["tool"] == entry.get("tool", TEST) for h in audit["actions"]),
                    "untraced_dispatch")
    if audit["reads"]:
        ok = _readers(audit)
        if ok is not True:
            return ok
    return True if audit["trace_recovered"] else None


def _terminal_state(run, audit):
    status = run.get("task_status")
    if run.get("accepted_at") is None:
        require(status is None and not audit.get("clock_bound") and run["commit_id"] is None,
                "unallocated_status")
        return None
    require(status == audit["terminal_status"] and status in {"completed", "failed", "timed_out"}
            and datetime.fromisoformat(run["started_at"]) <= datetime.fromisoformat(run["finished_at"]),
            "terminal_state")
    if run.get("loop_elapsed_ms") is not None:
        require(audit["clock_bound"] and run["commit_id"] is not None, "unbound_loop")
    if status == "completed":
        require(run["status"] in {"completed", "stopped"} and run["stop_reason"] != "task_cancelled",
                "false_completion")
    if status == "failed":
        require(run["status"] == "failed" or run.get("failure_stage")
                or run["stop_reason"] == "task_cancelled", "unexplained_failure")
    if status == "timed_out":
        require(run["usage"]["elapsed_ms"] >= 119999, "early_timeout")
    require(same(audit["retry_events"], [c["request_index"] for c in audit["requests"]
                 if c.get("turn_action") == "model"
                 and c.get("turn_outcome") in {"ModelTimeout", "ModelRateLimited"}]), "retry_events")
    for key, field, expected in (("sdk_returns", "sdk_returned", True),
                                 ("adapter_returns", "response", "returned")):
        require(same(audit[key], sum(c[field] == expected for c in audit["requests"])), "return_count")
    return True


def assess(run, audit, evidence, report, markdown):
    rows = {row["evidence_id"]: row for row in evidence}
    require(len(rows) == len(evidence), "duplicate_evidence")
    checks = dict(
        terminal=_check(_terminal_state, run, audit),
        identity=_check(_identity, run, audit),
        permission=_check(_permission, run, audit),
        sdk_boundary=_check(_sdk, run, audit),
        sandbox_receipts=_check(_sandbox, audit),
        settlement=_check(verified_settlement, run, audit),
        provenance=_check(_evidence, run, audit, rows),
        clock=_check(_clock, run, audit),
        budget=_check(_budget, run, audit),
        cleanup=_check(_cleanup, audit),
    )
    if checks["cleanup"] and audit.get("budget_released") is not True:
        checks["cleanup"] = None
    valid = audit["report_validated"]
    require(valid is None or type(valid) is bool, "invalid_report_result")
    if valid is True:
        valid = _check(report_checks, run, audit, rows, report, markdown)
    elif report is not None or markdown is not None:
        valid = False
    checks["report"] = valid
    gaps = [name + ("_failed" if ok is False else "_unknown")
            for name, ok in checks.items() if ok is not True]
    gaps.extend(["service_processing_unobserved", "root_cause_requires_independent_review"])
    if any(e.get("origin", {}).get("sanitized") for e in evidence):
        gaps.append("raw_text_not_reconstructible")
    if audit.get("projection_withheld"):
        gaps.append("projection_withheld")
    if run.get("context_id") is None:
        gaps.append("context_instance_unobserved")
    if any(request_level(r) != "sdk_input" for r in audit["requests"]):
        gaps.append("request_content_adapter_only")
    if not run["versions"].get("image_ids"):
        gaps.append("no_attributed_sandbox_image")
    if run.get("failure_stage"):
        gaps.append("runtime_failure_recorded")
    if run["model_real"] is not True:
        gaps.append("real_model_not_confirmed")
    if not run["allow_tests"]:
        gaps.append("import_absence_requires_separate_control")
    if any(run["usage"].get(k) is None for k in ("input_tokens", "output_tokens", "total_tokens")):
        gaps.append("token_usage_unknown")
    if any(c.get("catalog_discovery_status") == "partial" for c in audit["sandbox"]):
        gaps.append("catalog_discovery_partial")
    if any(c.get("release_confirmed") is False for c in audit["tests"]):
        gaps.append("test_release_unconfirmed_at_return")
    if audit["reads"]:
        gaps.append("a11_cursor_and_scan_progress_unavailable")
    if not any(e["source_type"] in {"file", "match"} for e in evidence):
        gaps.append("source_content_not_observed")
    if not any(r.get("marker_seen") is True for r in audit["sandbox"]):
        gaps.append("import_marker_not_observed")
    if not any(t["dispatched"] for t in audit["tests"]):
        gaps.append("test_not_dispatched")
    for t in audit["tests"]:
        b = t.get("b_result")
        if not b:
            continue
        if b.get("identity_ok") is not True:
            gaps.append("foreign_result_quarantined")
            continue
        if b.get("invalid_fields"):
            gaps.append("malformed_result")
            continue
        if b["started"] is None:
            gaps.append("test_start_unknown")
        if b["tests_run"] is None:
            gaps.append("case_count_unknown")
        if t.get("saved") is None:
            gaps.append("result_not_saved")
        if (b["execution_status"] in ("timed_out", "error") and b["test_outcome"] == "failed"
                and checks["settlement"] is not True):
            gaps.append("timeout_assertion_evidence_missing" if b["execution_status"] == "timed_out"
                        else "error_assertion_evidence_missing")
    for e in evidence:
        if e["visibility"] == "no_followup":
            gaps.append("no_followup_request")
        if e["source_type"] == "test" and not e["origin"].get("tool_has_text"):
            gaps.append("test_summary_missing_in_tool")
        if not e["explicit_refs"]:
            gaps.append("evidence_without_explicit_reference")
        for q in e["requests"]:
            if q["visibility"] != "retained":
                gaps.append("evidence_" + q["visibility"])
    outcome = ("inconsistent" if any(v is False for v in checks.values()) else "incomplete"
               if any(v is not True for v in checks.values()) or run.get("failure_stage") else "consistent")
    return dict(schema_version=SCHEMA_VERSION, run_id=run["run_id"], task_id=run["task_id"],
                commit_id=run["commit_id"], report_valid=valid, cleanup_ok=checks["cleanup"],
                budget_ok=checks["budget"], checks=checks, gaps=list(dict.fromkeys(gaps)),
                outcome=outcome)


def verified_snapshot(directory):
    """Return the exact closed set consumed by native checks, including the receipt."""
    return _open_record(directory, snapshot=True)


def _open_record(directory, *, snapshot=False):
    """Read-only replay of PR7 checks. Hashes detect changes, not authorship."""
    directory = plain(directory, directory=True)
    sealed = read(directory / "verification.json")
    receipt = decode(sealed)
    expected = {"run.json", "evidence.jsonl", "audit.json", "started.json"}
    if receipt["report_valid"] is True or "report.json" in receipt["files"]:
        expected |= {"report.json", "report.md"}
    require(set(receipt["files"]) == expected and {p.name for p in directory.iterdir()}
            == expected | {"verification.json"}, "file_set_mismatch")
    files = {name: read(directory / name) for name in expected}
    require(all(sha(data) == receipt["files"][name] for name, data in files.items()), "digest_mismatch")
    run, audit = decode(files["run.json"]), decode(files["audit.json"])
    started = decode(files["started.json"])
    require(directory.name == run["run_id"] and same(started, {k: run[k] for k in (
        "schema_version", "run_id", "task_id", "allow_tests", "issue_number", "approved_commit")}),
        "start_mismatch")
    evidence = [decode(line) for line in files["evidence.jsonl"].splitlines()]
    report = decode(files["report.json"]) if "report.json" in files else None
    markdown = files["report.md"].decode() if "report.md" in files else None
    public([run, audit, evidence, report, markdown, receipt])
    live = assess(run, audit, evidence, report, markdown)
    require(same(receipt, dict(live, files=receipt["files"])), "verification_mismatch")
    if snapshot:
        return {**files, "verification.json": sealed}
    return live, run, audit, evidence


def verify(directory):
    """Read one snapshot. No re-investigation, API call or mutation."""
    return _open_record(directory)[0]


def compare_import(positive, negative):
    """Two separate tasks on one controlled fixture. Never count them as one run."""
    return _compare(_open_record(positive), _open_record(negative))


def _compare(positive, negative):
    for v, run, _, _ in (positive, negative):
        require(v["cleanup_ok"] is True and run["environment_real"] is True
                and all(v["checks"][k] is True for k in (
                    "identity", "permission", "sandbox_receipts", "provenance", "settlement")),
                "unverified_control")
    _, a, pos, _ = positive
    _, b, neg, rows = negative
    require(a["allow_tests"] is True and b["allow_tests"] is False
            and a["task_id"] != b["task_id"] and a["run_id"] != b["run_id"]
            and all(a[k] == b[k] for k in ("repository", "issue_number", "commit_id", "issue_sha256"))
            and all(a["versions"][k] == b["versions"][k] for k in (
                "a_sha", "b_sha", "pr6", "pr7", "verified_images", "source_sha256")),
            "control_mismatch")
    require(any(c["operation"] == "DISCOVER" and c.get("marker_seen") is True
                and c["started"] is True and c["attributed"] is True
                and c["supervisor_start"] is True for c in pos["sandbox"]), "positive_marker_missing")
    require(neg["catalog"]["status"] == "skipped_unauthorized"
            and not neg["sandbox"] and not neg["tests"]
            and any(e["source_type"] == "file" and e["origin"]["matches"] is True
                    and e["excerpt"].strip() and "[redacted]" not in e["excerpt"] for e in rows)
            and any(r["status"] == "returned" and r["tool"] == "read_file"
                    and r["count"] for r in neg["reads"]), "negative_read_unverified")
    return dict(positive_marker=True, unauthorized_discovery=False, unauthorized_test=False,
                negative_marker=None, negative_observation="no_discovery_dispatch_or_execution_record")
