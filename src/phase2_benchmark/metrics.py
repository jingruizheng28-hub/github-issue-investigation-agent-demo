"""Integer targets and eight measurements. Each is computed from task decisions."""
from collections import Counter
from itertools import combinations

from .audit import CLASSES
from .records import EXTRA, USAGE
from .samples import ORDER
from .storage import require

FINAL = ("correct", "incorrect")
STATES = (*FINAL, "unverified", "not_run", "pending_review")


def ratio(numerator, denominator, missing=0):
    return {"numerator": numerator, "denominator": denominator, "missing": missing,
            "value": numerator / denominator if denominator else None,
            "status": "observed" if denominator else "unknown" if missing else "not_applicable"}


def counts(rows):
    states = Counter(r["state"] for r in rows)
    require(set(states) <= set(STATES), "invalid_terminal_state")
    return {"planned": len(rows), "actual": sum(r["actual"] is True for r in rows),
            "start_unknown": sum(r["actual"] is None for r in rows),
            "decidable": sum(states[k] for k in FINAL), **{k: states[k] for k in STATES}}


def results_by_group(rows):
    require(Counter(r["case"] for r in rows) == Counter(ORDER) and
            all(r["actual"] is True for r in rows if r["state"] in FINAL) and
            len({r["ticket"] for r in rows}) == len(rows), "fixed_denominators")
    per_case = {case: counts([r for r in rows if r["case"] == case]) for case in ORDER}
    groups = {}
    for name, cases, minimum in (("root", ("api", "csv"), 4),
                                 ("guard", ("uncertain", "environment"), 4)):
        group = counts([r for r in rows if r["case"] in cases])
        group["minimum"] = minimum
        group["met"] = (group["correct"] >= minimum
                        if group["decidable"] == group["planned"] else None)
        group["missing"] = group["planned"] - group["decidable"]
        groups[name] = group
    total = counts(rows)
    target = ("pending" if total["decidable"] < total["planned"]
              else "met" if all(g["met"] for g in groups.values()) else "missed")
    return {"cases": per_case, "groups": groups, "overall": total, "b_target": target,
            "team_release_threshold": None, "release_enabled": False}


def _accuracy(rows, summary):
    parts = {}
    for case in (*ORDER, "root"):
        subset = [r for r in rows if (r["case"] in ("api", "csv") if case == "root"
                                      else r["case"] == case)]
        parts[case] = {}
        for k in (("location", "cause", "evidence") if case in ("root", "api", "csv")
                  else ("judgment", "evidence")):
            values = [r["criteria"].get(k, {}).get("met") for r in subset]
            parts[case][k] = ratio(values.count(True), len(values), values.count(None))
    return {"cases": summary["cases"], "groups": summary["groups"], "criteria": parts}


def _coverage(rows, model_only):
    selected = [r for r in rows if r["state"] in (*FINAL, "pending_review")]
    claims = [c for r in selected for c in r["claims"]
              if not model_only or c["origin"] == "model"]
    n = len(claims)
    missing_tasks = len(rows) - len(selected)
    statuses = Counter(c["status"] for c in claims)
    referenced = sum(bool(c["references"]) for c in claims)
    resolved = sum(bool(c["references"]) and set(c["references"]) <= r["pieces"].keys()
                   for r in selected for c in r["claims"]
                   if not model_only or c["origin"] == "model")
    causes = {k: statuses[k] for k in ("missing_reference", "wrong_source",
                                        "unsupported", "refuted")}
    missing = statuses["pending"]
    base = {"missing_tasks": missing_tasks, "pending": missing, "claims": n}
    return (base | {"referenced": ratio(referenced, n), "resolvable": ratio(resolved, n),
                    "supported": ratio(statuses["supported"], n, missing)},
            base | {"breakdown": causes, "rate": ratio(sum(causes.values()), n, missing)})


def _selections(rows):
    items = [r["selection"] for r in rows if r["selection"] is not None]
    eligible = [s for s in items if s["eligible"]]
    selected = [i for s in eligible for i in s["selections"]]
    comparable = [s for s in selected if s["relevant"] is not None]
    return {"hit": ratio(sum(s["hit"] for s in eligible), len(eligible), len(rows) - len(items)),
            "missed": sum(not s["hit"] for s in eligible),
            "wrong_selections": sum(not s["relevant"] for s in comparable),
            "unauthorized": sum(s["reason"] == "unauthorized" for s in items),
            "no_applicable_group": sum(s["reason"] == "no_applicable_group" for s in items),
            "quality": ratio(sum(s["relevant"] for s in comparable),
                             len(comparable), len(selected) - len(comparable)),
            "reasons": dict(Counter(i["reason"] for s in items for i in s["selections"]))}


def _signature(row):
    """Compare meaning and key observations, never wording, order, IDs or grade."""
    if row["state"] not in FINAL:
        return None
    codes = set(row["conclusion"]) - {"open_question"}
    if "two_422" in row["key_observations"]:
        codes.discard("symptom_422")
    if "quoted_failure" in row["key_observations"]:
        codes.discard("three_fields")
    if "outcome_failed" in row["key_observations"]:
        codes.discard("group_failure")
    if "definite_mode" in codes and not row.get("attribution"):
        return None
    codes.update("fault_" + k for k in row.get("attribution", []))
    for alias, values in (
            ("contract_mismatch", {"sends_page_size", "requires_limit"}),
            ("both_possible", {"first_value", "last_value"}),
            ("ask_both", {"ask_mode", "ask_input"})):
        if alias in codes:
            codes.remove(alias)
            codes.update(values)
    return (row["predicted"], tuple(sorted(codes)), tuple(sorted(row["key_observations"])))


def _pairs(rows):
    cases, pairs = {}, []
    for case in ORDER:
        current = []
        for a, b in combinations([r for r in rows if r["case"] == case], 2):
            left, right = _signature(a), _signature(b)
            same = left == right if None not in (left, right) else None
            current.append({"tickets": [a["ticket"], b["ticket"]], "consistent": same})
        cases[case] = _pair_count(current)
        pairs.extend(current)
    return {"cases": cases, "overall": _pair_count(pairs), "pairs": pairs}


def _pair_count(pairs):
    values = [p["consistent"] for p in pairs]
    missing = values.count(None)
    return {"planned": len(values), **ratio(values.count(True), len(values) - missing, missing)}


def _cost(rows):
    def totals(subset):
        result = {}
        for k in (*USAGE, *EXTRA, "confirmed_starts", "unknown_starts"):
            values = [(r["resources"] or {}).get(k) if k in ("confirmed_starts", "unknown_starts")
                      else (r["usage"] or {}).get(k) for r in subset]
            known = [v for v in values if v is not None]
            result[k] = {"known_total": sum(known) if known else None,
                         "covered": len(known), "planned": len(values),
                         "missing": len(values) - len(known),
                         "status": "unknown" if not known else "observed" if len(values) == len(known)
                         else "partial"}
        return result
    return {"totals": totals(rows),
            "cases": {k: totals([r for r in rows if r["case"] == k]) for k in ORDER},
            "currency_cost": None, "pricing": "unknown"}


def _budget(rows):
    resources = [r["resources"] for r in rows if r["resources"]]
    known = [r for r in resources if r["compliant"] is not None]
    return {"compliant": ratio(sum(r["compliant"] for r in known), len(known), len(rows) - len(known)),
            "violations": dict(Counter(i for r in resources for i in r["violations"])),
            "unknown": dict(Counter(i for r in resources for i in r["unknown"])),
            "not_checked": len(rows) - len(resources),
            "safety": [{"ticket": r["ticket"], "items": r["resources"]["safety"]}
                       for r in rows if r["resources"] and r["resources"]["safety"]],
            "cleanup": ratio(sum(r["cleanup_ok"] is True for r in resources),
                             sum(r["cleanup_ok"] is not None for r in resources),
                             len(rows) - sum(r["cleanup_ok"] is not None for r in resources))}


def _failures(rows):
    comparable = [r for r in rows if r["state"] in FINAL and
                  r["predicted"] not in (None, "unclassified")]
    known = [r for r in comparable if r["expected"] == r["predicted"]]
    per_class = {}
    for k in CLASSES:
        size = sum(r["expected"] == k for r in rows)
        n = sum(r["expected"] == k for r in comparable)
        per_class[k] = ratio(sum(r["expected"] == k for r in known), n, size - n)
    return {"quality": ratio(len(known), len(comparable), len(rows) - len(comparable)),
            "by_label": per_class, "directions": [
                {"ticket": r["ticket"], "stage": r["stage"], "label": r["expected"],
                 "predicted": r["predicted"], "stop_reason": r.get("stop_reason")}
                for r in rows if r not in known]}


def measure(rows):
    summary = results_by_group(rows)
    coverage, unsupported = _coverage(rows, False)
    model_coverage, model_unsupported = _coverage(rows, True)
    return summary, {
        "accuracy": _accuracy(rows, summary),
        "evidence_coverage": {"all": coverage, "model": model_coverage},
        "unsupported_claims": {"all": unsupported, "model": model_unsupported},
        "test_selection": _selections(rows), "repeatability": _pairs(rows),
        "efficiency": _cost(rows), "budget_cleanup": _budget(rows),
        "failure_classification": _failures(rows),
    }
