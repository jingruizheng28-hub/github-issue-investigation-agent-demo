"""Private PR4 developer probes with scripted sandbox input.

No runner/engine is created. This module is never used by the acceptance driver.
Only a temporary combination with the matching PR4 protocol can run these checks.
"""
from base64 import b64encode
import asyncio
from contextlib import contextmanager
from dataclasses import asdict
import json
from time import monotonic
from unittest.mock import patch
import uuid

import httpx
from agent import GitHubIssueClient, TaskInitializationError, TaskRuntime, TestResultValidationError
from agent.ports import EnvironmentOperationError
from environment import WorkspaceConfig, WorkspaceManager
from environment.catalog import CatalogManager
from environment.sandbox.model import DISCOVER, RUN_TESTS, Fault, SandboxResult
from environment.sandbox.protocol import Transcript

from .driver import local_http
from .observe import Observer, Halt, project_cases
from .samples import FILES, ISSUE, MARK, METHODS, PAGE, REPO, local_remote


def require(condition, label):
    if not condition:
        raise AssertionError(label)


def frame(tag, payload=b""):
    return tag + b64encode(payload) + b"\n"


def scripted_receipt(mode, plan, image_id, task_id, seconds):
    """Supply synthetic frames to the *imported* PR4 parser and active per-call binding."""
    from environment.sandbox.attempt import current
    from environment.sandbox.cases import COUNTS
    call = current.get()
    require(call is not None and call.group.plan is plan and call.snapshot.task_id == task_id,
            "unexpected attempt")
    call.claim(task_id, RUN_TESTS, image_id, plan)
    call.execution_id = uuid.uuid4().hex
    t = Transcript(RUN_TESTS)
    t.arguments(plan, call.execution_id)
    start = monotonic()
    t.deadline = start + seconds
    tick = start
    counts = {k: 0 for k in COUNTS}

    def event(kind, **values):
        nonlocal tick
        tick += .001
        data = json.dumps(dict(kind=kind, **values)).encode("ascii") + b"\n"
        t.consume(frame(b"F", data), tick)

    def method(n, category, reason=""):
        counts["ran"] += 1
        name = METHODS[n-1]
        event("start_test", test=name)
        if category == "running":
            return
        facts = dict(test=name, ordinal=n, reason=reason, clipped=False)
        if category == "failures":
            event("assertion", **facts)
        event("terminal", category=category, sub_pass=0, sub_skip=0, **facts)
        counts[category] += 1

    status, code = "completed", None
    if mode not in ("unknown_start", "not_started"):
        t.consume(frame(b"B"), tick)
        event("loaded", discovered=2, ids_truncated=False, load_issues=[])
        if mode == "zero":
            event("setup_blocked", fixture="setUpClass (check_pagination.CatalogPaginationTests)",
                  category="fixtures_skipped", reason="controlled", clipped=False)
            counts["fixtures_skipped"] = 1
        elif mode in ("forged", "late", "partial", "expected"):
            t.consume(frame(b"O", b"AssertionError: 13 != 17\n"), tick)
            method(1, "expected_failures" if mode == "expected" else "running")
            payload = json.dumps(dict(kind="assertion", test=METHODS[0], ordinal=1,
                                      reason="13 != 17", clipped=False)).encode("ascii") + b"\n"
            if mode == "late":
                try:
                    t.consume(frame(b"F", payload), t.deadline)
                except Fault as exc:
                    require(exc.code == "TIME_LIMIT", "unexpected late frame error")
                else:
                    raise AssertionError("late frame trusted")
            elif mode == "partial":
                t.consume(frame(b"F", payload[:-1]), tick)
            status = "timed_out"
        elif mode in ("error_unknown", "error_known", "timeout", "warning", "wrong_identity",
                      "tamper", "scope_lost"):
            method(1, "failures", "13 != 17 first difference")
            method(2, "passed" if mode in ("error_known", "warning") else "running")
            if mode != "warning":
                status = "timed_out" if mode == "timeout" else "error"
        elif mode == "broken":
            for i in (1, 2):
                method(i, "failures", f'page={i}&page_size={i+1} HTTP 422 {{"missing":"limit"}}')
        elif mode == "wrong":
            method(1, "passed")
            method(2, "failures", "[1, 2, 3] != [4, 5, 6]")
        else:
            method(1, "passed")
            method(2, "passed")
        if status == "completed" or mode == "error_known":
            code = int(bool(counts["failures"]))
            event("done", error="RUNNER_ERROR" if mode=="error_known" else None, **counts)
            t.consume(frame(b"X", str(code).encode("ascii")), tick+.001)
            try:
                t.verify()
            except Fault as exc:
                require(mode=="error_known" and exc.code=="RUNNER_ERROR", "invalid final event")
        t.facts.update(scope_mismatch=t.scope.mismatch, final_received=t.final_at is not None,
                       exit_received=t.exited_at is not None)
    else:
        status = "error"
        t.started = False if mode=="not_started" else None
    call.started = t.started
    facts = dict(t.facts, operation=RUN_TESTS, group_id=plan.group_id, modules=list(plan.modules),
                 workspace_id=call.snapshot.workspace_id, task_id=task_id, commit_id=call.snapshot.commit_id,
                 execution_id=call.execution_id, image_id=image_id)
    if mode == "warning":
        facts.update(cleanup_warning="controlled")
    if mode == "wrong_identity":
        facts["commit_id"] = "b"*40
    if mode == "scope_lost":
        facts["runner_error"] = "SCOPE_CHANGED"
    if status == "error":
        facts.update(stage="verify", error_code="RUNNER_ERROR")
    if status == "timed_out":
        facts.update(stage="run", error_code="TIME_LIMIT")
    receipt = SandboxResult(status, t.started, t.exit_code, facts, t.output.value(), 0)
    call.seal(receipt)
    if mode == "tamper":
        facts["ran_case_ids"] = []
    return receipt, start, t.deadline


class ScriptedInput:
    """No Docker backend. Only discovery records and test protocol frames are scripted."""
    def __init__(self, ws):
        from environment.sandbox.images import Image
        self.workspaces = ws
        self.images = {r: Image(r, "sha256:" + "1"*64) for r in ("general", "data", "web")}
        self.calls = 0
        self.mode = "fixed"

    def execute(self, task_id, operation, image_id, execution_plan, timeout_seconds):
        ws = self.workspaces
        require(ws.catalog.authorize(task_id, operation, image_id, execution_plan), "catalog authorization")
        if operation == DISCOVER:
            scan = ws.catalog._tasks[task_id].scan
            job, = (i for i, root in enumerate(scan.discovery_roots)
                    if any(m["path"] == FILES[0] for m in root["modules"]))
            record = dict(job=job, seq=0, branch="repository", retry=False,
                          item=dict(status="ready", path=FILES[0], cases=METHODS,
                                    sha256=scan.structures[FILES[0]]["sha256"]))
            return SandboxResult("completed", True, 0, dict(discovery_status="completed",
                                 records=[record]), {}, 0)
        self.calls += 1
        require(operation == RUN_TESTS and 0 < timeout_seconds <= 15, "invalid limit")
        result, self.started, self.deadline = scripted_receipt(
            self.mode, execution_plan, image_id, task_id, timeout_seconds)
        return result


class DevelopmentObserver(Observer):
    """Explicitly omit engine proof. Records cannot satisfy the real acceptance criteria."""
    def capture(self, op, rec, answer):
        op.update(synthetic=True, status=answer.status)
        if op["operation"] == DISCOVER or answer.started is not True:
            return
        source = self.catalog.sandbox
        values = answer.data
        plan = self.plans[rec["task_id"], PAGE]
        try:
            op.update(project_cases(values, plan, source.started, source.deadline))
        except Halt:
            op.update(rejected_evidence=True)


def lifecycle(parent):
    """Real TaskRuntime, Git, catalog, attempt, parser, conversion, validation and cleanup."""
    from environment.sandbox.attempt import current, remaining
    obs = DevelopmentObserver()
    obs.repo_url, obs.issue_url = REPO, ISSUE
    ws = WorkspaceManager(WorkspaceConfig(parent/"data"),
                          usable_seconds=lambda tid: obs.query(tid, "usable_seconds"),
                          remaining_seconds=lambda tid: obs.query(tid, "remaining_seconds"))
    source = ScriptedInput(ws)
    catalog = CatalogManager(ws, source)
    obs.attach(catalog)
    rt = None
    rows = []
    times = []
    refusals = []
    tools = []

    @contextmanager
    def session(label="fixed"):
        task = rt.create_task(REPO, ISSUE, remote.versions[label])
        tid = task.task_id
        try:
            require(task.workspace.commit_id == remote.versions[label] and
                    task.budget.consumed_test_runs == 0 and not task.test_results and
                    [g.test_id for g in task.catalog] == [PAGE], "invalid task")
            yield task
        finally:
            obs.clock.release()
            if tid in obs.live:
                obs.close(tid)
            require(tid not in obs.live and obs.records[tid]["cleanup"][-1]["ok"], "cleanup failed")
            try:
                obs.query(tid, "remaining_seconds")
            except KeyError:
                pass
            else:
                raise AssertionError("budget still registered")

    def request(task, mode, expected, *, target=PAGE, through_tool=False):
        source.mode = mode
        n = source.calls
        if through_tool:
            tools.append(asyncio.run(tool_entry(rt, task, mode)))
            accepted = tools[-1]["has_row"]
        else:
            try:
                rt.run_registered_test(task, target)
                accepted = True
            except TestResultValidationError:
                accepted = False
        req = obs.records[task.task_id]["requests"][-1]
        result = req.get("b") or req["returned"]
        delta = req["after"]["consumed"] - req["before"]["consumed"]
        saved = req["after"]["saved"] - req["before"]["saved"]
        require(current.get() is None and obs.block is None, "stale attempt or safety stop")
        require(req["after"]["reserved"] == 0 and delta == int(result["started"] is not False)
                and saved == int(accepted) and (not accepted or req["saved_index"] == req["before"]["saved"]),
                "incorrect settlement")
        actual = (result["execution_status"], result["test_outcome"], result["tests_run"], accepted)
        require(expected == actual, "observed contract changed for " + mode)
        require(source.calls-n == req["calls"] == int(actual[0] != "rejected"), "duplicate dispatch")
        if req["calls"]:
            require(req["reserved"]["reserved"] == 1, "missing reservation")
            require(req["timeout"] <= 15 and req["timeout"] <= req["before"]["remaining"]-20+1e-6
                    and 0 < req["operations"][0]["limit"] <= req["timeout"], "time limit reset")
        if accepted and req.get("b"):
            require(req["b"] == req["returned"], "B result changed")
        rows.append(dict(input=mode, task_id=task.task_id, request=len(obs.records[task.task_id]["requests"])-1,
                         b_or_rejection=actual[:3], started=result["started"], accepted=accepted, saved_delta=saved,
                         quota_delta=delta, dispatches=req["calls"], timeout=req.get("timeout")))

    with local_remote(parent) as remote, httpx.Client(
            transport=httpx.MockTransport(local_http), trust_env=False) as client:
        obs.expected_hashes = remote.hashes
        issues = GitHubIssueClient(client)
        rt = TaskRuntime(obs, issues, clock=obs.clock)
        with obs.observe(remote, issues):
            with session("broken") as a, session("fixed") as b:
                require(a.budget is not b.budget and a.workspace.workspace_path != b.workspace.workspace_path,
                        "tasks not independent")
                for task in (b, a, b, a):
                    for name in ("remaining_seconds", "usable_seconds"):
                        value = obs.query(task.task_id, name)
                        require(obs.live[task.task_id] is task.budget and
                                0 <= value-getattr(task.budget, name)() <= .2, "budget misattribution")
                try:
                    remaining(ws._usable, "unknown", 15)
                except Fault as exc:
                    require(exc.code=="BUDGET_UNAVAILABLE", "unknown budget error")
                else:
                    raise AssertionError("unknown task accepted")
                request(a, "unknown_id", ("rejected","inconclusive",0,True), target="unknown_pr5")
                request(a, "broken", ("completed","failed",2,True))
                obs.close(a.task_id)
                obs.close(a.task_id)
                try:
                    catalog.run_tests(a.task_id, PAGE, 1)
                except EnvironmentOperationError:
                    pass
                else:
                    raise AssertionError("old task still accepted")
                request(b, "fixed", ("completed","passed",2,True))
                request(b, "zero", ("completed","inconclusive",0,True))
                request(b, "quota", ("rejected","inconclusive",0,True))
                for task in (a,b):
                    stages = {q["stage"] for q in obs.records[task.task_id]["queries"]}
                    require({"prepare","DISCOVER","RUN_TESTS"} <= stages, "incomplete lifetime")
            modes = {
                "wrong": ("completed","failed",2,True),
                "unknown_start": ("error","inconclusive",None,False),
                "not_started": ("error","inconclusive",0,True),
                "error_known": ("error","failed",2,False),
                "error_unknown": ("error","failed",None,False),
                "warning": ("completed","failed",2,True),
                "timeout": ("timed_out","failed",None,False),
                **{key: ("timed_out","inconclusive",None,False) for key in ("late","partial","forged","expected")},
                **{key: ("error","inconclusive",None,False) for key in ("wrong_identity","tamper","scope_lost")},
            }
            for mode, expected in modes.items():
                with session("wrong" if mode=="wrong" else "fixed") as task:
                    request(task, mode, expected)
                    op = obs.records[task.task_id]["requests"][0]["operations"][0]
                    if mode in ("error_known","error_unknown","timeout","warning"):
                        require(op["failures_detail"][0]["difference"], "trusted assertion missing")
                    if mode in ("late","partial","forged","expected"):
                        require(not op["failures_detail"], "untrusted failure")
            for mode in ("broken", "unknown_start", "error_unknown", "timeout"):
                with session("broken" if mode == "broken" else "fixed") as task:
                    expected = ("completed","failed",2,True) if mode == "broken" else modes[mode]
                    request(task, mode, expected, through_tool=True)
            with session() as task:
                # Exercise the real catalog before dispatch, independently of A's gates.
                for label, provider, seconds, status in (
                        ("invalid_timeout", lambda _: 15, True, "rejected"),
                        ("zero", lambda _: 0, 15, "rejected"),
                        ("second_query_zero", iter_provider(10, 0), 15, "rejected"),
                        ("exception", iter_provider(), 15, "error"),
                        ("negative", lambda _: -1, 15, "error"),
                        ("bool", lambda _: True, 15, "error"),
                        ("infinite", lambda _: float("inf"), 15, "error")):
                    before = source.calls
                    with patch.object(ws, "_usable", provider):
                        reply = catalog.run_tests(task.task_id, PAGE, seconds)
                    require(reply.execution_status.value == status and reply.started is False
                            and reply.tests_run == 0 and source.calls == before and current.get() is None,
                            "unsafe dispatch")
                    refusals.append(dict(input=label, status=status, dispatched=False))
                texts = output_checks(ws.manifest(task.task_id))
                for left, limit in ((28.7,8),(28,8),(21,1),(20.9,0),(20,0),(.6,0)):
                    obs.clock.advance(task.deadline_monotonic, left)
                    usable = obs.query(task.task_id, "usable_seconds")
                    require(abs(usable-max(0,left-20)) < 1e-6, "incorrect reserve")
                    if limit:
                        request(task, "not_started", ("error","inconclusive",0,True))
                        require(rows[-1]["timeout"] == limit, "unexpected dispatch")
                    else:
                        request(task, "no_time", ("rejected","inconclusive",0,True))
                    available = task.budget.remaining_seconds()
                    begin = ws._clock()
                    end = ws.executions._deadline(task.task_id, False, begin).end
                    times.append(dict(input=left, usable=usable, integer_limit=limit, remaining=available,
                                      cleanup_window=max(0, end-begin)))
                    require(end-begin <= min(2,available)+.005, "cleanup deadline reset")
            with patch.object(catalog, "build_test_catalog", side_effect=EnvironmentOperationError("controlled")):
                try:
                    rt.create_task(REPO, ISSUE, remote.versions["broken"])
                except TaskInitializationError as exc:
                    rollback = obs.records[exc.task_id]
                    require(exc.stage=="build_test_catalog" and rollback["cleanup"][0]["ok"]
                            and any(q["stage"]=="cleanup" for q in rollback["queries"]), "rollback lifetime")
                else:
                    raise AssertionError("unexpected successful initialization")
            require(not ws.registry.current() and not obs.live and not catalog._tasks and not obs.block, "leak")
            # Terminal counterexample. No extending the clock to get a clean result.
            try:
                with session() as task:
                    obs.clock.advance(task.deadline_monotonic, 0)
                    request(task, "expired", ("rejected","inconclusive",0,True))
                    deadline = ws.executions._deadline(task.task_id, False, ws._clock())
                    require(deadline.end <= ws._clock(), "expired time regranted")
            except Halt:
                last = obs.records[task.task_id]["cleanup"][-1]
                with ws.registry.transaction() as db:
                    pending = [r[0] for r in db.execute(
                        "SELECT resource_type FROM pending_cleanup WHERE task_id=?", (task.task_id,))]
                require(last.get("absent") and last["revoked"] and last["archived"]
                        and last["pending"] == 1 and pending == ["lock"] and last["remaining_executions"] == 0
                        and task.task_id not in obs.live and obs.block, "unexpected safety stop")
                expiry = dict(task_id=task.task_id, pending=pending, halted=True, remaining=0)
            else:
                raise AssertionError("zero-time cleanup behavior changed")
    faults = []
    for bad in (-1, None, True, float("nan"), float("inf"), "error"):
        def invalid(_):
            if bad == "error":
                raise ValueError
            return bad
        try:
            remaining(invalid, "unknown", 15)
        except Fault as exc:
            faults.append(exc.code)
    require(faults == ["BUDGET_UNAVAILABLE"]*6, "invalid query accepted")
    return dict(synthetic_sandbox=True, observations=rows, budgets=times, query_faults=faults, tools=tools,
                catalog_gates=refusals, text_limits=texts, expired_cleanup=expiry,
                rollback_task=rollback["task_id"], records=list(obs.records.values()))


def iter_provider(*values):
    seq = iter(values)
    return lambda _: next(seq)


async def tool_entry(runtime, task, mode):
    """Exercise A's actual model-facing tool, with a local proposal and no model."""
    from agent.context import InvestigationContext, encode
    from agent.model import ModelResponse, ModelToolCall
    from agent.orchestrator import InvestigationResult
    from agent.report import _test
    from agent.tools import ToolExecutor
    ctx = InvestigationContext(task)
    call = ModelToolCall("run_registered_test", {"test_id": PAGE})
    executor = ToolExecutor(runtime, task, None, ctx, allow_tests=True)
    reply = await executor.execute(InvestigationResult(task.task_id, task.workspace.commit_id,
                                                        ModelResponse("", (call,))))
    text = encode(asdict(reply))
    require(len(text) <= 4000 and MARK not in text and len(reply.data) == len(task.test_results) <= 1,
            "unsafe tool output")
    if reply.data:
        _test(task, ctx.history[-1], reply.data[0])
    return dict(task_id=task.task_id, input=mode, serialized_chars=len(text), has_row=bool(reply.data),
                has_text=bool(reply.data and reply.data[0].get("text")), truncated=reply.truncated,
                error=reply.error, report_valid=True if reply.data else None)


def output_checks(snapshot):
    from environment.results import result
    from environment.sandbox.protocol import Output
    def convert(output):
        return result(snapshot, PAGE, "completed", "受控", started=True, ran=2, code=0,
                      outcome="passed", output=output)

    rows = []
    fixed = len(convert({}).summary)
    for n in (3999, 4000, 4001):
        res = convert(dict(stdout="文"*(n-fixed-2), stderr="中文"))
        size = len(res.stderr) + len(res.stdout) + len(res.summary)
        require(res.stderr == "中文" and size <= min(n, 4000) and res.truncated == (n > 4000)
                and (n > 4000 or size == n), "text boundary")
        rows.append(dict(input_chars=n, returned=size, truncated=res.truncated))
    stream = Output(limit=32)
    stream.append(b"O", b"to")
    stream.append(b"O", b"ken=PR5_SYNTHETIC_VALUE_71642\n")
    stream.append(b"E", b"x"*64 + b"\n")
    upstream = stream.value()
    require("71642" not in str(upstream) and upstream["truncated"] and convert(upstream).truncated,
            "stream redaction or clipping")
    return dict(boundary=rows, upstream=True, synthetic_marker_absent=True)
