"""Trusted host integration point. No dynamic imports or command strings."""
from dataclasses import dataclass
from pathlib import Path

from .journal import location, paths, start, finish
from .plan import open_plan, public_input
from .storage import Invalid, fingerprint, local, require, same, decode


@dataclass(frozen=True, slots=True)
class Grant:
    plan_sha256: str
    ticket: str
    input_sha256: str
    controlled_repository: bool = False
    transmit_to_model: bool = False
    model_charges: bool = False
    allow_tests: bool = False


@dataclass(frozen=True, slots=True)
class InvestigationInput:
    repo_url: str
    issue_url: str
    requested_version: str
    title: str
    body: str
    allow_tests: bool


@dataclass(frozen=True, slots=True)
class NativeHost:
    control_file: Path
    baseline: Path
    pr6_manifest: Path
    pr7_manifest: Path
    data_dir: Path


def _next(batch, plan, source):
    from .engine import evaluate, blocks_successor
    current, rows = evaluate(batch)
    require(current == plan, "plan_changed")
    pending = None
    for slot, row in zip(plan["slots"], rows, strict=True):
        first, end = paths(batch, slot)
        directory = local(source / slot["ticket"])
        if not first.exists():
            require(not end.exists() and not directory.exists() and row["state"] == "not_run",
                    "unplanned_material")
            if pending is None and not slot["preflight_gaps"]:
                pending = slot
            continue
        require(end.exists(), "unknown_start_or_interruption")
        require(pending is None and not blocks_successor(row), "prior_release_unverified")
    require(pending is not None, "no_available_position")
    return pending


async def dispatch_one(batch: Path, entry: NativeHost, grant: Grant):
    """One trusted host call, with a durable reservation before the runner."""
    batch = local(Path(batch))
    plan = open_plan(batch)
    require(plan["lane"] == "real", "calibration_cannot_run")
    require(type(grant) is Grant and grant.plan_sha256 == fingerprint(plan)
            and grant.controlled_repository is True and grant.transmit_to_model is True
            and grant.model_charges is True, "explicit_authorization_required")
    require(entry is not None, "pr7_entry_required")
    source = location(batch, plan)
    require(source.is_dir(), "missing_record_root")
    slot = _next(batch, plan, source)
    case = slot["case"]
    cfg = plan["config"]
    target = cfg["targets"][case]
    require(grant.ticket == slot["ticket"] and grant.input_sha256 == slot["input_sha256"]
            and grant.allow_tests is target["allow_tests"], "grant_scope")
    request = public_input(case, target)
    require(fingerprint(request) == grant.input_sha256, "public_input_changed")
    require(type(entry) is NativeHost, "native_archive_verifier_required")
    from phase2_runtime import admission, runner, safety
    from .native import scope, host_stamp
    from .storage import separate
    output = source / slot["ticket"]
    pins = (entry.baseline, entry.pr6_manifest, entry.pr7_manifest)
    try:
        control = admission.authorization(entry.control_file)
        task = admission.Target(request["repo_url"], request["issue_url"],
                                request["requested_version"], request["allow_tests"])
        control.check(task)
        scope(control, cfg, case)
        check = admission.preflight(*pins, control)
        require(not check["gaps"] and check["step_4b_external"] == "closed", "source_preflight")
        stamp = host_stamp(control, check["versions"])
        require(all(stamp["versions"][k] == v for k, v in cfg["versions"].items()),
                "version_mismatch")
        separate(batch, entry.data_dir, entry.control_file, *pins)
        separate(entry.control_file.parent / "b8-reservations", batch, entry.data_dir, *pins)
        admission.controlled_directories(source, entry.data_dir, entry.control_file)
    except safety.Blocked as exc:
        raise Invalid(str(exc)) from None
    latch = _claim(entry.control_file.parent, batch, plan, slot)
    reservation = start(batch, plan, slot, host=stamp)
    outcome = "interrupted"
    try:
        output.mkdir(exist_ok=False)
        receipt = await runner.run(task, control_file=entry.control_file, baseline=pins[0],
                                   pr6_manifest=pins[1], pr7_manifest=pins[2],
                                   output=output, data_dir=entry.data_dir)
        from .native import capture_ticket
        blobs, errors = capture_ticket(output)
        require(not errors and same(receipt, decode(blobs["verification.json"])), "runner_receipt")
        outcome = "returned"
    finally:
        closed = finish(batch, slot, reservation, output, outcome)
    from .engine import evaluate, blocks_successor
    from .storage import write
    current, rows = evaluate(batch)
    if current == plan and not blocks_successor(rows[slot["position"] - 1]):
        write(latch, {"receipt": fingerprint(closed)})
    return receipt


def _claim(root, batch, plan, slot):
    """One exclusive sequence per trusted approval store across batches/data roots."""
    from .storage import write, load
    directory = local(root / "b8-reservations")
    directory.mkdir(exist_ok=True)
    number = 1
    while True:
        first = directory / f"{number}.start.json"
        last = directory / f"{number}.end.json"
        if not first.exists():
            require(not last.exists(), "host_reservation_missing")
            write(first, {"plan": fingerprint(plan), "ticket": slot["ticket"]})
            return last
        require(last.exists(), "host_release_unverified")
        previous = load(first)
        if previous["plan"] == fingerprint(plan):
            prior = next((s for s in plan["slots"] if s["ticket"] == previous["ticket"]), None)
            require(prior and prior["position"] < slot["position"] and
                    load(last)["receipt"] == fingerprint(load(paths(batch, prior)[1])),
                    "host_receipt_changed")
        number += 1
