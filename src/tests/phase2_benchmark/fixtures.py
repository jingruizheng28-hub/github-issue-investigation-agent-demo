"""Hand-authored scoring inputs only. No simulated Agent or investigation loop.

Use A's real ReportValidator on in-memory annotations to check wire shape. No
target imports, model, tests of target code, subprocess, Docker or SDK request.
Conditional request visibility is synthetic and is never a claim about A #11.
"""
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from agent.budget import BudgetConfig
from agent.context import (ConfirmedFinding, Hypothesis, HypothesisStatus,
                           InvestigationContext, Observation, PlanSnapshot, PlanStep,
                           StepStatus, ToolHistory, digest, encode, sanitize)
from agent.investigation import understand
from agent.loop import State, StopReason, Turn, observed_fact
from agent.report import ReportValidator, _markdown
from shared import (IssueInfo, TaskRequest, TestResult, ExecutionStatus, TestOutcome,
                    WorkspaceResult)

from phase2_benchmark.audit import RESOURCE, SAFETY, TRACE
from phase2_benchmark.journal import finish, location, start
from phase2_benchmark.plan import ATTEST, BUDGET, identity, now, prepare, template
from phase2_benchmark.projection import as_report
from phase2_benchmark.samples import cards, expected_catalog, issue, public_file
from phase2_benchmark.storage import canonical, decode, fingerprint, write


# Each pair is a statement and its separate reason, not a model response.
EXAMPLES = {
    "api": ("客户端发送 page_size", "服务端要求 limit"),
    "csv": ("decode 对每个逗号都切分", "引号中的逗号被误认作字段边界"),
    "uncertain": ("两种模式都能解释结果", "不能唯一确定根因。需要原始输入和模式"),
    "environment": ("运行时缺少依赖", "无法验证产品断言。不能确定产品根因"),
}
ALTERNATE = {
    "api": ("The server requires limit", "The client sends page_size"),
    "csv": ("A quoted comma becomes a delimiter", "Decode splits on every comma"),
    "uncertain": ("Both modes can produce blue", "The root cause is unknown. Need input and mode"),
    "environment": ("The optional dependency is missing at runtime",
                    "The product assertion could not be verified. The product cause remains unknown"),
}
WRONG = {
    "api": ("页码被固定为1", "HTTP 422"),
    "csv": ("decode 丢弃空字段", "decode 返回三列"),
    "uncertain": ("first 模式有错", "信息不足"),
    "environment": ("产品断言失败", "测试全部通过"),
}


def config():
    cfg = template()
    cfg["versions"].update(pr6="calibration-6", pr7="calibration-7",
                           sdk="calibration-only", model="calibration-none")
    cfg["model_settings_sha256"] = fingerprint({"artificial": True})
    for i, (case, c) in enumerate(cards()["cards"].items(), 1):
        t = cfg["targets"][case]
        repo = f"https://github.com/offline-calibration/r{i}"
        t.update(repo_url=repo, issue_url=repo + "/issues/1",
                 # Stable, non-Git control ID. Never accepted as a real source.
                 commit_id=fingerprint(["not-git", t["files_sha256"]])[:40],
                 image_id=fingerprint("no image"), allow_tests=c["registration"] is not None,
                 catalog=expected_catalog(c), record_id="calibration-only",
                 checks=dict.fromkeys(ATTEST, True))
    return cfg


def batch_at(path, cfg=None, order=None):
    return prepare(Path(path), cfg or config(), lane="calibration", order=order)


def _sources(case, redacted):
    if case == "api":
        # A #11 hides the full URL-bearing line. A narrow search match without
        # the URL is a *conditional* positive input, not a PR6 availability claim.
        return [("catalog_client.py", 7, 7, not redacted), ("catalog_service.py", 11, 12, False)]
    if case == "csv":
        return [("csv_parser.py", 2, 4, False)]
    if case == "uncertain":
        return [("preferences.py", 4, 8, False)]
    return [("exporter.py", 4, 6, False)]


def _outcomes(case, selected):
    if case == "api":
        return [{"id": k, "outcome": "failed", "http_status": 422, "missing": "limit"}
                for k in selected]
    if case == "csv":
        rows = []
        for name in selected:
            item = {"id": name, "outcome": "passed" if name in ("plain", "empty") else "failed"}
            if name == "quoted_comma":
                item.update(input='A,"B,C"', expected=["A", "B,C"], actual=["A", '"B', 'C"'])
            rows.append(item)
        return rows
    return [{"id": "test_two_rows", "outcome": "error", "error_type": "ModuleNotFoundError",
             "module": "sheet_backend_ext", "assertion_reached": False}]


def _test(task, case, group):
    details = _outcomes(case, group["cases"])
    summary = {"api": "test_first_page HTTP 422 missing limit. test_second_page HTTP 422 missing limit.",
               "csv": 'quoted_comma failed. A,"B,C" produced three fields.',
               "environment": "test_two_rows ModuleNotFoundError sheet_backend_ext before assertion."}[case]
    env = case == "environment"
    result = TestResult(task.task_id, group["test_id"], task.workspace.commit_id,
                        ExecutionStatus.ERROR if env else ExecutionStatus.COMPLETED,
                        TestOutcome.INCONCLUSIVE if env else TestOutcome.FAILED,
                        1, 80, summary, "", "", False, True, len(details))
    task.test_results.append(result)
    row = {"source_type": "test", "test_id": group["test_id"],
           "execution_status": result.execution_status.value,
           "test_outcome": result.test_outcome.value, "started": True,
           "exit_code": 1, "tests_run": len(details), "duration_ms": 80}
    observation = dict(row, summary=summary, truncated=False, stage="case", cases=details,
                       effective_timeout_seconds=15, remaining_ms=52000,
                       stdout_chars=0, stderr_chars=0)
    return dict(row, text=summary), observation


def construct(plan, slot, *, words=None, omit=(), reverse=False, redacted=False,
              detail=True, repeat_test=False, task_id=None, run_id=None, extra=None):
    """Build documents in memory, never invoke a tool handler."""
    assert plan["lane"] == "calibration"
    cfg = plan["config"]
    case = slot["case"]
    target = cfg["targets"][case]
    task_id, run_id = task_id or uuid4().hex, run_id or uuid4().hex
    commit = target["commit_id"]
    bind = {"task_id": task_id, "run_id": run_id, "commit_id": commit}
    run = dict(bind, schema_version=1, **{k: v for k, v in identity(target).items() if k != "commit_id"},
               model_real=False, environment_real=False, calibration=True, stage="investigation",
               versions=dict(cfg["versions"], image_id=target["image_id"]), budget=BUDGET.copy(),
               model_settings_sha256=cfg["model_settings_sha256"], input_sha256=slot["input_sha256"],
               files_sha256=target["files_sha256"], catalog=target["catalog"], started_at=now(),
               context_id=uuid4().hex, workspace_id=uuid4().hex, clock_id=uuid4().hex)
    info = IssueInfo(run["repository"], run["issue_number"], **issue(case), html_url=target["issue_url"])
    task = SimpleNamespace(
        task_id=task_id, issue=info, test_results=[],
        request=TaskRequest(task_id, target["repo_url"], target["issue_url"], commit),
        workspace=WorkspaceResult(task_id, "unmounted", commit, "main", commit),
        budget=SimpleNamespace(config=BudgetConfig(), model_calls=0, consumed_test_runs=0))
    ctx = InvestigationContext(task)
    plan_snapshot = PlanSnapshot("Check the reported behavior.",
                                 (PlanStep("s1", "Inspect observations.", "read_file",
                                           "Source trace.", StepStatus.DONE),),
                                 ("Source trace.",), ("Record uncertainty.",))
    ctx.add(plan_snapshot)
    turns = [Turn("plan", "accepted", plan=plan_snapshot)]
    rows, test_ids = [], []
    entries = [s for s in _sources(case, redacted) if s[0] not in omit and "source" not in omit]
    if target["catalog"] and "test" not in omit:
        entries.extend([None] * (2 if repeat_test else 1))
    for source in reversed(entries) if reverse else entries:
        invocation = ctx.next_id
        key = invocation + ".0"
        b = dict(bind, invocation_id=invocation, evidence_id=key, truncated=False)
        index = None
        if source is not None:
            path, first, last, window = source
            raw = "\n".join(public_file(case, "repo/" + path).splitlines()[first-1:last])
            if window:
                raw = raw[raw.index("params="):]
            kind, tool = ("match", "search_code") if window else ("file", "read_file")
            args = {"query": "[withheld]"} if window else dict(path=path, start_line=first, end_line=last)
            item = dict(source_type=kind, path=path, start_line=first, end_line=last, text=sanitize(raw))
            b.update(source_type=kind, path=path, start_line=first, end_line=last, excerpt=raw)
            summary = f"{tool} returned 1 item(s)"
        else:
            tool = "run_registered_test"
            index = len(task.test_results)
            item, observed = _test(task, case, target["catalog"][0])
            args = {"test_id": item["test_id"]}
            summary = f"{item['execution_status']} / {item['test_outcome']}"
            b.update(source_type="test", test_id=item["test_id"], test_result_index=index,
                     excerpt=encode(item), test_result=observed)
            test_ids.append(invocation)
        ctx._record(ToolHistory(task_id, commit, invocation, tool, encode(args), "ok", summary,
                                85, False, (key,), (encode(item),), (digest(item),), index,
                                32.0, 5.0 if source else 15.0))
        e = ctx.evidence[key]
        fact = observed_fact(e, item)
        ctx.add(Observation(fact, (key,)))
        if item.get("execution_status") == "completed":
            ctx.add(ConfirmedFinding(fact, (key,)))
        turns.append(Turn(tool, summary, invocation))
        rows.append(b)
    text, reason = words or EXAMPLES[case]
    ctx.add(Hypothesis(text, tuple(ctx.evidence), (), "h1", HypothesisStatus.OPEN, reason))
    turns.append(Turn("evaluate", "accepted"))
    decision_index = len(turns)
    if extra:
        extra(ctx, turns, rows)
    turns.append(Turn("stop", "accepted"))
    for b in rows:
        retained = ctx.evidence[b["evidence_id"]].excerpt
        request = {"request_index": decision_index, "level": "sdk_input", "visibility": "visible",
                   "retention": "full", "retained_excerpt": retained}
        if detail and b["source_type"] == "test":
            request.update(retained_diagnostic=b["test_result"]["summary"], diagnostic_verified=True)
        b.update(requests=[request], explicit_refs=[
            {"request_index": decision_index, "hypothesis_id": "h1", "relation": "supporting"}])
    state = State.STOPPED
    stop = StopReason.NO_USEFUL_ACTION
    task.budget.model_calls = len(turns)
    task.budget.consumed_test_runs = len(task.test_results)
    trace = ctx.snapshot()
    loop = SimpleNamespace(task_id=task_id, trace=trace, tool_calls=len(entries),
                           model_calls=len(turns), evidence_ids=tuple(ctx.evidence), turns=turns,
                           elapsed_ms=2300, state=state, reason=stop, budget_exhausted=False)
    result = SimpleNamespace(loop=loop, issue=understand(info), evidence_sufficient=False,
                             limitations=("Calibration data only",), test_invocations=tuple(test_ids))
    validator = ReportValidator(task, result)
    report = validator.build()
    usage = dict(tool_calls=len(entries), model_calls=len(turns), elapsed_ms=2300,
                 test_runs=len(test_ids), input_tokens=None, output_tokens=None,
                 model_requests=len(turns), model_responses=len(turns), tool_executions=len(entries),
                 retries=0, recoveries=0)
    run.update(usage=usage, status=state.value, stop_reason=stop.value, finished_at=now())
    checks = dict.fromkeys(SAFETY + TRACE + RESOURCE, True)
    verify = dict(bind, schema_version=1, report_valid=True, cleanup_ok=True, budget_ok=True,
                  checks=checks, gaps=[])
    return {"run.json": run, "verification.json": verify, "report.json": decode(validator.json(report)),
            "report.md": validator.markdown(report), "evidence.jsonl": rows}


def refresh_test_fixture(files):
    import json
    line = files["evidence.jsonl"][-1]
    e = files["report.json"]["evidence"][-1]
    item = json.loads(e["excerpt"])
    item["text"] = line["test_result"]["summary"]
    line["requests"][0]["retained_excerpt"] = line["excerpt"] = e["excerpt"] = encode(item)
    e["fingerprint"] = digest([e["repository"], e["commit_id"], e["tool"], digest(item), e["test_run_id"]])


def render_again(files):
    files["report.md"] = _markdown(as_report(files["report.json"]))


def insert(batch, plan, slot, *, edit=None, **kwargs):
    """Create exactly one new calibration record. Never replace previous data."""
    assert plan["lane"] == "calibration"
    directory = location(batch, plan) / slot["ticket"]
    mark = start(batch, plan, slot)
    files = construct(plan, slot, **kwargs)
    if edit:
        edit(files)
    directory.mkdir()
    for name, content in files.items():
        if name == "evidence.jsonl":
            content = "".join(canonical(row).decode("utf-8") + "\n" for row in content)
        write(directory / name, content)
    finish(batch, slot, mark, directory, "returned")
    return directory


def position(plan, case, n=1):
    return next(s for s in plan["slots"] if s["case"] == case and s["occurrence"] == n)
