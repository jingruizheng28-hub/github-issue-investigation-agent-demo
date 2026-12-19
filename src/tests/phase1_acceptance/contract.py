"""Controlled developer counterexamples. No synthetic dispatch can pass a real path."""
import asyncio
from dataclasses import asdict, replace
import uuid

from agent import BudgetState, TaskRuntime, TaskSession, TestResultValidationError
from shared import (ExecutionStatus as S, IssueInfo, TaskRequest, TaskStatus,
                    TestCatalogEntry, TestOutcome as O, TestResult, WorkspaceResult)

from .report import check
from .samples import ISSUE, PAGE, REPO


class Counterexample:
    """Only for the isolated A validation probes, never an EnvironmentPort for acceptance."""

    def __init__(self):
        self.calls = 0

    def run_tests(self, task_id, test_id, timeout_seconds):
        self.calls += 1
        self.timeout = timeout_seconds
        return self.value


def setup():
    source = Counterexample()
    tid = uuid.uuid4().hex
    task = TaskSession(tid, TaskRequest(tid, REPO, ISSUE), IssueInfo(REPO[19:], 1, "probe", "", ISSUE),
                       BudgetState(), WorkspaceResult(tid, "unused", "a"*40, "probe"), TaskStatus.READY)
    task.catalog = [TestCatalogEntry(PAGE, "probe", "adapter")]
    source.value = TestResult(tid, PAGE, task.workspace.commit_id, S.COMPLETED, O.PASSED,
                              0, 1, "controlled", "", "", False, True, 1)
    return TaskRuntime(source, None), task, source


UNKNOWN = dict(execution_status=S.ERROR, test_outcome=O.INCONCLUSIVE, exit_code=None, tests_run=None)
NEGATIVES = {
    "task": dict(task_id="other"), "group": dict(test_id="other"), "commit": dict(commit_id="b"*40),
    "enum": dict(test_outcome="passed"), "status": dict(execution_status="completed"),
    "bool_count": dict(tests_run=True), "bool_code": dict(exit_code=False),
    "text": dict(stdout="x"*4001), "bad_exit": dict(exit_code=1),
    "missing_field": {}, "completed_unknown": dict(tests_run=None),
    "rejected_started": dict(execution_status=S.REJECTED, test_outcome=O.INCONCLUSIVE,
                             tests_run=0, exit_code=None, rejection_reason="probe"),
    "failed_zero": dict(test_outcome=O.FAILED, tests_run=0, exit_code=1),
    "unknown_with_exit": dict(UNKNOWN, started=None, exit_code=0),
    "unknown_counted": dict(UNKNOWN, started=None, tests_run=1),
    "no_process_exit": dict(UNKNOWN, started=False, tests_run=0, exit_code=1),
    "rejected_unknown": dict(UNKNOWN, execution_status=S.REJECTED, started=None,
                             tests_run=0, rejection_reason="probe"),
    "completed_no_exit": dict(test_outcome=O.INCONCLUSIVE, exit_code=None),
    "completed_reason": dict(rejection_reason="not rejected"),
    "failed_zero_interrupted": dict(UNKNOWN, tests_run=0, test_outcome=O.FAILED),
    "missing_start": {},
}
NULLS = {
    "unknown_start": dict(UNKNOWN, started=None), "unknown_count": UNKNOWN,
    "zero_confirmed": dict(test_outcome=O.INCONCLUSIVE, tests_run=0),
    "not_started": dict(UNKNOWN, started=False, tests_run=0),
}
INTERRUPTED = {
    "prior_failure_known": dict(UNKNOWN, tests_run=2, test_outcome=O.FAILED),
    "prior_failure_unknown": dict(UNKNOWN, test_outcome=O.FAILED),
}
TIMEOUTS = {
    "prior_failure_timeout": dict(UNKNOWN, execution_status=S.TIMED_OUT, test_outcome=O.FAILED),
    "timeout_unknown_count": dict(UNKNOWN, execution_status=S.TIMED_OUT),
    "timeout_known_count": dict(UNKNOWN, execution_status=S.TIMED_OUT, tests_run=1),
}


def validate(changes, label, valid):
    rt, task, src = setup()
    first = rt.run_registered_test(task, PAGE)
    src.value = replace(first, **changes)
    if label == "missing_field":
        del src.value.tests_run
    if label == "missing_start":
        del src.value.started
    try:
        returned = rt.run_registered_test(task, PAGE)
        accepted = returned is src.value
    except TestResultValidationError:
        accepted = False
    used = task.budget.consumed_test_runs
    reserved = task.budget.reserved_test_slots
    saved = len(task.test_results)
    started = getattr(src.value, "started", None)
    return dict(input=label, accepted=accepted, expected=valid, saved=saved, consumed=used,
                saved_delta=saved-1, consumed_delta=used-1, previous_intact=task.test_results[0] is first,
                execution_status=src.value.execution_status, test_outcome=src.value.test_outcome,
                state=task.status.value, missing=[k for k in ("started", "tests_run") if not hasattr(src.value, k)],
                reserved=reserved, calls=src.calls, started=started,
                tests_run=getattr(src.value, "tests_run", None), exit_code=src.value.exit_code,
                ok=accepted is valid and saved == 1 + int(valid) and task.test_results[0] is first
                and (not valid or task.test_results[-1] is src.value)
                and used == 1 + int(started is not False) and reserved == 0 and src.calls == 2)


async def tool(label, changes):
    from agent.context import InvestigationContext, encode
    from agent.model import ModelResponse, ModelToolCall
    from agent.orchestrator import InvestigationResult
    from agent.report import _test, ReportError
    from agent.tools import ToolExecutor

    rt, t, src = setup()
    src.value = replace(src.value, **changes)
    before = asdict(src.value)
    ctx = InvestigationContext(t)
    executor = ToolExecutor(rt, t, None, ctx, allow_tests=True)
    call = ModelToolCall("run_registered_test", {"test_id": PAGE})
    proposal = InvestigationResult(t.task_id, t.workspace.commit_id, ModelResponse("", (call,)))
    response = await executor.execute(proposal)
    row = response.data[0] if response.data else {}
    serialized = encode(asdict(response))
    report_ok = with_text = None
    if row:
        report_ok = with_text = False
        try:
            _test(t, ctx.history[-1], row)
            report_ok = True
        except (ReportError, TestResultValidationError):
            pass
        try:
            # Counterfactual only. Do not mutate the actual response or report validator.
            _test(t, ctx.history[-1], dict(row, text=src.value.summary))
            with_text = True
        except (ReportError, TestResultValidationError):
            pass
    text = row.get("text", "")
    v = src.value
    consistent = (row.get("source_type") == "test" and row.get("execution_status") == v.execution_status.value
                  and row.get("test_outcome") == v.test_outcome.value
                  and "started" in row and row["started"] is v.started
                  and "tests_run" in row and row["tests_run"] == v.tests_run)
    ok = (report_ok and consistent and text and v.summary.startswith(text) and len(serialized) <= 4000
          and "RAW_ONLY" not in serialized and asdict(v) == before and t.test_results == [v]
          and (response.truncated if v.truncated or len(text) < len(v.summary) else True)
          and t.budget.consumed_test_runs == 1 and src.calls == 1)
    return dict(input=label, text=bool(text), fields=consistent, serialized_chars=len(serialized),
                hypothetical_chars=len(encode(asdict(replace(response, data=(dict(row, text=v.summary),)))))
                if row else None, report_with_text=with_text, raw_exposed="RAW_ONLY" in serialized,
                summary_chars=len(v.summary), input_truncated=v.truncated, has_row=bool(row),
                state=t.status.value, consumed=t.budget.consumed_test_runs, reserved=t.budget.reserved_test_slots,
                calls=src.calls, source_unchanged=asdict(v)==before, error=response.error,
                truncated=response.truncated, report=report_ok, saved=len(t.test_results), ok=bool(ok))


def probe(key):
    if key == "E27":
        rows = []
        for n in (28.7, 28, 21, 20.9, 20, .6, 0):
            stamp = [0.]
            a, b = BudgetState(clock=lambda: stamp[0]), BudgetState(clock=lambda: 0.)
            stamp[0] = 120 - n
            rows.append(dict(input=n, remaining=a.remaining_seconds(), usable=a.usable_seconds(),
                             timeout=a.effective_test_timeout(), other=b.remaining_seconds(),
                             ok=abs(a.usable_seconds() - max(0, n-20)) < 1e-6 and b.remaining_seconds() == 120))
        return check("unverified", "仅验 A 独立预算，缺 A 按任务查询、回滚、注销和异常查询接口"), rows
    if key == "E28":
        cases = dict(pagination=dict(summary="HTTP 422 missing limit", test_outcome=O.FAILED, exit_code=1,
                                     stdout="RAW_ONLY"),
                     unknown_start=NULLS["unknown_start"], unknown_count=UNKNOWN,
                     interrupted=INTERRUPTED["prior_failure_unknown"], long=dict(summary="z"*4000),
                     escaped=dict(summary='"\\'*1500), truncated=dict(truncated=True))
        rows = [asyncio.run(tool(label, changes)) for label, changes in cases.items()]
    else:
        cases = {"E22": NEGATIVES, "E23": NULLS, "E25": INTERRUPTED, "E26": TIMEOUTS}[key]
        rows = [validate(changes, name, key != "E22") for name, changes in cases.items()]
    bad = [r["input"] for r in rows if not r["ok"]]
    facts = dict(controlled=True, total=len(rows), conflicts=bad)
    if key == "E26":
        return check("unverified", "受控超时输入只观察现版 A，先失败再超时的组合待确认", facts), rows
    if bad:
        return check("failed", "真实 A 受控反例与目标契约不符", facts), rows
    return check("unverified", "A 受控自测符合预期，仍需正式跨层证据", facts), rows
