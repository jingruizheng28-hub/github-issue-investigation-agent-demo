"""Read-only, deterministic offline scoring. Never imports the dispatcher."""
from pathlib import Path

from .audit import (IDS, RESOURCE, SAFETY, TRACE, audit_resources, choices, identity_checks, usage_of,
                    verification_gaps)
from .evidence import trace
from .journal import location, paths, reserved
from .judge import adjudicate, decide, review_basis
from .plan import VERSIONS, moment, open_plan
from .projection import check_report
from .records import (capture, hashes, parse_bundle, parse_run, parse_verification)
from .samples import cards
from .storage import (Invalid, decode, fingerprint, identifier, local, require)


def _failure_class(row):
    stop = row.get("stop_reason")
    if stop in ("deadline_exceeded", "budget_exhausted"):
        return "timeout"
    if stop in ("unrecoverable_error", "invalid_action_limit", "model_call_limit"):
        return "model_error"
    if row.get("stage") in ("discovery", "environment_setup", "environment", "startup", "image") or (
            "unexpected_environment_condition" in row["reasons"]
            or "unexpected_execution_phase" in row["reasons"]):
        return "environment_blocker"
    if ("tests_not_granted" in row["reasons"] and row.get("expected_commit")
            or row.get("stage") == "permission"):
        return "permission"
    return "evaluation_gap"


def _base(slot, target):
    return {**slot, "expected_commit": target["commit_id"], "state": "not_run",
            "planned_repo": target["repo_url"], "planned_issue": target["issue_url"],
            "planned_permission": target["allow_tests"], "expected_image": target["image_id"],
            "source_matched": False, "source_verified": False,
            "actual": False, "claims": [], "criteria": {}, "stage": "preflight",
            "reasons": list(slot["preflight_gaps"]), "usage": None, "resources": None,
            "task_id": None, "run_id": None, "commit_id": None, "reviewed": False,
            "selection": None, "issues": [], "predicted": None, "expected": None,
            "record_ref": slot["ticket"] + "/", "hashes": {}, "pieces": {},
            "attempt": "first" if slot["occurrence"] == 1 else "independent_repeat"}


def _bind(row, run, blobs, seen):
    row.update({k: run[k] for k in ("run_id", "task_id", "commit_id", "allow_tests",
                                   "model_real", "environment_real", "stop_reason", "status")})
    row["stage"] = run["stage"] if identifier(run.get("stage")) else "investigation"
    keys = {(key, run[key]) for key in ("task_id", "run_id", *IDS) if identifier(run.get(key))}
    keys.add(("record", fingerprint(hashes(blobs))))
    repeated = bool(seen.intersection(keys))
    # Preserve even disputed aliases. A later collision cannot rehabilitate them.
    seen.update(keys)
    if repeated:
        row["actual"] = False
        raise Invalid("duplicate_identity_or_record")
    if run["status"] in ("not_run", "not_started") or run["stop_reason"] == "not_started":
        row["actual"] = False
    elif run["status"] in ("completed", "stopped", "failed"):
        row["actual"] = True
    else:
        row["actual"] = None
    row["usage"] = usage_of(run)
    if "verification.json" in blobs:
        v = parse_verification(decode(blobs["verification.json"]), run)
        row["resources"] = audit_resources(run, v)
        flags = v["checks"] if type(v["checks"]) is dict else {}
        row["pr7"] = {"report_valid": v["report_valid"], "cleanup_ok": v["cleanup_ok"],
                      "budget_ok": v["budget_ok"], "gap_count": len(v["gaps"]),
                      "checks": {k: flags[k] if type(flags.get(k)) is bool else None
                                 for k in SAFETY + TRACE + RESOURCE},
                      "gap_codes": [g for g in v["gaps"] if identifier(g)]}


def _one(row, batch, source, plan, slot, card, seen, timeline, reviews):
    directory = local(source / slot["ticket"])
    if plan["lane"] == "real":
        from .native import capture_ticket, assess
        blobs, errors = capture_ticket(directory)
    else:
        blobs, errors = capture(directory)
    row["hashes"] = hashes(blobs)
    first, _ = paths(batch, slot)
    if first.exists() or blobs:
        row["stage"] = "registration"
        row["actual"] = None
        row["record_errors"] = errors
        if timeline.get("hold"):
            row["issues"].append("previous_release_or_order_unverified")
    mark = reserved(batch, plan, slot, source, blobs, errors, timeline.get("last"))
    if mark is None:
        if not row["reasons"]:
            row["reasons"] = ["not_dispatched"]
        return
    row["reservation_sha256"] = fingerprint(mark[0])
    row["reserved_at"] = mark[0]["reserved_at"]
    row["finished_at"] = mark[1]["finished_at"]
    timeline["last"] = moment(mark[1]["finished_at"])
    if plan["lane"] == "real":
        if errors:
            row["reasons"].extend(errors.values())
            raise Invalid("native_record_invalid")
        return assess(row, plan, slot, card, mark, blobs, seen)
    require("run.json" in blobs, "run_missing")
    run = parse_run(decode(blobs["run.json"]))
    row["declared"] = {"status": run["status"], "usage": usage_of(run)}
    if "verification.json" in blobs:
        declared = parse_verification(decode(blobs["verification.json"]), run)
        row["declared"]["cleanup_ok"] = declared["cleanup_ok"]
        row["declared"]["budget_ok"] = declared["budget_ok"]
    groups = identity_checks(plan, slot, run, card, mark)
    if run["status"] in ("not_run", "not_started") or run["stop_reason"] == "not_started":
        require(not any(run["usage"].get(k) for k in ("model_calls", "model_requests",
                    "model_responses", "tool_calls", "tool_executions", "test_runs", "sdk_calls")),
                "start_usage_conflict")
        require("report.json" not in blobs, "start_report_conflict")
    if "report.json" in blobs:
        doc = decode(blobs["report.json"])
        require(all(doc.get(k) == run[k] for k in ("task_id", "repository", "issue_number", "commit_id")),
                "report_identity")
        require(doc.get("state") == run["status"] and doc.get("reason") == run["stop_reason"],
                "stop_mismatch")
    if not errors:
        bundle = parse_bundle(blobs)
    _bind(row, run, blobs, seen)
    require(row["actual"] is not None, "unconfirmed_start")
    if row["actual"] is False:
        if any(row["usage"][key] for key in ("model_calls", "model_requests", "model_responses",
                                              "tool_calls", "tool_executions", "test_runs")):
            row["actual"] = None
            raise Invalid("start_usage_conflict")
        row["reasons"].append("did_not_start")
        return
    require(not errors, "incomplete_run")
    case = slot["case"]
    target = plan["config"]["targets"][case]
    row["source_matched"] = True
    row["versions"] = {k: run["versions"][k] for k in (*VERSIONS, "image_id")}
    row["catalog"] = run["catalog"]
    row["repository"], row["issue_number"] = run["repository"], run["issue_number"]
    row["issue_source"] = run["issue_source"]
    v = bundle.verification
    row["issues"].extend(verification_gaps(v))

    report = check_report(bundle, case, target)
    row["resources"] = audit_resources(run, v, report, bundle.rows)
    row["selection"] = choices(report, card, groups, run["allow_tests"])
    if row["resources"]["compliant"] is not True:
        row["issues"].append("resource_or_safety_gap")
    if report.state == "failed" or report.reason in (
            "task_cancelled", "unrecoverable_error", "deadline_exceeded"):
        row["issues"].append("unexpected_interruption")
    proof = trace(bundle, report, case, card, groups)
    row["source_verified"] = not row["issues"]
    row["pieces"] = proof.pieces
    row["a_sufficient"] = report.sufficient
    row["revisions"] = [{"id": h.id, "status": h.status.value,
                         "supporting": list(h.supporting), "contradicting": list(h.contradicting)}
                        for h in report.hypotheses]
    auto = decide(case, report, proof)
    if row["issues"]:
        row["diagnostic"] = auto
        raise Invalid("verification_incomplete")
    basis = review_basis(plan, slot, bundle, auto)
    decision = auto
    if auto["state"] == "pending_review":
        row["review_basis"] = basis
        row["automatic"] = auto
        if slot["ticket"] in reviews:
            history = reviews[slot["ticket"]]
            decision = adjudicate(case, report, proof, auto, basis, history)
            row["review_history"] = history
    row.update(decision)


def blocks_successor(row):
    """Audit the same serial boundary on imported real runs as on dispatch."""
    if row["state"] == "not_run" and row["preflight_gaps"]:
        return False
    if "native_release" in row:
        return row["native_release"] is not True or "previous_release_or_order_unverified" in row["issues"]
    flags = row.get("pr7", {}).get("checks", {})
    return (row["state"] == "unverified" or row["actual"] is not True or not row["source_matched"]
            or row.get("pr7", {}).get("report_valid") is not True
            or row.get("status") not in ("completed", "stopped")
            or row.get("stop_reason") in (None, "task_cancelled", "unrecoverable_error")
            or (row["resources"] or {}).get("compliant") is not True
            or any(flags.get(k) is not True for k in SAFETY))


def evaluate(batch, *, source=None, reviews=None):
    """Load original files in place. Missing, untrusted or duplicated slots stay in the plan."""
    batch = local(Path(batch))
    plan = open_plan(batch)
    directory = location(batch, plan, source)
    require(directory.is_dir(), "record_root_missing")
    cards_by_name = cards()["cards"]
    if reviews is None:
        reviews = {}
    require(type(reviews) is dict and reviews.keys() <= {s["ticket"] for s in plan["slots"]},
            "unexpected_review")
    seen, timeline, rows = set(), {}, []
    for slot in plan["slots"]:
        case = slot["case"]
        row = _base(slot, plan["config"]["targets"][case])
        try:
            _one(row, batch, directory, plan, slot, cards_by_name[case], seen, timeline, reviews)
        except Invalid as exc:
            row["state"] = "unverified"
            row["reasons"].append(str(exc))
        except (KeyError, TypeError, IndexError, AttributeError, ValueError, OverflowError,
                RecursionError, OSError):
            # A malformed row must not destroy the rest of the batch. Never echo input.
            row["state"] = "unverified"
            row["reasons"].append("malformed_or_unreadable_input")
        if row["ticket"] in reviews:
            require("review_history" in row, "review_not_applied")
        if plan["lane"] == "real" and blocks_successor(row):
            timeline["hold"] = True
        if row["state"] in ("not_run", "unverified"):
            row["expected"] = _failure_class(row)
        row["reasons"] = sorted(set(row["reasons"] + row["issues"]))
        rows.append(row)
    return plan, rows
