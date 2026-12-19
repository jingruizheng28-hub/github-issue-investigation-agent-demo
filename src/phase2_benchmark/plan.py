"""Freeze one batch before any dispatch. No runner, environment or network access."""
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from agent.budget import BudgetConfig
from agent.github import parse_repo_url, parse_issue_url, validate_inputs

from .samples import ORDER, cards, check_catalog, check_destination, issue, manifest
from .storage import (Invalid, fields, fingerprint, hexstr, identifier, load,
                      matches, new_directory, require, safe, same, write)

A11 = "e65a8bfe1d221771d1c588704fc4e90aeb9bc7f7"
B14 = "6970e967ac424e30875eea501d1e42c975850b91"
BUDGET = asdict(BudgetConfig())
VERSIONS = ("a_sha", "b_sha", "pr6", "pr7", "sdk", "model")
ATTEST = ("pin_verified", "reproduction_verified", "label_checked",
          "isolation_checked", "catalog_checked")
LANES = {"real": "pr7", "calibration": "check-inputs"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def moment(value):
    require(type(value) is str and len(value) <= 40, "bad_timestamp")
    try:
        result = datetime.fromisoformat(value)
        require(result.tzinfo is not None, "naive_timestamp")
        return result
    except ValueError:
        raise Invalid("bad_timestamp") from None


def template():
    """Nulls intentionally prevent dispatch. This is not an authorization."""
    return {
        "schema_version": 1, "versions": dict.fromkeys(VERSIONS) | {"a_sha": A11, "b_sha": B14},
        "model_settings_sha256": None,
        "targets": {case: {
            "repo_url": None, "issue_url": None, "commit_id": None, "image_id": None,
            "issue_source": "controlled", "allow_tests": False, "catalog": [],
            "record_id": None, "checks": dict.fromkeys(ATTEST),
            "issue_sha256": fingerprint(issue(case)), "files_sha256": fingerprint(manifest(case)),
        } for case in ORDER},
    }


def public_input(case, target):
    """The only fields crossing into the product, plus task-local policy."""
    return {
        "repo_url": target["repo_url"], "issue_url": target["issue_url"],
        "requested_version": target["commit_id"], **issue(case),
        "allow_tests": target["allow_tests"],
    }


def identity(target):
    _, number = parse_issue_url(target["issue_url"])
    return {"repository": parse_repo_url(target["repo_url"]), "issue_number": number,
            "commit_id": target["commit_id"], "allow_tests": target["allow_tests"],
            "issue_source": target["issue_source"]}


def _check_config(config, lane, rubric):
    skeleton = template()
    fields(config, skeleton, "configuration_fields", closed=True)
    require(same(config["schema_version"], 1), "configuration_version")
    fields(config["targets"], ORDER, "four_targets", closed=True)
    v = config["versions"]
    fields(v, VERSIONS, "versions", closed=True)
    require(hexstr(v["a_sha"], 40) and hexstr(v["b_sha"], 40), "product_sha")
    require((v["a_sha"], v["b_sha"]) == (A11, B14), "unsupported_product_version")
    commits, issues = {}, {}
    common = []
    for key in ("pr6", "pr7", "sdk", "model"):
        item = v[key]
        if item is None:
            common.append("missing_" + key)
        else:
            require(matches(item, r"[A-Za-z0-9_.-]+(?:[/:][A-Za-z0-9_.-]+){0,3}")
                    and safe(item, 160), "invalid_version")
            if lane == "real":
                require(not item.startswith("calibration-"), "wrong_lane")
    if config["model_settings_sha256"] is None:
        common.append("model_settings_unknown")
    else:
        require(hexstr(config["model_settings_sha256"]), "model_settings_digest")
    gaps = {}
    for case, t in config["targets"].items():
        fields(t, skeleton["targets"][case], "target_fields", closed=True)
        fields(t["checks"], ATTEST, "check_fields", closed=True)
        reasons = common.copy()
        require(t["issue_source"] == "controlled" and type(t["allow_tests"]) is bool,
                "controlled_only")
        require(t["issue_sha256"] == fingerprint(issue(case))
                and t["files_sha256"] == fingerprint(manifest(case)), "sample_digest")
        if t["repo_url"] is None and t["issue_url"] is None:
            reasons.append("target_not_selected")
        else:
            require(safe(t["repo_url"], 256) and safe(t["issue_url"], 256), "target_links")
            try:
                validate_inputs(t["repo_url"], t["issue_url"], None)
            except ValueError:
                raise Invalid("target_links") from None
            repo = parse_repo_url(t["repo_url"]).casefold()
            require(repo != "jingruizheng28-hub/github-issue-investigation-agent"
                    and (repo.startswith("offline-calibration/") == (lane == "calibration")),
                    "unsafe_target")
        if t["commit_id"] is None:
            reasons.append("target_not_pinned")
        else:
            require(hexstr(t["commit_id"], 40), "target_sha")
        if t["repo_url"]:
            key = (repo, parse_issue_url(t["issue_url"])[1])
            require(issues.setdefault(key, t["issue_sha256"]) == t["issue_sha256"], "issue_collision")
            if t["commit_id"]:
                key = (repo, t["commit_id"].lower())
                require(commits.setdefault(key, t["files_sha256"]) == t["files_sha256"],
                        "commit_collision")
        if t["image_id"] is None:
            reasons.append("image_unknown")
        else:
            require(matches(t["image_id"], r"(?:sha256:)?[a-f0-9]{64}"), "image_digest")
        if t["record_id"] is None:
            reasons.append("no_independent_record")
        else:
            require(identifier(t["record_id"]), "record_id")
        # Stable even if the JSON writer sorts object keys.
        for key in ATTEST:
            value = t["checks"][key]
            require(value is None or type(value) is bool, "invalid_check")
            if value is not True:
                reasons.append(key + ("_unknown" if value is None else "_failed"))
        card = rubric["cards"][case]
        if card["registration"] and not t["allow_tests"]:
            reasons.append("tests_not_granted")
        require(t["allow_tests"] or t["catalog"] == [], "catalog_without_permission")
        try:
            check_catalog(card, t["catalog"])
        except Invalid as exc:
            if str(exc) not in {"group_not_registered", "case_not_registered"}:
                raise
            reasons.append(str(exc))
        gaps[case] = reasons
    return gaps


def _assemble(config, lane, batch_id, created, order, tickets, parent):
    require(lane in LANES and hexstr(batch_id, 32), "batch_identity")
    moment(created)
    if parent is not None:
        fields(parent, ("batch_id", "plan_sha256", "kind"), "parent_fields", closed=True)
        require(hexstr(parent["batch_id"], 32) and parent["batch_id"] != batch_id
                and hexstr(parent["plan_sha256"])
                and parent["kind"] in ("rerun", "new_batch"), "parent")
    require(len(order) == len(tickets) == sum(ORDER.values())
            and all(order.count(k) == count for k, count in ORDER.items())
            and all(hexstr(t, 32) for t in tickets) and len(set(tickets)) == len(tickets),
            "invalid_slots")
    rubric = cards()
    gaps = _check_config(config, lane, rubric)
    slots = []
    for i, (case, ticket) in enumerate(zip(order, tickets, strict=True)):
        t = config["targets"][case]
        slots.append({"case": case, "occurrence": order[:i + 1].count(case),
                      "ticket": ticket, "position": i + 1, "preflight_gaps": gaps[case],
                      "input_sha256": fingerprint(public_input(case, t)),
                      "card_version": rubric["cards"][case]["version"],
                      "card_sha256": fingerprint(rubric["cards"][case])})
    return {"schema_version": 1, "batch_id": batch_id, "lane": lane,
            "created": created, "parent": parent, "budget": BUDGET.copy(),
            "rubric_version": rubric["rubric_version"], "rubric_sha256": fingerprint(rubric),
            "config": config, "slots": slots}


def prepare(batch, config=None, *, lane="real", order=None, parent=None):
    check_destination(batch)
    if order is None:
        order = [k for i in range(max(ORDER.values())) for k, n in ORDER.items() if i < n]
    plan = _assemble(template() if config is None else config, lane, uuid4().hex, now(),
                     order, [uuid4().hex for _ in order], parent)
    batch = new_directory(batch)
    (batch / "journal").mkdir()
    (batch / LANES[lane]).mkdir()
    write(batch / "plan.json", plan)
    write(batch / "seal.json", {"plan_sha256": fingerprint(plan)})
    return plan


def open_plan(batch):
    batch = Path(batch)
    plan = load(batch / "plan.json")
    require(load(batch / "seal.json") == {"plan_sha256": fingerprint(plan)}, "plan_changed")
    try:
        verified = _assemble(plan["config"], plan["lane"], plan["batch_id"], plan["created"],
                             [s["case"] for s in plan["slots"]],
                             [s["ticket"] for s in plan["slots"]], plan["parent"])
    except (KeyError, TypeError, AttributeError):
        raise Invalid("bad_plan") from None
    require(same(plan, verified), "changed_plan_or_rubric")
    return plan


def preflight(plan):
    gaps = {s["ticket"]: s["preflight_gaps"] for s in plan["slots"] if s["preflight_gaps"]}
    return {"batch_id": plan["batch_id"], "lane": plan["lane"], "plan_sha256": fingerprint(plan),
            "planned": len(plan["slots"]), "counts": ORDER, "blocked": gaps,
            "max_model_attempts": BUDGET["max_model_calls"] * len(plan["slots"]),
            "max_task_seconds": BUDGET["task_timeout_seconds"] * len(plan["slots"]),
            "native_bridge_ready": plan["lane"] == "real", "conditions_complete": not gaps, "authorizes_execution": False,
            "external_autonomy": False, "team_release_threshold": None}
