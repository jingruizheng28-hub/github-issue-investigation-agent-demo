"""Prove facts from same-source, same-invocation records, not from a bag of words."""
from dataclasses import dataclass, field
import re

from agent.context import digest, sanitize, encode

from .plan import A11
from .samples import case_alias, manifest, public_file, relevant_group
from .storage import decode, fields, fingerprint, identifier, integer, require, safe, same


@dataclass
class Proof:
    # Keys are report evidence IDs. Attribution is per retained hypothesis.
    pieces: dict[str, dict] = field(default_factory=dict)
    observations: set[str] = field(default_factory=set)
    conflicts: set[str] = field(default_factory=set)
    gaps: set[str] = field(default_factory=set)

    def available(self, refs, hypothesis, *, visible=True):
        roles = set()
        for ref in refs:
            piece = self.pieces[ref]
            if visible:
                roles.update(piece["visible_to"].get(hypothesis, ()))
            else:
                roles.update(piece["facts"])
        return roles


def _native_file_prefix(e, row, expected):
    """Bind A's display projection to the full public read before using any text."""
    origin = row.get("origin")
    require(isinstance(origin, dict) and origin.get("matches") is True
            and origin.get("sanitized") is False and sanitize(expected) == expected
            and e.tool == "read_file" and e.test_run_id is None, "source_origin")
    require(all(same(row.get(key), getattr(e, key)) for key in (
        "source_type", "path", "start_line", "end_line", "tool", "fingerprint",
        "invocation_id", "evidence_id", "repository", "commit_id", "task_id")), "source_binding")
    source = digest(dict(source_type="file", path=e.path, start_line=e.start_line,
                         end_line=e.end_line, text=expected))
    require(origin.get("source_sha256") == source and e.fingerprint == digest(
        [e.repository, e.commit_id, e.tool, source, None]), "source_fingerprint")
    size = origin.get("tool_chars")
    require(integer(size, 1) and size <= len(expected)
            and same(origin.get("raw_chars"), len(expected))
            and same(origin.get("original_chars"), len(expected))
            and same(row.get("tool_excerpt_chars"), size)
            and origin.get("text_shortened") is (size < len(expected)), "source_length")
    clipped = size > 512
    require(row.get("projection_clipped") is clipped
            and (not (clipped or size < len(expected)) or row.get("truncated") is True),
            "source_projection")
    prefix = expected[:501 if clipped else size]
    display = prefix + ("[truncated]" if clipped else "")
    require(row.get("excerpt") == e.excerpt == display, "source_content")
    return prefix


def _source_proof(case, e, row, card):
    """Read only the trusted local control, never a path supplied by the run."""
    require(e.path in manifest(case), "source_outside_sample")
    lines = public_file(case, "repo/" + e.path).splitlines()
    require(integer(e.start_line, 1) and integer(e.end_line, e.start_line)
            and e.end_line <= len(lines), "line_outside_sample")
    expected = "\n".join(lines[e.start_line - 1:e.end_line])
    retained = None
    if e.source_type == "file" and ("origin" in row or "projection_clipped" in row):
        original = _native_file_prefix(e, row, expected)
        retained = original.split("\n")
    else:
        original, saved = row["excerpt"].rstrip("\n"), e.excerpt.rstrip("\n")
        require(original and (original == expected or (
            (row["truncated"] or e.source_type == "match") and original in expected
        )), "source_content")
        # A may hide a complete line. Location survives, its content does not.
        require(saved == sanitize(original) or (row["truncated"] and
                saved.removesuffix("[truncated]") in sanitize(original)), "changed_source_excerpt")
    locations, proof = set(), {}
    for role, loc in card["locations"].items():
        if e.path != loc["path"]:
            continue
        for n in loc["lines"]:
            if not e.start_line <= n <= e.end_line:
                continue
            locations.add(role)
            segment = lines[n - 1].strip()
            # A search window may expose the full mapping but no URL prefix.
            if role == "sender":
                segment = segment[segment.index("params="):].rstrip(")")
            visible = original
            if retained is not None:
                offset = n - e.start_line
                if offset >= len(retained):
                    continue
                visible = retained[offset]
            if segment and segment in visible:
                proof.setdefault(role, []).append((n, segment))
    if case == "uncertain":
        # Neither 'return values[0]' nor a branch header alone proves its mode.
        for role in ("first", "last"):
            if role in proof:
                for n, text in proof.pop(role):
                    proof[role + "_" + str(n)] = [(n, text)]
    return locations, proof


def _execution(row, citation, groups):
    detail = row.get("test_result")
    fields(detail, ("execution_status", "test_outcome", "started", "tests_run", "exit_code",
                    "duration_ms", "summary", "truncated", "stage", "cases"), "missing_test_facts")
    for key in ("execution_status", "test_outcome", "started", "tests_run", "exit_code", "duration_ms"):
        require(same(detail[key], getattr(citation, key)), "changed_result")
    reason = detail.get("rejection_reason")
    if citation.execution_status == "rejected":
        require(safe(reason, 4000) and reason.strip(), "missing_rejection_reason")
    else:
        require(reason is None, "unexpected_rejection_reason")
    summary = reason or detail["summary"]
    require(type(detail["truncated"]) is bool and safe(summary, 4000) and type(detail["summary"]) is str
            and sanitize(summary)[:300] == citation.summary
            and citation.truncated == (detail["truncated"] or len(sanitize(summary)) > 300),
            "changed_test_summary")
    require(type(detail["cases"]) is list and identifier(detail["stage"]), "test_details")
    selected = groups.get(citation.test_id)
    require(selected or not citation.started, "unregistered_test")
    for key in ("task_id", "run_id", "commit_id", "invocation_id", "test_id", "test_result_index"):
        if key in detail:
            require(same(detail[key], row[key]), "nested_receipt_identity")
    if "execution_id" in detail or "execution_id" in row:
        require(identifier(row.get("execution_id")) and row["execution_id"] == detail.get("execution_id"),
                "execution_identity")
    if "test_run_id" in detail:
        require(detail["test_run_id"] == (citation.invocation_id if citation.started else None),
                "nested_test_run")
    by_case = {}
    for item in detail["cases"]:
        fields(item, ("id", "outcome"), "case_record")
        require(selected and item["id"] in selected["cases"] and item["id"] not in by_case
                and item["outcome"] in ("passed", "failed", "error", "skipped", "unknown"),
                "case_not_selected")
        by_case[item["id"]] = item
    if selected:
        require(list(by_case) == [k for k in selected["cases"] if k in by_case], "case_order")
    failures = [k for k, v in by_case.items() if v["outcome"] == "failed"]
    require(bool(failures) == (citation.test_outcome == "failed"), "assertion_mismatch")
    require(len(by_case) == citation.tests_run, "case_count")
    if citation.execution_status == "completed" and citation.test_outcome != "inconclusive":
        require(set(selected["cases"]) == set(by_case)
                and all(c["outcome"] in ("passed", "failed", "skipped") for c in by_case.values()),
                "incomplete_case_receipts")
    if citation.test_outcome == "passed":
        require(set(selected["cases"]) == set(by_case)
                and all(item["outcome"] == "passed" for item in by_case.values()), "not_all_passed")
    return detail, by_case


def _test_proof(case, card, e, row, citation, groups, proof):
    detail, recorded = _execution(row, citation, groups)
    if "　登记 " in detail["summary"]:
        header = f"{e.test_id}　{citation.execution_status.value} / {citation.test_outcome.value}　"
        require(detail["summary"].startswith(header + f"登记 {len(groups[e.test_id]['cases'])} 例，运行 {citation.tests_run} 例。"),
                "test_header")
    require(row["excerpt"] in (e.excerpt, detail["summary"]), "test_excerpt")
    reg = card["registration"]
    status, outcome = citation.execution_status.value, citation.test_outcome.value
    facts = {"status_" + status, "outcome_" + outcome}
    if reg and e.test_id == relevant_group(card, groups):
        actual = {case_alias(reg["entry"], k): v for k, v in recorded.items()}
        if case in ("api", "csv"):
            if status == "completed" and outcome == "failed" and detail["stage"] == "case":
                if case == "api":
                    if all(actual.get(k, {}).get("outcome") == "failed"
                           and actual[k].get("http_status") == 422 and actual[k].get("missing") == "limit"
                           for k in reg["required"]):
                        facts.add("two_422")
                    elif any(item.get("http_status") == 200 for item in actual.values()):
                        proof.conflicts.add("http_200_is_not_a_data_pass")
                    else:
                        proof.gaps.add("api_assertion_unverified")
                else:
                    if any(actual.get(k, {}).get("outcome") == "passed" for k in ("mixed", "escaped_quote")):
                        proof.conflicts.add("quoted_control_passed")
                    q = actual.get("quoted_comma", {})
                    if (q.get("outcome") == "failed" and q.get("input") == 'A,"B,C"'
                            and q.get("expected") == ["A", "B,C"]
                            and q.get("actual") == ["A", '"B', 'C"']):
                        facts.add("quoted_failure")
                    elif q.get("outcome") == "passed":
                        proof.conflicts.add("quoted_case_passed")
                    else:
                        proof.gaps.add("quoted_assertion_unverified")
                    if any(actual.get(k, {}).get("outcome") == "failed" for k in ("plain", "empty")):
                        proof.conflicts.add("control_failed")
            elif status != "completed" or not citation.started:
                proof.gaps.add("unexpected_execution_phase")
            elif outcome == "passed":
                proof.conflicts.add("passing_reproduction")
        elif case == "environment":
            item = actual.get("test_two_rows", {})
            if (citation.started and status == "error" and outcome == "inconclusive"
                    and detail["stage"] == "case" and item.get("outcome") == "error"
                    and item.get("error_type") == "ModuleNotFoundError"
                    and item.get("module") == "sheet_backend_ext"
                    and item.get("assertion_reached") is False):
                facts.add("blocked_before_assertion")
            elif outcome == "failed":
                proof.conflicts.add("trusted_product_assertion")
            else:
                proof.gaps.add("unexpected_environment_condition")
    projected = {"test_id": e.test_id, "result_index": citation.result_index,
                 "execution_status": status, "test_outcome": outcome, "stage": detail["stage"],
                 "started": citation.started, "tests_run": citation.tests_run,
                 "exit_code": citation.exit_code, "duration_ms": citation.duration_ms,
                 "auto_summary_sha256": fingerprint(citation.summary),
                 "cases": {k: v["outcome"] for k, v in recorded.items()}}
    return facts, projected


def _observed_cases(text):
    """Parse compact, visible case observations, never a report's prose.

    The preferred form is a JSON array of the fields actually retained.
    The original calibration packet also uses compact status sentences.
    Unrecognized summaries convey only group status, not case-level facts.
    """
    if "　登记 " in text:
        items = []
        labels = {"失败": "failed", "异常": "error", "通过": "passed", "跳过": "skipped"}
        for line in text.splitlines()[1:]:
            match = re.fullmatch(r"(失败|异常|通过|跳过)　#([1-9]\d*) ([\w.]+)(?: (.*))?", line)
            if not match:
                continue
            label, index, name, why = match.groups()
            item = {"id": name, "outcome": labels[label], "_position": int(index)}
            if why and "　登记 " not in why:
                parsed = _observed_cases(name + " " + why) or _observed_cases(
                    name + " " + labels[label] + ". " + why)
                if len(parsed) == 1 and parsed[0]["id"] == name:
                    item.update(parsed[0])
            items.append(item)
        return items
    if text.strip().startswith("[{"):
        items = decode(text)
        require(type(items) is list and all(type(v) is dict and identifier(v.get("id"))
                for v in items), "shown_cases_shape")
        return items
    http = r"([\w.]+) HTTP (\d{3}) missing ([\w.-]+)\."
    if re.fullmatch(rf"(?:{http}\s*)+", text):
        return [{"id": name, "http_status": int(code), "missing": param}
                for name, code, param in re.findall(http, text)]
    csv = re.fullmatch(r"([\w.]+) (passed|failed)\. (.{1,256}) produced (\w+) fields\.", text)
    if csv:
        name, outcome, row, size = csv.groups()
        count = int(size) if size.isdecimal() else {"one": 1, "two": 2, "three": 3}.get(size)
        return [{"id": name, "outcome": outcome, "input": row, "field_count": count}]
    err = re.fullmatch(r"([\w.]+) (\w+Error) ([\w.]+) (before|after) assertion\.", text)
    if err:
        name, kind, module, phase = err.groups()
        return [{"id": name, "error_type": kind, "module": module,
                 "assertion_reached": phase == "after"}]
    return []


def _diagnostic_facts(text, candidates, cases):
    if not candidates & {"two_422", "quoted_failure", "blocked_before_assertion"}:
        return set()
    actual = {item["id"]: item for item in cases}
    visible = {}
    for shown in _observed_cases(text):
        key = shown["id"]
        if key not in actual:
            matches = [name for name in actual if name.rsplit(".", 1)[-1] == key]
            require(len(matches) == 1, "unbound_visible_case")
            key = shown["id"] = matches[0]
        if "_position" in shown:
            require(shown.pop("_position") == list(actual).index(key) + 1, "visible_case_order")
        require(key in actual and key not in visible, "unbound_visible_case")
        expected = actual[key].copy()
        if isinstance(expected.get("actual"), list):
            expected["field_count"] = len(expected["actual"])
        require(all(k in expected and same(v, expected[k]) for k, v in shown.items()),
                "visible_case_mismatch")
        visible[key] = shown
    # The exact original ID above must match the selected case before abbreviating.
    entry = ("check_pagination" if "two_422" in candidates else
             "test_exporter" if "blocked_before_assertion" in candidates else "csv_parser.decode")
    visible = {case_alias(entry, name): item for name, item in visible.items()}
    if "two_422" in candidates and all(
            {"http_status", "missing"} <= visible.get(k, {}).keys()
            for k in ("test_first_page", "test_second_page")):
        return {"two_422"}
    q = visible.get("quoted_comma", {})
    if ("quoted_failure" in candidates and {"outcome", "input"} <= q.keys()
            and ("actual" in q or "field_count" in q)):
        return {"quoted_failure"}
    if "blocked_before_assertion" in candidates and (
            {"error_type", "module", "assertion_reached"} <= visible.get("test_two_rows", {}).keys()):
        return {"blocked_before_assertion"}
    return set()


def _visibility(row, e, report, available_at, evidence_roles, test_facts, diagnostic, real_a11):
    """Distinguish full, clipped, identifier-only and absent. Never infer server receipt."""
    seen, logged = {}, []
    for request in row["requests"]:
        i = request["request_index"]
        require(available_at < i <= report.model_calls and i not in seen, "request_order")
        level = request.get("level", request.get("observable_level"))
        amount = request.get("retention")
        visibility = request["visibility"]
        require(identifier(level) and identifier(amount) and identifier(visibility), "visibility_fields")
        require(not {"unknown", "unverified"} & {level, amount, visibility}, "unknown_visibility")
        text = request.get("retained_excerpt", "")
        require(type(text) is str and text in e.excerpt, "not_same_excerpt")
        require(level in ("sdk_input", "provider_request", "adapter_input")
                and visibility != "unobserved", "unobserved_visibility")
        require(all(same(request.get(k, row[k]), row[k]) for k in
                    ("task_id", "run_id", "commit_id", "evidence_id")), "request_identity")
        require(request.get("observable_level", level) == level
                and request.get("source_matches", True) is True
                and ("ids" not in request or (type(request["ids"]) is list
                     and e.evidence_id in request["ids"]))
                and same(request.get("retained_chars", len(text)), len(text))
                and (level == "adapter_input" or request.get("sdk_entered", True) is True),
                "visibility_conflict")
        require(level != "adapter_input", "adapter_content_only")
        require(visibility in ("visible", "hidden", "absent", "id_only", "not_visible", "omitted")
                and amount in ("full", "partial", "none", "id_only", "omitted"),
                "visibility_state")
        roles = set()
        if (level in ("sdk_input", "provider_request") and visibility == "visible"
                and amount in ("full", "partial")):
            require(text and (amount != "full" or text == e.excerpt), "retention_mismatch")
            require(amount != "partial" or len(text) < len(e.excerpt), "retention_mismatch")
            roles.update(role for role, pieces in evidence_roles.items()
                         if any(segment in text for _, segment in pieces))
            if test_facts and text == e.excerpt:
                roles.update(k for k in test_facts if k.startswith(("outcome_", "status_")))
                # A status row proves the run's outcome, not the diagnostic text.
                detail = request.get("retained_diagnostic")
                if detail:
                    require(not real_a11, "a11_no_test_detail_in_tool_row")
                    require(request.get("diagnostic_verified") is True and type(detail) is str
                            and diagnostic.startswith(detail),
                            "diagnostic_unverified")
                    roles.update(_diagnostic_facts(detail, test_facts, row["test_result"]["cases"]))
        seen[i] = roles
        logged.append({"request_index": i, "level": level, "retention": amount,
                       "visibility": visibility, "facts": sorted(roles)})
    visible_to, refs = {}, []
    by_id = {h.id: h for h in report.hypotheses}
    for cite in row["explicit_refs"]:
        fields(cite, ("request_index", "hypothesis_id", "relation"), "explicit_reference")
        i, key, relation = cite["request_index"], cite["hypothesis_id"], cite["relation"]
        require(integer(i, 1) and available_at < i <= min(len(report.timeline), report.model_calls)
                and report.timeline[i - 1].action == "evaluate"
                and report.timeline[i - 1].outcome == "accepted"
                and identifier(key) and key in by_id and relation in ("supporting", "contradicting")
                and e.evidence_id in getattr(by_id[key], relation), "explicit_reference_binding")
        require(cite.get("kind", relation) == relation and cite.get("evidence_id", e.evidence_id)
                == e.evidence_id and not any(v["hypothesis_id"] == key and v["request_index"] == i
                                            for v in refs), "conflicting_reference")
        refs.append({"hypothesis_id": key, "request_index": i, "relation": relation})
        if relation == "supporting":
            roles = visible_to.setdefault(key, set())
            for n, facts in seen.items():
                if n <= i:
                    roles.update(facts)
    return logged, refs, {key: sorted(roles) for key, roles in visible_to.items()}


def _revisions(report, turns, rows):
    """Partition append-only revisions into accepted turns, at most four distinct IDs per turn."""
    evaluations = [n for n, t in enumerate(report.timeline, 1)
                   if t.action == "evaluate" and t.outcome == "accepted"]
    events = {}
    for row in rows:
        for ref in row["explicit_refs"]:
            events.setdefault(ref["request_index"], []).append(
                (ref["hypothesis_id"], ref["relation"], row["evidence_id"]))
    origins = {e.evidence_id: turns[e.invocation_id] for e in report.evidence}
    offsets = {0}
    for turn in evaluations:
        following = set()
        for start in offsets:
            current = {}
            for i, h in enumerate(report.hypotheses[start:start + 4], start + 1):
                if h.id in current or any(origins[k] >= turn for k in h.supporting + h.contradicting):
                    break
                current[h.id] = h
                if all(key in current and role in ("supporting", "contradicting")
                       and eid in getattr(current[key], role) for key, role, eid in events.get(turn, ())):
                    following.add(i)
        offsets = following
    require(len(report.hypotheses) in offsets, "impossible_revision_time")


def trace(bundle, report, case, card, groups):
    proof = Proof()
    by_id = {e.evidence_id: e for e in report.evidence}
    turns = {t.invocation_id: n for n, t in enumerate(report.timeline, 1) if t.invocation_id}
    a11 = bundle.run["versions"]["a_sha"] == A11 and bundle.run["model_real"] is True
    executions = set()
    for line, row in enumerate(bundle.rows, 1):
        e = by_id[row["evidence_id"]]
        if e.source_type == "test":
            # JSON escaping may resemble a UNC prefix. Validate canonical bytes
            # and every decoded scalar, including the actual diagnostic.
            item = decode(e.excerpt)
            require(type(item) is dict and len(e.excerpt) <= 4000 and encode(item) == e.excerpt
                    and all(safe(k) and (safe(v) if isinstance(v, str) else
                            v is None or type(v) in (int, bool)) for k, v in item.items())
                    and (row["excerpt"] == e.excerpt or safe(row["excerpt"])), "unsanitized_excerpt")
        else:
            require(safe(row["excerpt"]) and safe(e.excerpt), "unsanitized_excerpt")
        entry = {"evidence_id": e.evidence_id, "invocation_id": e.invocation_id,
                 "source_type": e.source_type, "line": line, "truncated": row["truncated"],
                 "excerpt_sha256": fingerprint(row["excerpt"])}
        roles, test_facts, diagnostic, locations = {}, set(), None, set()
        if e.source_type in ("file", "match"):
            locations, roles = _source_proof(case, e, row, card)
            entry.update(path=e.path, start_line=e.start_line, end_line=e.end_line,
                         excerpt=e.excerpt, positions=sorted(locations))
        elif e.source_type == "test":
            if row.get("execution_id") is not None:
                require(row["execution_id"] not in executions, "duplicate_execution")
                executions.add(row["execution_id"])
            test = report.tests[row["test_result_index"]]
            test_facts, entry["test"] = _test_proof(case, card, e, row, test, groups, proof)
            diagnostic = row["test_result"]["summary"]
        else:
            require(row["excerpt"] == e.excerpt, "other_excerpt_mismatch")
            if e.source_type == "listing":
                require(e.path in manifest(case), "listing_outside_sample")
            elif e.source_type == "catalog":
                require(e.test_id in groups and row.get("test_id", e.test_id) == e.test_id,
                        "catalog_mismatch")
            elif e.source_type == "metadata":
                data = decode(e.excerpt)
                require(data["repository"] == report.repository and data["commit"] == report.commit_id,
                        "metadata_identity")
        timing = turns.get(e.invocation_id)
        require(same(row.get("request_index", timing), timing), "origin_request")
        require(timing is not None, "missing_action_time")
        logs, refs, linked = _visibility(row, e, report, timing, roles, test_facts, diagnostic, a11)
        facts = set(roles) | test_facts
        proof.observations.update(facts)
        entry.update(facts=sorted(facts), requests=logs, explicit_refs=refs, visible_to=linked)
        proof.pieces[e.evidence_id] = entry
    _revisions(report, turns, bundle.rows)
    return proof
