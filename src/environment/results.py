"""Convert a single attributed execution to the shared result, without quota effects."""
from collections import Counter
import hashlib
import re

from shared.config import DEFAULTS
from shared.display import streams as mask_fields, diagnostic as mask_reason
from shared.contracts import ExecutionStatus, TestOutcome, TestResult
from sandbox_images.redaction import line, scrub, _PEM

from .discovery.groups import SENSITIVE
from .sandbox.cases import natural
from .sandbox.model import RUN_TESTS, SandboxResult

_ORDER = ("失败", "异常", "跳过", "未确认", "通过")
_LABELS = dict(failures="失败", passed="通过", errors="异常", skipped="跳过", fixtures_skipped="跳过")
_UNKNOWN = dict(expected_failures="expectedFailure 预期失败",
                unexpected_successes="unexpectedSuccess 意外成功", partial="部分跳过",
                running="已启动，缺少终态")
_LOG_KEY = re.compile(r"HTTP [45]\d\d|AssertionError|Traceback|Error:|Exception:")


def _clip(value, limit):
    if len(value) <= limit:
        return value
    return value[:max(0, limit - 1)] + "…"[:limit]


def _log(text, budget):
    if len(text) <= budget:
        return text
    if not budget:
        return ""
    match = _LOG_KEY.search(text)
    start = max(0, (match.start() - budget // 4) if match else len(text) - budget + 1)
    return _clip(("…" if start else "") + text[start:], budget)


def _texts(header, rows, output, clipped, limit):
    # First try the full evidence, then reserve a short line per important position.
    total = Counter(k for k, _, _ in rows)
    full = [f"{k}　{name} {why}".rstrip() for k, name, why in rows]
    summary = "\n".join([header, *full])
    streams, reservations = {}, {}
    for key in ("stderr", "stdout"):
        raw = scrub(mask_fields(_PEM.sub("[redacted]", output.get(key, ""))))
        raw = "".join(c if c == "\n" or c.isprintable() else " " for c in raw)
        streams[key] = re.sub(r"(?m)^(?=(?:失败|通过|跳过|异常|未确认)(?:\s|[：:]))", "[日志] ", raw)
        hint = _LOG_KEY.search(streams[key])
        reserve = min(240, len(streams[key]), limit // 8)
        reservations[key] = reserve if hint and hint[0] not in summary else 0
    summary_limit = limit - sum(reservations.values())
    if len(summary) > summary_limit:
        clipped = True
        lines = [header]
        left = summary_limit - len(header)
        omitted = total.copy()
        for k, name, why in rows:
            short = name if len(name) <= 96 else "…" + name[-95:]
            value = f"{k}　{short} {_clip(why, 176)}".rstrip()
            omitted[k] -= 1
            reserve = sum(len(f"\n{label}另有 {n} 例未展开") for label, n in omitted.items() if n)
            if len(value) + 1 + reserve > left:
                omitted[k] += 1
                break
            lines.append(value)
            left -= len(value) + 1
        lines.extend(f"{k}另有 {omitted[k]} 例未展开" for k in _ORDER if omitted[k])
        summary = _clip("\n".join(lines), summary_limit)
    left = limit - len(summary)
    logs = {}
    for key, raw in streams.items():
        reservations.pop(key)
        logs[key] = _log(raw, left - sum(reservations.values()))
        left -= len(logs[key])
        clipped |= len(logs[key]) < len(raw)
    assert len(summary) + len(logs["stdout"]) + len(logs["stderr"]) <= limit
    return summary, logs["stdout"], logs["stderr"], clipped or output.get("truncated") is True


def result(snapshot, test_id, status, reason, *, started=False, ran=0, code=None,
           outcome="inconclusive", rows=(), output=None, clipped=False):
    limit = min(4000, DEFAULTS.execution.max_tool_output_chars)
    if started is True:
        header = f"{test_id}　{status} / {outcome}　{reason}"
    else:
        header = ("未启动" if started is False else "启动未知，最终数量未知") + "　" + line(reason)
    values = _texts(header, rows, output or {}, clipped, limit)
    return TestResult(snapshot.task_id, test_id, snapshot.commit_id, ExecutionStatus(status),
                      TestOutcome(outcome), code, 0, *values, started, ran,
                      _clip(line(reason), 160) if status == "rejected" else None)


def unavailable(call):
    return result(call.snapshot, call.group.test_id, "error", "执行回执归属或格式异常，已隔离",
                  started=call.started, ran=0 if call.started is False else None)


def _bound(call, receipt):
    if type(receipt) is not SandboxResult or receipt is not call.receipt or not call.claimed:
        return False
    if call.fingerprint != call.digest(receipt):
        return False
    data = receipt.data
    group, snapshot = call.group, call.snapshot
    if (receipt.started is not call.started or receipt.started is not None and type(receipt.started) is not bool
            or data.get("operation") != RUN_TESTS or data.get("group_id") != group.test_id
            or data.get("modules") != list(group.plan.modules)):
        return False
    ids = dict(task_id=snapshot.task_id, workspace_id=snapshot.workspace_id, commit_id=snapshot.commit_id,
               image_id=group.image_id, execution_id=call.execution_id)
    if call.execution_id is None:
        return receipt.started is False and not ids.keys() & data.keys()
    if (not re.fullmatch("[a-f0-9]{32}", call.execution_id)
            or any(data.get(k) != v for k, v in ids.items())):
        return False
    return (receipt.started is not True or
            (data.get("start_source") == "supervisor.exec"
             and data.get("plan_digest") == hashlib.sha256(group.plan.payload()).hexdigest()))


def _rows(selected, cases, interrupted):
    rows = []
    for index, name in enumerate(selected):
        item = cases.get(index, {})
        category = item.get("category")
        label = _LABELS.get(category, "未确认")
        why = line(mask_reason(item.get("reason", "")))
        if label == "跳过" and not why:
            why = "未提供理由"
        if "blocked" in item:
            why = f"初始化阻断，未进入方法 {line(item['blocked'])} {why}"
        if label == "未确认":
            why = _UNKNOWN.get(category, "中断未到达" if interrupted else "缺少证据") + " " + why
        if item.get("sub_skip"):
            why += f" 子测试通过 {item['sub_pass']}，跳过 {item['sub_skip']}"
        display = "[已隐藏]" if SENSITIVE.search(name) else line(name)
        rows.append((label, f"#{index + 1} {display}", why.strip()))
    return sorted(rows, key=lambda r: _ORDER.index(r[0]))


def convert(call, receipt):
    if not _bound(call, receipt):
        return unavailable(call)
    data, status, started = receipt.data, receipt.status, receipt.started
    test_id = call.group.test_id
    diagnostic = " ".join(line(str(data[k])) for k in ("stage", "error_code") if data.get(k))
    if data.get("cleanup_warning"):
        diagnostic += " 回收待确认 " + line(data["cleanup_warning"])
    if data.get("record_warning"):
        diagnostic += " 执行记录写入告警"
    if started is not True:
        rejected = started is False and status == "rejected" and receipt.exit_code is None
        return result(call.snapshot, test_id, "rejected" if rejected else "error",
                      diagnostic or "未获得启动确认", started=started, ran=0 if started is False else None)

    selected = call.group.plan.selected_case_ids
    cases = data.get("case_results", {})
    if any(not natural(i) or i >= len(selected) or row["test"] != selected[i]
           for i, row in cases.items()):
        return unavailable(call)
    code = receipt.exit_code
    if code is not None and (not natural(code) or code > 255 or not data.get("exit_received")
                             or data.get("signal")):
        status, code = "error", None
    starts = data.get("ran_case_ids", [])
    confirmed = [cases[i]["test"] for i in sorted(cases) if "blocked" not in cases[i]]
    if starts[:len(confirmed)] != confirmed:
        return unavailable(call)
    ran = data.get("final_ran")
    if (not natural(ran) or data.get("counts_complete") is not True
            or not data.get("final_received") or ran != len(starts) or ran != data.get("ran")):
        ran = None
        if data.get("load_issues") and not starts and data.get("final_received"):
            ran = 0
    if data.get("runner_error") == "SCOPE_CHANGED":
        # The process exit is independent of the untrusted method identities.
        cases, confirmed, status = {}, [], "error"
        if starts:
            ran = None
    if data.get("scope_mismatch"):
        diagnostic += " 用例身份或顺序异常"
    if data.get("scope_mismatch") or status not in ("completed", "timed_out", "error"):
        status = "error"
    rows = _rows(selected, cases, status != "completed")
    counts = Counter(k for k, _, _ in rows)
    if status == "completed":
        expected = int(any(data[k] for k in ("failures", "errors", "unexpected_successes")))
        if (ran is None or code != expected or data.get("scope_verified") is not True
                or data.get("runner_error") or data.get("discovered") != len(selected)
                or len(cases) != len(selected) or len(confirmed) != ran
                or any("blocked" not in row and "terminal_at" not in row for row in cases.values())):
            status = "error"
            diagnostic += " 终态、范围或计数冲突"
    outcome = "inconclusive"
    if counts["失败"] and ran != 0:
        if any(row["category"] == "failures" and "assertion_at" not in row for row in cases.values()):
            return unavailable(call)
        outcome = "failed"
        if status == "completed" and not code:
            status = "error"
    elif (status == "completed" and code == 0 and ran and counts["通过"] == ran == len(selected)
          and not data["fixture_events"]):
        outcome = "passed"
    amount = f"运行 {ran} 例" if ran is not None else f"已确认至少启动 {len(confirmed)} 例，最终数量未知"
    totals = "，".join(f"{k} {counts[k]}" for k in _ORDER)
    header = f"登记 {len(selected)} 例，{amount}。{totals}。{diagnostic}"
    teardown = [e for e in data["fixture_events"] if e["fixture"].startswith("tearDown")]
    if teardown:
        extra = teardown[0]
        header += f" 收尾夹具事件 {len(teardown)} 项 " + line(extra["fixture"] + " " + mask_reason(extra["reason"]))
    return result(call.snapshot, test_id, status, header, started=True, ran=ran, code=code,
                  outcome=outcome, rows=rows, output=receipt.output,
                  clipped=bool(len(teardown) > 1 or data.get("diagnostics_truncated") or data.get("ids_truncated")))
