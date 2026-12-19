"""Pure checks over captured observations. No production imports or fixture execution."""
import math
import re

from .plan import JOINT
from .report import check
from .samples import FILES, METHODS, PAGE, digest, pagination


class Findings:
    def __init__(self, replay=False):
        self.defects = []
        self.missing = []
        self.identities = set()
        self.replay = replay

    def require(self, ok, why):
        if not ok:
            self.defects.append(why)

    def need(self, ok, why):
        if not ok:
            self.missing.append(why)
        return ok

    def result(self, facts):
        reasons = list(dict.fromkeys(self.defects + self.missing))
        if reasons:
            return check("failed" if self.defects else "unverified", "、".join(reasons), facts)
        return check("passed", "身份、执行范围、状态、保存、名额与收尾符合场景预期", facts)


def measured(f, reason, *values):
    return f.need(all(type(v) in (int, float) and math.isfinite(v) for v in values), reason)


def operation(f, op, t, kind):
    f.require(op["operation"] == kind, "操作阶段不符")
    f.require(op["task_id"] == t["task_id"] and op["image_id"] == t["image_id"], "操作身份错误")
    for field, size in (("execution_id", 32), ("container_id", 64)):
        value = op.get(field)
        if f.need(isinstance(value, str) and bool(value), "缺少 " + field):
            f.require(bool(re.fullmatch("[0-9a-f]{%d}" % size, value)), "操作标识格式错误")
            f.require(value not in f.identities, "重复执行或容器身份")
            f.identities.add(value)
    ids = [op.get(k) for k in ("container_id", "inspected_id", "absent_id")]
    f.need(all(ids), "缺少容器创建、检查或消失身份")
    f.require(len({i for i in ids if i}) <= 1, "创建、检查与消失容器不一致")
    f.need(op.get("tree_gone") is True, "缺少进程树终止确认")
    for field in ("ledger", "released"):
        if f.need(op.get(field) is not None, "缺少执行账本或释放记录"):
            f.require(op[field] is True, "执行账本或释放状态异常")
    isolation = op.get("isolation") or {}
    checks = isolation.get("checks") or {}
    required = {"nonroot", "unprivileged", "capabilities", "no_new_privileges", "offline",
                "private_pid", "readonly", "environment", "tmp", "mounts", "resources"}
    f.need(required <= checks.keys(), "缺少隔离检查")
    if f.need(isolation.get("ok") is not None, "缺少隔离结论"):
        f.require(isolation["ok"] is True, "隔离未通过")
    f.require(all(v is True for v in checks.values()), "隔离检查异常")
    limits = dict(NanoCpus=2_000_000_000, Memory=2**30, MemorySwap=2**30, PidsLimit=128)
    if f.need(isolation.get("limits") is not None, "缺少实测资源限制"):
        f.require(isolation["limits"] == limits, "容器资源限额不符")
    f.require(op["started"] is True, "目标进程未确认启动")
    if measured(f, "缺少启动或截止时间", *(op.get(k) for k in (
            "at", "started_at", "startup_cutoff", "cutoff", "limit"))):
        # The observer enters before the sandbox sets its internal deadline.
        # Bound both actual start and the sandbox's own startup interval.
        f.require(op["at"] <= op["started_at"] <= op["at"] + 5
                  and op["started_at"] <= op["startup_cutoff"] <= min(
                      op["cutoff"], op["cutoff"] - op["limit"] + 5, op["at"] + 5.05),
                  "启动超时或时序错误")
        if op["status"] == "completed" and measured(
                f, "缺少结束回执时间", op.get("done_at"), op.get("exited_at")):
            f.require(op["started_at"] <= op["done_at"] <= op["exited_at"] <= op["cutoff"], "结束回执不及时")
    budget = op.get("cleanup_budget_ms")
    actual = (op.get("timings_ms") or {}).get("cleanup")
    if measured(f, "缺少回收预算", budget):
        f.require(0 <= budget <= 2000, "回收预算超限")
    if measured(f, "缺少回收实耗", actual):
        f.require(0 <= actual <= 2000 and (budget is None or actual <= budget), "回收实耗超限")


def closed(f, t):
    if not f.need(t.get("cleanup"), "缺少关闭记录"):
        return
    # The two-second cap belongs to operation(). A task has one close window,
    # including gaps between retries. Only use remaining time at its own sample.
    deadlines = []
    if "deadline" in t and measured(f, "缺少任务截止时刻", t["deadline"]):
        deadlines.append(t["deadline"])
    if t.get("requests"):
        last = t["requests"][-1]
        left = last.get("after", {}).get("remaining")
        if left is not None and measured(f, "缺少请求结束时刻或余量", last.get("end"), left):
            deadlines.append(last["end"] + left)
    for q in t.get("queries", ()):
        if q["stage"] == "cleanup" and q["name"] == "remaining_seconds":
            if measured(f, "缺少关闭时的余量查询读数", q.get("at"), q.get("seconds")):
                deadlines.append(q["at"] + q["seconds"])
    f.need(deadlines, "缺少任务收尾可用余量")
    first = t["cleanup"][0].get("at")
    if measured(f, "缺少首次关闭时刻", first):
        deadlines.append(first + 20)
    for c in t["cleanup"]:
        for field in ("ok", "archived", "revoked", "absent", "budget_bridge_removed"):
            if f.need(c.get(field) is not None, "缺少关闭或注销证据"):
                f.require(c[field] is True, "关闭、注销或回收异常")
        for field in ("pending", "remaining_executions"):
            if f.need(c.get(field) is not None, "缺少清理后登记数"):
                f.require(type(c[field]) is int and c[field] == 0, "仍有待清理或执行登记")
        if measured(f, "缺少关闭起止时间", c.get("at"), c.get("end")):
            f.require(0 <= c["end"] - c["at"] <= 20, "关闭实耗超过二十秒或时序错误")
            f.require(all(c["end"] <= limit for limit in deadlines), "关闭超过共用收尾窗口或真实余量")


def initialized(f, t):
    if not f.need("initial" in t, "初始化未完成"):
        return False
    q = t["initial"]
    f.require(q["state"] == "ready" and q["saved"] == q["consumed"] == q["reserved"] == 0
              and q["available"] == 2, "初始化状态或名额异常")
    f.need(all(t.get(k) for k in ("task_id", "workspace_id", "image_id", "commit_id")), "缺任务、副本、镜像或提交身份")
    f.require(t["issue_saved"] is True and t["catalog_saved"] is True
              and t["a_commit"] == t["actual_head"] == t["commit_id"], "Issue、提交或清单绑定错误")
    if f.need(t.get("heads"), "缺首次解析记录"):
        head = t["heads"][0]
        if f.need(head.get("source_match") is not None, "缺仓库来源核对"):
            f.require(head["source_match"] is True, "仓库来源不符")
        f.require(len(t["heads"]) == 1 and t["commit_id"] == (t["requested"] or head["sha"]),
                  "首次解析或指定提交不符")
    f.require(t["prepared"] - t["prepare_at"] <= 20.1 and t["discovery_ms"] <= 10000,
              "准备或正式发现超时")
    if f.need(t.get("prescan_ms") is not None, "缺预扫描计时"):
        f.require(t["prescan_ms"] <= 1000, "预扫描超时")
    for field in ("prescan_status", "discovery_status"):
        if f.need(t.get(field), "缺发现摘要"):
            f.require(t[field] == "completed", "预扫描或发现失败")
    if f.need(t.get("operations"), "缺少发现记录"):
        op = t["operations"][0]
        f.require(len(t["operations"]) == 1 and op["group_id"] is None, "重复发现或发现组错误")
        if f.need(op.get("status"), "缺发现操作状态"):
            f.require(op["status"] == "completed" and op["exit_code"] == 0 and not op.get("failure_code"),
                      "发现操作未成功或与摘要冲突")
        operation(f, op, t, "DISCOVER")
    closed(f, t)
    return True


def delivery(f, t, r, index, consumed, pending=False):
    b = r.get("b")
    if not f.need(b is not None, "缺少 B 返回"):
        return None
    f.require(type(r["calls"]) is int and r["calls"] == 1 and r["reserved"]["reserved"] == 1
              and r["reserved"]["state"] == "running_test", "派发或预留次数错误")
    f.require((b["task_id"], b["test_id"], b["commit_id"]) ==
              (t["task_id"], r["test_id"], t["commit_id"]), "三标识错误")
    f.require(b["execution_status"] is not None and b["test_outcome"] is not None, "状态枚举缺失")
    f.require(type(b["started"]) in (bool, type(None))
              and (b["tests_run"] is None or type(b["tests_run"]) is int and b["tests_run"] >= 0)
              and (b["exit_code"] is None or type(b["exit_code"]) is int), "启动、数量或退出码类型不符")
    f.require(sum(b["lengths"]) <= 4000, "三段合计超限")
    saved = (all(type(n) is int for n in (r["before"]["saved"], r["after"]["saved"], r["saved_index"]))
             and r["before"]["saved"] == index and r["after"]["saved"] == index + 1
             and r["saved_index"] == index and b == r["returned"])
    if pending and not saved:
        f.need(False, "A 未保存待确认的超时失败组合")
    else:
        f.require(saved, "A 校验未通过或未原样保存")
    f.require(r["before"]["consumed"] == consumed and not r["before"]["reserved"]
              and r["after"]["consumed"] == consumed + int(b["started"] is not False)
              and r["after"]["reserved"] == 0, "名额结算错误")
    f.require(r["test_id"] in t["plans"] and 0 < r["timeout"] <= 15
              and r["timeout"] <= r["before"]["remaining"] - 20 + 1e-6, "清单或派发时限错误")
    f.require(not b["marker_leak"], "虚构敏感标记未移除")
    if not f.need(r.get("operations"), "缺少沙箱调用"):
        return None
    f.require(len(r["operations"]) == 1, "重复沙箱调用")
    op = r["operations"][0]
    operation(f, op, t, "RUN_TESTS")
    if f.need(op.get("case_evidence") is True, "缺 PR4 逐例回执"):
        cases = op["cases"]
        plan = t["plans"][r["test_id"]]
        f.require(op["plan_digest"] == plan["plan_sha256"] and
                  [c["test"] for c in cases] == plan["cases"][:len(cases)], "逐例身份或计划摘要不符")
        f.require(op["confirmed_starts"] == len(op["ran_case_ids"]), "已确认启动下限不符")
        if op["status"] == "completed":
            f.require(op["final_received"] and op["exit_received"] and op["final_ran"] == b["tests_run"]
                      and len(cases) == len(plan["cases"]) and all(
                          c["blocked"] or c["terminal_at"] is not None for c in cases), "最终例数或终态缺失")
            if b["test_outcome"] == "passed":
                f.require(bool(cases) and all(c["category"] == "passed" for c in cases), "存在未通过的用例")
    if measured(f, "缺沙箱限额或派发截止", op.get("limit"), op.get("cutoff"), r.get("dispatch")):
        f.require(0 < op["limit"] <= r["timeout"] and op["cutoff"] <= r["dispatch"] + r["timeout"],
                  "沙箱重新领时")
    f.require(op["group_id"] == r["test_id"] and op["started"] is b["started"]
              and op["exit_code"] == b["exit_code"] and b["execution_status"] == op["status"],
              "B 返回与实际执行不符")
    if op["status"] == "completed":
        if not f.need({"counts_complete", "scope_verified", "ran", "ran_case_ids",
                       "passed", "skipped", "failures"} <= op.keys(), "缺少执行范围或计数"):
            return None
        f.require(op["counts_complete"] is True and op["scope_verified"] is True
                  and op["ran"] == b["tests_run"], "范围或最终计数不符")
        plan = t["plans"].get(r["test_id"])
        if plan and plan["execution_type"] == "repository_module" and not op.get("omissions"):
            f.require(plan["cases"] == op["ran_case_ids"], "运行方法与登记范围不符")
    return op


def rejected(f, r, reason, index, used):
    a = r["returned"]
    f.require(type(r["calls"]) is int and r["calls"] == 0 and r["operations"] == []
              and r["before"]["consumed"] == used and type(r["saved_index"]) is int
              and r["after"]["consumed"] == used and r["after"]["reserved"] == 0
              and r["saved_index"] == index and r["after"]["saved"] == index + 1,
              "A 拒绝时派发、扣次或未保存")
    f.require(a and a["execution_status"] == "rejected" and a["test_outcome"] == "inconclusive"
              and a["started"] is False and type(a["tests_run"]) is int and a["tests_run"] == 0
              and a["exit_code"] is None and a["reason"] == reason, "拒绝原因或字段不符")


def boundary(f, t, r, remaining, facts):
    # The injected clock is held until B entry (or A rejection). Only compare
    # real elapsed intervals after release with the budget at that point.
    before, after = r["before"], r["after"]
    f.require(abs(before["remaining"] - remaining) < 1e-5, "受控余量不符")
    f.require(r["test_id"] in t["plans"] and before["available"] == 2
              and before["saved"] == before["consumed"] == before["reserved"] == 0, "边界请求初值异常")
    facts["controlled_remaining_s"] = before["remaining"]
    if measured(f, "缺少请求结束余量或单调时刻", after.get("remaining"), r.get("end")):
        f.require(0 <= after["remaining"] <= before["remaining"], "结束余量异常")
        deadline = r["end"] + after["remaining"]
        if remaining == 21:
            deadline = min(deadline, r["dispatch"] + r["reserved"]["remaining"])
        for c in t["cleanup"]:
            if measured(f, "缺少关闭实耗", c.get("at"), c.get("end")):
                facts.setdefault("monotonic_close_s", []).append(c["end"] - c["at"])
                f.require(r["end"] <= c["at"] <= c["end"] <= deadline,
                          "关闭超过真实可用余量")
    if remaining < 21:
        rejected(f, r, "No usable test time", 0, 0)
        f.require(all(r.get(k) is None for k in ("dispatch", "reserved", "timeout", "b", "b_return"))
                  and not any(q["stage"] == "RUN_TESTS" for q in t.get("queries", ()))
                  and after["available"] == 2 and after["state"] == "ready", "短余量仍有派发或占用")
        a = r["returned"]
        f.require(a and (a["task_id"], a["test_id"], a["commit_id"]) ==
                  (t["task_id"], r["test_id"], t["commit_id"]), "拒绝记录身份错误")
        return
    f.require(type(r["timeout"]) is int and r["timeout"] == 1 and r["calls"] == 1
              and after["reserved"] == 0 and after["consumed"] == after["available"] == 1
              and after["state"] == "ready", "21 秒时应派发一秒并据实结算")


def dispatched_window(f, r, op, facts):
    reserved = r["reserved"]
    f.require(reserved["available"] == 1 and reserved["consumed"] == reserved["saved"] == 0,
              "派发预留状态异常")
    if not measured(f, "缺少派发、操作或收尾时刻", reserved.get("remaining"),
                    *(r.get(k) for k in ("start", "dispatch", "b_return", "end")),
                    *(op.get(k) for k in ("at", "limit", "cutoff", "start_return", "finished"))):
        return
    dispatch = r["dispatch"]
    deadline = dispatch + reserved["remaining"]
    facts["monotonic_dispatch_to_cutoff_s"] = op["cutoff"] - dispatch
    f.require(20 < reserved["remaining"] <= r["before"]["remaining"]
              and op["limit"] <= reserved["remaining"] - 20
              and r["start"] <= dispatch <= op["at"] < op["cutoff"]
              <= min(dispatch + r["timeout"], deadline - 20, op["at"] + op["limit"]),
              "实际截止超出派发或可用时间")
    f.require(op["started_at"] <= op["start_return"] <= op["finished"] <= r["b_return"]
              <= r["end"] <= deadline and op["finished"] - op["start_return"] <= 2,
              "执行返回或清理窗口异常")
    if op["status"] == "timed_out":
        f.require(op["cutoff"] <= op["start_return"] <= op["finished"] <= op["cutoff"] + 2
                  and r["b"]["exit_code"] is None
                  and r["b"]["test_outcome"] == "inconclusive", "超时回执与截止或结论不符")
    else:
        f.require(op["status"] == "completed" and r["b"]["test_outcome"] == "passed",
                  "边界组未正常完成或受控超时")


def page_plan(f, t, group=PAGE):
    p = t["plans"].get(group)
    f.require(p and p["source"] == "adapter" and p["path"] == FILES[0]
              and p["execution_type"] == "repository_module" and p["unbound"]
              and p["source_hash"] == t["hashes"].get(FILES[0]) and p["cases"] == METHODS,
              "分页映射、源码或两个方法不符")


def frozen_hashes(kind):
    # Offline replay must not open a checkout. Pins for the Phase 1 fixture
    # and its two controlled variants are independent of the report being read.
    return dict(zip(FILES, (
        "32a529234a6f0d1fd25d4f0b9c27269cfe03dc661d51d6d7ebc6549521202497",
        "76dd27452d834b97f812779368eb1b5f67a55ddba568c29ea6c860ebba234575" if kind == "broken" else
        "3e2cf065f19ffa8939570639605a159b2a2145030940b4788a6c2a77c832030e",
        "e0b76e8b1cb45fc0ed9703b2acf471913f8fa9043f303abc365ec39f197877e2" if kind == "wrong" else
        "cd2dc32d87c5cbd195c4c37c35c41590f9bf9e247002cbe8bd935b8667a06e74",
    )))


def pinned(kind, hashes):
    if kind not in ("broken","fixed","wrong"):
        return False
    lf=dict(zip(FILES,(
        "728c037cb7c8624926d8e87c37943a3bacedf2a40a9dd8970ea7d5138c8bc74c",
        "42267514e228c1db0ee8ab1bba969aa1cc4c16f54b45f1a277ef35e9b5d4646a" if kind=="broken" else
        "7d7e3d985612a2bd70139f060dd7ece3c6d9a3b58fe50b510dc11c7ec2400806",
        "bc4de9bed5cd431ebc080dd3f6321df7e886d911d422e3c18223b312491060c2" if kind=="wrong" else
        "63e941fc06c77b5078b998cae7d26e9407b72add9defe6f2ce6d08d8ef127517")))
    return hashes in (lf,frozen_hashes(kind))


def page(f, t, r, op, kind, facts):
    page_plan(f, t, r["test_id"])
    f.need(pinned(kind,t["hashes"]),
           "分页源码与独立对照不一致，须复核业务行为")
    b = r["b"]
    passed = {"broken": 0, "fixed": 2, "wrong": 1}[kind]
    f.require(op["ran_case_ids"] == METHODS and op["passed"] == passed and op["failures"] == 2-passed
              and not op["skipped"] and b["tests_run"] == 2 and b["started"] is True
              and b["exit_code"] == int(passed < 2) and b["execution_status"] == "completed"
              and b["test_outcome"] == ("passed" if passed == 2 else "failed"), "分页逐例或交付状态不符")
    rows = op.get("failures_detail", [])
    if op.get("case_evidence"):
        f.require([c["category"] for c in op["cases"]] == ["passed"]*passed + ["failures"]*(2-passed),
                  "两页实际终态不符")
    if kind == "broken":
        proof = [d["test"] for d in rows if d["http_422"]]
        f.need(proof == METHODS and rows[-1]["page_two"], "未取得两条 422、limit 和第二页参数的断言证据")
        f.require(b["mentions_422"], "交付摘要缺少 422 或 limit")
        facts["http_422"] = proof
    elif kind == "wrong":
        f.need(len(rows) == 1 and rows[0]["test"] == METHODS[1] and rows[0]["wrong"], "缺第二页数据断言差异")
    if kind != "broken" and not f.defects and not f.missing:
        # Derived only for byte-verified in-process handlers + verified assertion receipts.
        facts["assertion_inference"] = dict(status=[200, 200], first=[1, 2], expected_second=[4, 5, 6],
                                            second=[4, 5, 6] if kind == "fixed" else [1, 2, 3])


def judge(key, name, tasks, extra, *, replay=False):
    f = Findings(replay)
    facts = {}
    try:
        facts["tasks"] = [t["task_id"] for t in tasks]
        return evaluate(f, facts, key, name, tasks, extra)
    except (KeyError, IndexError, TypeError, AttributeError, OverflowError):
        f.need(False, "必要字段缺失或类型不符，请核对该场景的回执格式")
        return f.result(facts)


def evaluate(f, facts, key, name, tasks, extra):
    if extra.get("halt"):
        f.require(False, extra["halt"])
    if key in JOINT:
        facts["suite"] = extra.get("suite", "未运行")
        if extra.get("external") or extra.get("gap"):
            f.need(False, "原套件输入或外部依赖不足")
        else:
            f.require(extra.get("suite") == "passed", "A 原方法断言或清理未通过")
    for why in ("gap", "external", "error"):
        if extra.get(why):
            f.need(False, extra[why])
    if extra.get("fault") and key != "F06" and not (key == "E26" and extra.get("validation_rejected")):
        f.require(False, extra["fault"])
    if not tasks or not all([initialized(f, t) for t in tasks]):
        f.need(False, "缺少完整任务")
        return f.result(facts)
    t = tasks[0]
    facts.update(commit=t["commit_id"], results=[])
    if key in ("F01", "F02", "F03"):
        f.need(t.get("api_verified"), "缺原始 API 响应核对")
        f.require((t["requested"] is None) == (key != "F02"), "版本请求方式不符")
        if key == "F02":
            f.need(set(FILES) <= t["hashes"].keys() and t.get("source_checked"), "缺固定提交的关键文件证据")
        return f.result(facts)
    if key == "F05":
        f.require(any(p["path"] == "test_stable.py" and p["source"] == "repository"
                      and p["execution_type"] == "repository_module" and p["unbound"]
                      and p["source_hash"] == t["hashes"].get(p["path"])
                      and p["cases"] == ["test_stable.Probe.test_ok"] for p in t["plans"].values()),
                  "常规模块方法或登记范围不符")
        return f.result(facts)
    if key == "F06":
        page_plan(f, t)
        return f.result(facts)
    if key == "F07":
        f.require(not t["plans"] and not t["requests"] and bool(t["hashes"]), "空清单、工作区或结果异常")
        return f.result(facts)

    pair = key in ("F04", "F18", "A05") or name == "public_stable"
    if not pair:
        f.require(len(tasks) == 1, "同一场景意外拆分任务")
    if pair:
        if not f.need(len(tasks) == 2, "缺双任务证据"):
            return f.result(facts)
        u = tasks[1]
        f.require(all(t[k] != u[k] for k in ("task_id", "commit_id", "workspace_id"))
                  and t["issue"] == u["issue"], "双任务归属、Issue 或副本错误")
        if key == "F04":
            f.require(t["requested"] is None and u["requested"] is None
                      and extra.get("moved") == u["actual_head"] and t["hashes"] != u["hashes"],
                      "远端移动或首次解析不符")
        if key in ("F18", "A05"):
            f.require(t["requests"][0]["test_id"] == u["requests"][0]["test_id"], "双任务选择的组不一致")
            # F18 closes twice before dispatch. A05 retries through addCleanup afterwards.
            request = u["requests"][0]
            closes = t["cleanup"]
            if f.need(len(closes) >= 2 and len(u["requests"]) == 1, "缺重复关闭或存活任务请求"):
                first, retry = closes[0], closes[1]
                order = [first.get("end_event"), retry.get("end_event"), request.get("start_event")]
                if key == "A05":
                    order[1], order[2] = order[2], order[1]
                facts["close_before_request"] = dict(first=first.get("end_event"), retry=retry.get("end_event"),
                                                     request=request.get("start_event"))
                if f.need(all(type(n) is int and n > 0 for n in order), "缺串行事件顺序证据"):
                    f.require(order[0] < order[1] < order[2], "重复关闭与存活任务请求顺序错误")
                f.require(first["end"] <= request["start"] and first["end"] <= retry["end"]
                          and (retry["end"] <= request["start"] if key == "F18" else
                               request["start"] <= retry["end"]), "关闭与后续请求时刻冲突")
        if key == "F18":
            f.require(extra.get("revoked") is True, "旧任务仍能查表")
        if key == "A05" or name == "public_stable":
            f.need(extra.get("comparable") is True, "同 ID 测试来源、方法或内容不可比")
    for pos, task in enumerate(tasks):
        requests = task["requests"]
        count = 3 if key in ("F13", "A01") else 1
        if not f.need(len(requests) == count, "请求链不完整"):
            continue
        used = 0
        for i, r in enumerate(requests):
            b = r.get("b")
            facts["results"].append(dict(group=r["test_id"], saved=r.get("saved_index"),
                                         states=[b["execution_status"], b["test_outcome"]] if b else None,
                                         used=r.get("after", {}).get("consumed")))
            if key == "F12" or (key == "A01" and i == 0):
                rejected(f, r, "Unknown test ID", i, 0)
                continue
            if key == "F13" and i == 2:
                f.require(r["before"]["remaining"] >= 21 and r["test_id"] in task["plans"], "第三次时间或登记不足")
                rejected(f, r, "No test slot available", i, 2)
                continue
            if key == "F15":
                remaining = float(name.split("_")[1])
                boundary(f, task, r, remaining, facts)
                if remaining < 21:
                    continue
            op = delivery(f, task, r, i, used, pending=key == "E26")
            used += 1
            if not op:
                continue
            if key == "F15":
                dispatched_window(f, r, op, facts)
            elif key == "F17":
                f.require(b["started"] is True and bool(op["ran_case_ids"]), "缺少真实运行方法")
            elif key == "F13":
                f.require(b["started"] is True and b["execution_status"] == "completed"
                          and r["after"]["consumed"] == i+1, "前两次未实际完成并各扣一次")
            elif key in ("F08", "F09", "F10", "F04", "F18") or (key == "P01" and name != "public_stable"):
                kind = ("wrong" if key == "F10" else "fixed" if pos or name.endswith("fixed") else "broken")
                page(f, task, r, op, kind, facts)
            elif key == "F11":
                f.require(op["omissions"] and op["fixtures_skipped"] and not op["ran_case_ids"]
                          and b["tests_run"] == 0 and b["execution_status"] == "completed"
                          and b["test_outcome"] == "inconclusive" and b["lengths"][0], "合法零例未确认")
            elif key in ("F14", "A02", "A03", "E25", "E26"):
                timeout = key in ("F14", "A02", "E26")
                prior = key in ("E25", "E26")
                f.require(op["status"] == ("timed_out" if timeout else "error")
                          and op["ran_case_ids"] and (not timeout or (
                              r["timeout"] == 15 and 14.5 <= op["limit"] <= 15 and
                              op["start_return"] >= op["cutoff"] - .5 and b["exit_code"] is None)),
                          "中断阶段、有效时限或自然退出码不符")
                if prior:
                    f.need(any(d["difference"] and d["test"] == op["ran_case_ids"][0]
                               for d in op["failures_detail"]), "缺中断前第一例可信断言")
                else:
                    f.require(not op["failures_detail"] and not op.get("failures"), "存在先行失败")
                if not timeout:
                    f.need(op.get("failure_code") in ("RESULT_INCOMPLETE", "WORKER_KILLED", "RUNNER_ERROR")
                           and op.get("failure_stage") in ("verify", "run", "start"),
                           "缺运行器异常阶段或原因")
                f.require(b["test_outcome"] == ("failed" if prior else "inconclusive")
                          and (op.get("counts_complete") or b["tests_run"] is None), "中断后结论或未知计数不符")
                if key == "E26":
                    f.need(False, "B 目标单列，待 A 确认")
            elif key in ("F16", "A04"):
                length = sum(b["lengths"])
                facts["lengths"] = b["lengths"]
                f.require(length <= 4000, "三段合计超限")
                if key == "A04" or name.endswith("upstream"):
                    if not f.need("output_chars" in op, "缺少原始输出长度"):
                        continue
                    f.require(op["output_chars"] > 4000 and b["truncated"], "未观察到实际超长与截断传递")
                    if key == "F16":
                        f.require(op["upstream"] and b["important"] and b["test_outcome"] == "failed",
                                  "上游截断或关键失败丢失")
                    else:
                        f.require(b["test_outcome"] == "passed" and op["passed"] == op["ran"], "超长组并非全通过")
                else:
                    f.require(not op["upstream"] and b["test_outcome"] == "passed", "边界组未正常完成")
                    target = extra.get("target")
                    if target:
                        f.need(extra["uncut"] == target, "校准后输入长度不稳定")
                        f.require(b["truncated"] is (target > 4000) and (target > 4000 or length == target),
                                  "边界误截或漏截")
            else:
                failure = key == "A01" and i == 2
                f.require(op["status"] == "completed" and b["tests_run"] > 0
                          and b["test_outcome"] == ("failed" if failure else "passed")
                          and (bool(op["failures_detail"]) if failure else op["passed"] == op["ran"]),
                          "组实际结论、通过数或断言证据错误")
    return f.result(facts)
