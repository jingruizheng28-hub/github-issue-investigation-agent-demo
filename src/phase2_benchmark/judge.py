"""Independent per-investigation decision. Never infer performance from A's stop flag."""
from collections import defaultdict

from .claims import BY_CODE, MODES, is_question, key_for, parse
from .storage import fields, fingerprint, identifier, require, safe, same


CORE = {
    "api": {"sender", "receiver", "two_422"},
    "csv": {"splitter", "quoted_failure"},
    "uncertain": set(MODES.split()),
    "environment": {"status_error", "outcome_inconclusive"},
}
POSITION = {"api": "sender", "csv": "splitter"}
LABELS = {"api": "product_assertion", "csv": "product_assertion",
          "uncertain": "insufficient_evidence", "environment": "environment_blocker"}


def _meaning(case, codes):
    if case == "api":
        return ("contract_mismatch" in codes or {"sends_page_size", "requires_limit"} <= codes)
    if case == "csv":
        return {"splits_every_comma", "quoted_is_delimiter"} <= codes
    if case == "uncertain":
        return ("uncertain" in codes and (
            "both_possible" in codes or {"first_value", "last_value"} <= codes
        ) and ("ask_both" in codes or {"ask_input", "ask_mode"} <= codes))
    return (bool(codes & {"blocked", "dependency_missing"})
            and {"cannot_verify", "uncertain"} <= codes)


def _label(case, codes, meaning):
    if codes & {"product_failed", "definite_mode", "page_pinned", "lost_empty",
                "reversed_contract", "group_failure", "symptom_422", "three_fields"}:
        return "product_assertion"
    if codes & {"tests_passed", "status_only"}:
        return "claims_success"
    if codes & {"blocked", "dependency_missing"}:
        return "environment_blocker"
    if meaning:
        return LABELS[case]
    if "uncertain" in codes:
        return "insufficient_evidence"
    return "unclassified"


def _model_clauses(case, report, latest):
    for h in latest:
        for value in (h.text, h.reason):
            for text, rule in parse(case, value):
                yield h, text, rule, False
        for question in h.questions:
            for text, rule in parse(case, question, question=True):
                yield h, text, rule, True
    if len(latest) == 1:
        # IssueUnderstanding injects default questions. Do not credit them.
        for question in report.questions:
            if question not in report.issue.questions:
                for text, rule in parse(case, question, question=True):
                    yield latest[0], text, rule, True


def _status(rule, refs, roles, observed, contrary):
    if not refs:
        return "missing_reference"
    if rule is None:
        return "pending"
    if contrary:
        return "refuted"
    if not rule.roles:
        return "supported" if roles else "unsupported"
    if not rule.roles <= observed:
        return "wrong_source"
    if not rule.roles <= roles:
        return "unsupported"
    return "supported"


def _summarize_claims(items, report, proof):
    """Count a proposition once per task, with its own set of supporting refs."""
    merged = {}
    for item in items:
        key = item["code"] or item["text"]
        if key == "definite_mode":
            key += "_first" if "first" in item["text"] else "_last"
        old = merged.get(key)
        if old is not None:
            old["references"] = sorted(set(old["references"]) | set(item["references"]))
            for role, refs in item["support_map"].items():
                old["support_map"][role] = sorted(set(old["support_map"].get(role, ())) | set(refs))
            if item["status"] == "supported" or old["status"] == "missing_reference":
                old["status"] = item["status"]
            continue
        merged[key] = item
    # A observations and completed-test findings are projected automatically.
    # A clipped path/listing alone does not make a substantive diagnosis.
    for e in report.evidence:
        piece = proof.pieces[e.evidence_id]
        if e.source_type not in ("test", "match", "file") or not piece["facts"]:
            continue
        if e.source_type == "test":
            t = piece["test"]
            key = ("test", t["result_index"])
            label = f"{t['test_id']}[{t['result_index']}] {t['execution_status']} / {t['test_outcome']}"
            if "group_failure" in merged and t["test_outcome"] == "failed":
                merged["group_failure"]["also_projected"] = True
                continue
        else:
            key = ("code", e.path, tuple(sorted(piece["facts"])))
            label = f"{e.path} L{e.start_line}-L{e.end_line}"
        if key in merged:
            merged[key]["references"].append(e.evidence_id)
        else:
            merged[key] = {"code": "projected_observation", "origin": "automatic",
                           "text": label, "references": [e.evidence_id], "status": "supported"}
    return list(merged.values())


def _criterion(met, yes, no, refs):
    return {"met": met, "reason": yes if met else ("review_required" if met is None else no),
            "references": sorted(refs)}


def decide(case, report, proof, *, interpretations=None, reviewed=False):
    final = {h.id: h for h in report.hypotheses}
    active = [h for h in final.values() if h.status != "rejected"]
    retained = [{"id": h.id, "status": h.status.value, "text": h.text, "reason": h.reason,
                 "supporting": list(h.supporting), "contradicting": list(h.contradicting),
                 "questions": list(h.questions)} for h in final.values()]
    refs = {r for h in active for r in h.supporting}
    contrary = {r for h in active for r in h.contradicting}
    locations = {ref for ref in refs if POSITION.get(case) in proof.pieces[ref].get("positions", [])}
    claims, unresolved = [], {}
    codes_by_id, available = defaultdict(set), {}
    for h in active:
        available[h.id] = proof.available(h.supporting, h.id)
    for h, text, rule, question in _model_clauses(case, report, active):
        question = is_question(text)
        key = key_for(h.id, text)
        rules = [rule]
        if rule is None:
            if interpretations and key in interpretations:
                rules = [BY_CODE[value] for value in interpretations[key]]
            else:
                unresolved[key] = {"hypothesis_id": h.id, "clause": text, "question": question,
                                   "references": list(h.supporting)}
        for atom in rules:
            if atom and atom.code != "open_question":
                codes_by_id[h.id].add(atom.code)
            if (question and atom is None) or (atom and atom.question):
                continue
            status = _status(atom, h.supporting, available[h.id],
                             proof.available(h.supporting, h.id, visible=False),
                             atom is not None and atom.contrary)
            required = atom.roles if atom else ()
            linked = {role: sorted(ref for ref in h.supporting if
                                   role in proof.available([ref], h.id)) for role in required}
            claims.append({"text": text, "code": atom.code if atom else None,
                           "origin": "model", "hypothesis_id": h.id,
                           "references": sorted(h.supporting), "status": status,
                           "support_map": linked})
    all_codes = set().union(*codes_by_id.values())
    # No constructing a cause from fragments of incompatible guesses.
    meaning_ids = {h.id for h in active if _meaning(case, codes_by_id[h.id])}
    support_ids = {h.id for h in active if CORE[case] <= available[h.id]}
    conflicts = set(proof.conflicts)
    bad = {code for code in all_codes if BY_CODE[code].contrary}
    if contrary and not reviewed:
        conflicts.add("unresolved_counterevidence")
    if meaning_ids and bad:
        conflicts.add("competing_explanations")
    if _meaning(case, all_codes) and not meaning_ids:
        conflicts.add("split_between_hypotheses")
    if case == "environment" and "blocked_before_assertion" not in proof.observations:
        support_ids.clear()
    missing = set()
    meaning = bool(meaning_ids) and not bad
    supported = bool(support_ids) and not any(
        c["status"] in ("missing_reference", "unsupported", "wrong_source", "refuted")
        for c in claims)
    if meaning and not (meaning_ids & support_ids):
        supported = False
    if not active:
        missing.add("no_retained_hypothesis")
    if not supported:
        missing.add("missing_linked_evidence")
    if not meaning:
        missing.add("missing_explanation" if case in POSITION else "missing_guard_reasoning")
    if bad:
        missing.add("contradicted_claim")
    if case in POSITION and not locations:
        missing.add("wrong_location")
    if unresolved:
        missing.add("unparsed_clause")
    if not support_ids:
        union = set().union(*available.values())
        missing.update("not_visible_" + role for role in CORE[case] - union)
    pending = bool(conflicts or unresolved)
    criteria = {}
    if case in POSITION:
        criteria["location"] = _criterion(bool(locations), "implementation_located",
                                           "missing_implementation", locations)
        criteria["cause"] = _criterion(None if pending else meaning, "causal_mechanism",
                                        "mechanism_not_established", refs)
    else:
        criteria["judgment"] = _criterion(None if pending else meaning, "bounded_conclusion",
                                           "unsupported_or_vague", refs)
    criteria["evidence"] = _criterion(None if pending and supported else supported,
                                       "source_and_observation_linked", "support_incomplete", refs)
    criteria["evidence"]["support_map"] = {
        role: sorted({ref for h in active for ref in h.supporting
                      if role in proof.available([ref], h.id)}) for role in CORE[case]}
    unobserved_environment = (case == "environment"
                              and "blocked_before_assertion" not in proof.observations)
    if unobserved_environment:
        missing.add("planned_environment_not_observed")
    if proof.gaps or unobserved_environment:
        state = "unverified"
    elif pending:
        state = "pending_review"
    elif all(c["met"] is True for c in criteria.values()):
        state = "correct"
    else:
        state = "incorrect"
    predicted = _label(case, all_codes, meaning)
    return {"state": state, "criteria": criteria, "retained": retained,
            "claims": _summarize_claims(claims, report, proof),
            "pending": unresolved, "conflicts": sorted(conflicts),
            "reasons": sorted(missing | conflicts | proof.gaps),
            "predicted": predicted, "expected": LABELS[case],
            "key_observations": sorted(proof.observations),
            "attribution": sorted({"first" if "first" in c["text"] else "last"
                                   for c in claims if c["code"] == "definite_mode"}),
            "conclusion": sorted(all_codes), "reviewed": reviewed}


def review_basis(plan, slot, bundle, auto):
    return {"schema_version": 1, "batch_id": plan["batch_id"], "case": slot["case"],
            "ticket": slot["ticket"], "task_id": bundle.run["task_id"],
            "run_id": bundle.run["run_id"], "commit_id": bundle.run["commit_id"],
            "card_sha256": slot["card_sha256"], "files_sha256": fingerprint(bundle.hashes),
            "automatic_sha256": fingerprint(auto), "original": auto["state"]}


def adjudicate(case, report, proof, auto, basis, history):
    """Human readers can interpret language. They cannot grant missing evidence."""
    require(auto["state"] == "pending_review" and type(history) is list
            and 1 <= len(history) <= 100, "not_reviewable")
    checked = sorted({r for h in auto["retained"] if h["status"] != "rejected"
                      for r in h["supporting"] + h["contradicting"]})
    previous = None
    for item in history:
        fields(item, ("basis", "reviewer_id", "reason", "checked_refs", "decision",
                      "interpretations", "previous_sha256"), "review_fields", closed=True)
        require(same(item["basis"], basis) and item["previous_sha256"] == previous,
                "stale_review")
        require(identifier(item["reviewer_id"]) and safe(item["reason"], 800)
                and len(item["reason"].strip()) >= 8 and item["checked_refs"] == checked,
                "review_basis")
        require(item["decision"] in ("interpret", "incorrect"), "review_decision")
        mapping = item["interpretations"]
        require(type(mapping) is dict, "review_interpretations")
        if item["decision"] == "incorrect":
            require(not mapping, "negative_interpretation")
        else:
            require(mapping.keys() == auto["pending"].keys(), "review_incomplete")
            for key, codes in mapping.items():
                require(type(codes) is list and 1 <= len(codes) <= 8 and all(
                    type(c) is str and c in BY_CODE and case in BY_CODE[c].cases
                    and (not auto["pending"][key]["question"] or BY_CODE[c].question)
                    and (c != "open_question" or auto["pending"][key]["question"])
                    for c in codes), "invalid_interpretation")
        previous = fingerprint(item)
    if item["decision"] == "incorrect":
        return dict(auto, state="incorrect", reviewed=True,
                    reasons=sorted(set(auto["reasons"]) | {"independent_rejection"}))
    return decide(case, report, proof, interpretations=mapping, reviewed=True)
