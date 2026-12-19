"""Read the B-internal v1 wire format without starting or importing a runner."""
from dataclasses import dataclass
from pathlib import Path

from .plan import VERSIONS
from .storage import (Invalid, decode, digest, fields, hexstr, identifier, integer,
                      local, matches, read, require, same)

FILES = {"run.json": 256_000, "report.json": 1_024_000, "report.md": 1_024_000,
         "verification.json": 512_000, "evidence.jsonl": 2_000_000}
USAGE = ("model_calls", "tool_calls", "test_runs", "elapsed_ms", "input_tokens", "output_tokens")
SIDECARS = {"started.json": 64000, "audit.json": 4000000}
EXTRA = ("sdk_calls", "estimated_input_bytes", "model_requests", "model_responses", "tool_executions", "retries", "recoveries")
RUN = ("schema_version", "run_id", "task_id", "repository", "issue_number", "commit_id",
       "allow_tests", "model_real", "environment_real", "issue_source", "versions", "budget",
       "usage", "status", "stop_reason")
BIND = ("run_id", "task_id", "commit_id")
CHECK = ("schema_version", *BIND, "report_valid", "cleanup_ok", "budget_ok", "checks", "gaps")


@dataclass(frozen=True)
class Bundle:
    run: dict
    verification: dict
    report: dict
    markdown: str
    rows: list[dict]
    hashes: dict


def capture(directory):
    """Seal the complete calibration directory. Never follow file names from a JSON record."""
    directory = local(Path(directory))
    blobs, errors = {}, {}
    names = {p.name for p in directory.iterdir()} if directory.is_dir() else set()
    if names - FILES.keys() - SIDECARS.keys():
        errors["directory"] = "unexpected_record_member"
    expected = FILES | SIDECARS if names & SIDECARS.keys() else FILES
    for name, limit in expected.items():
        try:
            blobs[name] = read(directory / name, limit)
        except Invalid as exc:
            errors[name] = str(exc)
    return blobs, errors


def hashes(blobs):
    return {key: digest(blob) for key, blob in blobs.items()}


def parse_run(obj):
    fields(obj, RUN, "run_fields")
    require(same(obj["schema_version"], 1), "run_version")
    require(identifier(obj["run_id"]) and identifier(obj["task_id"])
            and matches(obj["repository"], r"[\w.-]+/[\w.-]+")
            and integer(obj["issue_number"], 1) and hexstr(obj["commit_id"], 40),
            "run_identity")
    require(type(obj["allow_tests"]) is bool and identifier(obj["issue_source"])
            and all(type(obj[k]) is bool or obj[k] is None for k in ("model_real", "environment_real"))
            and all(identifier(obj[k]) or obj[k] is None for k in ("status", "stop_reason")),
            "run_types")
    fields(obj["versions"], (*VERSIONS, "image_id"), "version_fields")
    require(type(obj["budget"]) is dict, "budget_shape")
    usage = obj["usage"]
    fields(usage, USAGE, "usage_fields")
    require(all(usage.get(k) is None or integer(usage[k]) for k in USAGE + EXTRA), "usage_types")
    return obj


def parse_verification(obj, run):
    fields(obj, CHECK, "verification_fields")
    require(same(obj["schema_version"], 1) and all(obj[k] == run[k] for k in BIND),
            "verification_identity")
    require(all(type(obj[k]) is bool or obj[k] is None
                for k in ("report_valid", "cleanup_ok", "budget_ok"))
            and type(obj["checks"]) in (dict, list) and type(obj["gaps"]) is list,
            "verification_types")
    return obj


def parse_bundle(blobs):
    require(blobs.keys() >= FILES.keys(), "incomplete_record")
    run = parse_run(decode(blobs["run.json"]))
    verify = parse_verification(decode(blobs["verification.json"]), run)
    if "files" in verify or blobs.keys() & SIDECARS.keys():
        require(blobs.keys() == (FILES | SIDECARS).keys() and same(verify.get("files"),
                hashes({k: v for k, v in blobs.items() if k != "verification.json"})),
                "verification_files")
        for name in SIDECARS:
            data = decode(blobs[name])
            require(type(data) is dict and all(data.get(k, run[k]) == run[k] for k in BIND),
                    "sidecar_identity")
    report = decode(blobs["report.json"])
    require(type(report) is dict, "report_shape")
    try:
        md = blobs["report.md"].decode("utf-8")
    except UnicodeError:
        raise Invalid("invalid_markdown") from None
    require(md.strip(), "empty_markdown")
    lines = blobs["evidence.jsonl"].splitlines()
    require(len(lines) <= 1024 and all(0 < len(line) <= 128_000 for line in lines),
            "evidence_size")
    rows = []
    for line in lines:
        row = decode(line)
        fields(row, (*BIND, "invocation_id", "evidence_id", "source_type", "excerpt",
                     "truncated", "requests", "explicit_refs"), "evidence_fields")
        require(all(row[k] == run[k] for k in BIND) and same(row.get("schema_version", 1), 1),
                "evidence_identity")
        require(identifier(row["invocation_id"]) and identifier(row["evidence_id"])
                and identifier(row["source_type"]) and type(row["excerpt"]) is str
                and type(row["truncated"]) is bool and type(row["requests"]) is list
                and type(row["explicit_refs"]) is list, "evidence_types")
        if row["source_type"] == "test":
            fields(row, ("test_id", "test_result_index"), "test_locator")
        if row["source_type"] in ("file", "match"):
            fields(row, ("path", "start_line", "end_line"), "file_locator")
        for req in row["requests"]:
            fields(req, ("request_index", "visibility"), "request_fields")
            require(integer(req["request_index"]), "request_index")
        require(row.get("repository", run["repository"]) == run["repository"], "evidence_repository")
        rows.append(row)
    require(len({r["evidence_id"] for r in rows}) == len(rows), "duplicate_evidence")
    return Bundle(run, verify, report, md, rows, hashes(blobs))


def import_record(directory):
    """Standalone wire import. Success here says nothing about batch eligibility."""
    directory = local(Path(directory))
    header = decode(read(directory / "run.json", FILES["run.json"]))
    if isinstance(header, dict) and header.get("issue_source") == "controlled_public_github":
        from .native import snapshot, unpack
        return unpack(snapshot(directory))
    blobs, errors = capture(directory)
    require(not errors, "missing_or_unreadable_record")
    return parse_bundle(blobs)
