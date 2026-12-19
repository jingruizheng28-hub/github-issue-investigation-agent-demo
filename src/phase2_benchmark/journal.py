"""One durable reservation per ticket. Independent of the PR7 call interface."""
from pathlib import Path

from .plan import LANES, moment, now
from .records import capture, hashes
from .storage import (fields, fingerprint, load, local, require, same,
                      write)


def location(batch, plan, source=None):
    return local(Path(source) if source is not None else Path(batch) / LANES[plan["lane"]])


def paths(batch, slot):
    directory = Path(batch) / "journal"
    return (local(directory / (slot["ticket"] + ".start.json")),
            local(directory / (slot["ticket"] + ".end.json")))


def binding(plan, slot):
    return {"schema_version": 1, "plan_sha256": fingerprint(plan),
            "ticket": slot["ticket"], "input_sha256": slot["input_sha256"],
            "lane": plan["lane"]}


def start(batch, plan, slot, *, host=None):
    path, end = paths(batch, slot)
    require(not path.exists() and not end.exists(), "already_reserved")
    entry = binding(plan, slot) | {"reserved_at": now()}
    if host is not None:
        entry["host"] = host
    write(path, entry)
    return entry


def finish(batch, slot, entry, directory, outcome):
    """Close once. An unreadable run or interrupted call never becomes retryable."""
    _, path = paths(batch, slot)
    if entry["lane"] == "real":
        from .native import capture_ticket
        blobs, errors = capture_ticket(directory)
    else:
        blobs, errors = capture(directory)
    receipt = {"started_sha256": fingerprint(entry), "finished_at": now(), "outcome": outcome,
               "hashes": hashes(blobs), "errors": errors}
    write(path, receipt)
    return receipt


def verify_start(entry, plan, slot):
    expected = binding(plan, slot)
    fields(entry, [*expected, "reserved_at", *(["host"] if "host" in entry and plan["lane"] == "real" else [])], "reservation_fields", closed=True)
    require(same({k: entry[k] for k in expected}, expected), "not_preassigned")
    require(moment(entry["reserved_at"]) >= moment(plan["created"]), "before_plan")


def verify_finish(receipt, entry, blobs, errors):
    fields(receipt, ("started_sha256", "finished_at", "outcome", "hashes", "errors"),
           "receipt_fields", closed=True)
    require(receipt["started_sha256"] == fingerprint(entry)
            and moment(receipt["finished_at"]) >= moment(entry["reserved_at"]), "receipt_binding")
    require(same(receipt["hashes"], hashes(blobs)) and same(receipt["errors"], errors),
            "record_changed")
    require(receipt["outcome"] == "returned", "call_interrupted")


def reserved(batch, plan, slot, source, blobs, errors, previous_end=None):
    """Never infer a reservation from an existing report or a successful model flag."""
    first, last = paths(batch, slot)
    if not first.exists():
        require(not last.exists() and not blobs and not (source / slot["ticket"]).exists(),
                "record_without_reservation")
        return None
    entry = load(first, 4096)
    verify_start(entry, plan, slot)
    if previous_end:
        require(moment(entry["reserved_at"]) >= previous_end, "overlapping_tasks")
    require(last.exists(), "unknown_start_or_interruption")
    receipt = load(last, 8192)
    verify_finish(receipt, entry, blobs, errors)
    return entry, receipt
