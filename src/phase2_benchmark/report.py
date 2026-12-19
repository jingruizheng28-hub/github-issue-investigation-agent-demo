"""Rebuild independent, non-overwriting developer reports from verified records."""
from pathlib import Path

from .engine import evaluate
from .metrics import measure
from .plan import preflight
from .samples import ORDER, check_destination
from .storage import (fingerprint, local, new_directory, separate, write)


STATE = {"correct": "正确", "incorrect": "错误", "unverified": "未验证",
         "pending_review": "待复核", "not_run": "未执行"}
TARGET = {"met": "达标", "missed": "未达标", "pending": "待定，暂不达标"}
NAMES = {"location": "位置", "cause": "原因", "evidence": "证据", "judgment": "判断"}
LABELS = {"api": "API", "csv": "CSV", "uncertain": "证据不足", "environment": "环境异常"}


def _q(value):
    if value is None:
        return "未知"
    tick = chr(96)
    value = " ".join(str(value).split()).replace(tick, "ˋ").replace("|", "｜")
    return tick + value.replace("<", "‹").replace(">", "›") + tick


def _fraction(item):
    shown = {"unknown": "未知", "not_applicable": "不适用"}.get(
        item["status"], f"{item['numerator']}/{item['denominator']}")
    return f"{shown}（缺 {item['missing']}）"


def _counts(title, row):
    labels = ("planned", "actual", "decidable", "correct", "incorrect", "not_run",
              "unverified", "pending_review", "start_unknown")
    return "| " + " | ".join([title, *(str(row[k]) for k in labels)]) + " |"


def _task(row):
    ticket, case = row["ticket"], row["case"]
    phase = "首跑" if row["occurrence"] == 1 else "独立复跑"
    lines = [f"### {LABELS[case]} 第 {row['occurrence']} 次 · {phase} · {STATE[row['state']]}", "",
             f"计划位置 {row['position']} · [逐次依据](evidence/{ticket}.json) · "
             f"任务 {_q(row['task_id'])} · 运行 {_q(row['run_id'])}", "",
             f"- 计划提交 {_q(row['expected_commit'])}，实际提交 {_q(row['commit_id'])}",
             f"- 原件相对目录 {_q(row['record_ref'])}，来源核对 {_q(row['source_verified'])}，"
             f"计划允许测试 {_q(row['planned_permission'])}，实际权限 {_q(row.get('allow_tests'))}",
             f"- 真实模型 {_q(row.get('model_real'))}，真实环境 {_q(row.get('environment_real'))}，"
             f"核对后的镜像 {_q(row.get('versions', {}).get('image_id'))}",
             f"- 阶段 {_q(row['stage'])}，停止原因 {_q(row.get('stop_reason'))}，"
             f"判类 {_q(row['predicted'])}，独立标注 {_q(row['expected'])}"]
    if row["reasons"]:
        lines.append("- " + "、".join(map(_q, row["reasons"])))
    for h in row.get("retained", []):
        lines.append(f"- {_q(h['id'])} · {_q(h['status'])} · {_q(h['text'])} · {_q(h['reason'])}")
        if h["questions"]:
            lines.append("  - 尚需核实 " + "、".join(map(_q, h["questions"])))
        lines.append("  - 支持 " + ("、".join(map(_q, h["supporting"])) or "无")
                     + "，反证 " + ("、".join(map(_q, h["contradicting"])) or "无"))
    for key in NAMES:
        if key not in row["criteria"]:
            continue
        c = row["criteria"][key]
        lines.append(f"- {NAMES[key]} " + {True: "符合", False: "不符合", None: "待复核"}[c["met"]]
                     + " · " + _q(c["reason"]))
    for key, piece in sorted(row["pieces"].items(), key=lambda x: x[1]["line"]):
        if "path" in piece:
            lines.append(f"- {_q(key)} · {_q(piece['path'])} L{piece['start_line']}–L{piece['end_line']}"
                         + (" · 有裁剪" if piece["truncated"] else ""))
        elif "test" in piece:
            t = piece["test"]
            lines.append(f"- {_q(key)} · {_q(t['test_id'])} 索引 {t['result_index']} · "
                         f"{t['execution_status']} / {t['test_outcome']} · {t['tests_run']} 例")
    if row["reviewed"]:
        lines.append("- 已按独立复核记录重算，原判和决定见私有 review 目录")
    if row["usage"]:
        lines.append("- " + "，".join(f"{k} {_q(v)}" for k, v in sorted(row["usage"].items())))
    if row["resources"]:
        r = row["resources"]
        lines.append(f"- 预算与清理 {_q(r['compliant'])}，清理 {_q(r['cleanup_ok'])}，"
                     f"违规 {_q(r['violations'])}，缺口 {_q(r['unknown'])}")
    return lines + [""]


def markdown(data):
    summary, metrics = data["summary"], data["metrics"]
    root, guard = summary["groups"]["root"], summary["groups"]["guard"]
    simulated = data["lane"] == "calibration"
    title = ("计分输入校验，不代表 Agent 表现" if simulated else
             f"受控真实调查 · 已核对来源 {data['real_sources']}/10")
    if data["real_performance"] == "not_measured":
        title += " · 真实表现未测"
    total = summary["overall"]
    lines = ["# B-PR8 独立评测报告", "", f"**{title}**", "",
             f"根因定位 **{root['correct']}/6**（至少 4 次） · "
             f"误判检查 **{guard['correct']}/4**（必须 4 次） · "
             f"{'计算示例' if simulated else 'B 侧首轮目标'} **{TARGET[summary['b_target']]}**", "",
             f"可判定 {total['decidable']}/10，未执行 {total['not_run']}，未验证 {total['unverified']}，"
             f"待复核 {total['pending_review']}。保留固定分母，两组须同时达标。双方发布阈值未启用。", "",
             f"批次 {_q(data['batch_id'])} · 判据 {_q(data['rubric_version'])} · "
             f"计划摘要 {_q(data['plan_sha256'])}", "",
             "计划版本 " + "，".join(f"{k} {_q(v)}" for k, v in
                                  sorted(data["product_versions"].items())), "",
             "本报告只覆盖本批固定样例。SDK 输入可见不代表服务端已接收。"
             "报告自动填入的观察与模型引用分开计。安全缺口单列。", "",
             "| 样例 | 计划 | 实际 | 可判定 | 正确 | 错误 | 未执行 | 未验证 | 待复核 | 启动未知 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    lines.extend(_counts(LABELS[k], summary["cases"][k]) for k in ORDER)
    lines.extend([_counts("合计", total), "", "## 证据、选择与重复性", ""])
    for scope, label in (("all", "全部实质主张"), ("model", "模型主张")):
        c = metrics["evidence_coverage"][scope]
        u = metrics["unsupported_claims"][scope]
        lines.extend([f"- {label} {c['claims']} 条，缺 {c['missing_tasks']} 个任务。"
                      f"有引用 {_fraction(c['referenced'])}，可解析 {_fraction(c['resolvable'])}，"
                      f"可支持 {_fraction(c['supported'])}，无支撑 {_fraction(u['rate'])}。"])
    s = metrics["test_selection"]
    lines.append(f"- 测试命中 {_fraction(s['hit'])}，漏选 {s['missed']}，误选 {s['wrong_selections']}，"
                 f"选择质量 {_fraction(s['quality'])}，未授权 {s['unauthorized']}，"
                 f"无适用组 {s['no_applicable_group']}。")
    for key in ORDER:
        parts = metrics["accuracy"]["criteria"][key]
        lines.append(f"- {LABELS[key]} " + "，".join(
            NAMES[k] + " " + _fraction(parts[k]) for k in NAMES if k in parts)
            + "，一致对 " + _fraction(metrics["repeatability"]["cases"][key]))
    res = metrics["budget_cleanup"]
    lines.extend(["", "## 用量、预算与失败", "",
                  "| 项目 | 已知合计 | 覆盖 | 缺失 |", "|---|---:|---:|---:|"])
    for key, v in sorted(metrics["efficiency"]["totals"].items()):
        lines.append(f"| {key} | {_q(v['known_total'])} | {v['covered']}/10 | {v['missing']} |")
    lines.extend(["", "计价依据未知，未估算金额。实际启动和名额结算分列。", "",
                  f"- 预算与资源合规 {_fraction(res['compliant'])}，清理 {_fraction(res['cleanup'])}",
                  f"- 安全待查 {len(res['safety'])} 项，资源未核查 {res['not_checked']} 项",
                  f"- 分类相符 {_fraction(metrics['failure_classification']['quality'])}",
                  "- 分项相符 " + "，".join(f"{k} {_fraction(v)}" for k, v in
                    sorted(metrics["failure_classification"]["by_label"].items())), "",
                  "## 失分与未验清单", ""])
    for r in data["tasks"]:
        if r["state"] != "correct":
            lines.append(f"- {LABELS[r['case']]} 第 {r['occurrence']} 次 · {STATE[r['state']]} · "
                         + "、".join(map(_q, r["reasons"])))
    if not data["failures"]:
        lines.append("本批没有失分或未判位置。")
    lines.extend(["", "## 逐次结论", ""])
    for case in ORDER:
        for row in data["tasks"]:
            if row["case"] == case:
                lines.extend(_task(row))
    lines.extend(["## 离线复算", "",
                  "使用同版程序、原批次和独立复核历史，向空的新位置输出。"
                  "记录引用相对本批原始记录根目录，按 ticket 和 SHA-256 校对。", "",
                  "    python -B -X utf8 -m phase2_benchmark score --batch BATCH --reviews REPORT/review/history.json --out NEW",
                  "", "若从另存的只读记录复算，另传 --source SOURCE。不会启动调查或执行目标代码。", ""])
    return "\n".join(lines)


def build(batch, *, source=None, reviews=None):
    plan, rows = evaluate(batch, source=source, reviews=reviews)
    summary, metrics = measure(rows)
    real = sum(r["source_verified"] and r.get("model_real") is True
               and r.get("environment_real") is True for r in rows)
    return {"schema_version": 1, "batch_id": plan["batch_id"], "lane": plan["lane"],
            "plan_sha256": fingerprint(plan), "rubric_version": plan["rubric_version"],
            "rubric_sha256": plan["rubric_sha256"], "parent": plan["parent"],
            "product_versions": plan["config"]["versions"], "budget": plan["budget"],
            "model_settings_sha256": plan["config"]["model_settings_sha256"],
            "preflight": preflight(plan), "summary": summary, "metrics": metrics,
            "real_sources": real,
            "real_performance": summary["b_target"] if real else "not_measured",
            "tasks": rows, "failures": [r["ticket"] for r in rows if r["state"] != "correct"]}


def publish_local(batch, out, *, source=None, reviews=None):
    """Create a new, private assessment directory. Never update the evidence."""
    out = local(Path(out))
    separate(out, batch)
    if source is not None:
        separate(out, source)
    check_destination(out)
    data = build(batch, source=source, reviews=reviews)
    pending, history, automatic = {}, {}, {}
    evidence_files = {}
    for r in data["tasks"]:
        ticket = r["ticket"]
        if "automatic" in r:
            automatic[ticket] = r.pop("automatic")
        if "review_history" in r:
            history[ticket] = r.pop("review_history")
        if r["state"] == "pending_review":
            pending[ticket] = {"basis": r["review_basis"], "clauses": r["pending"],
                               "conflicts": r["conflicts"], "retained": r["retained"]}
        r["evidence_file"] = f"evidence/{ticket}.json"
        evidence_files[ticket] = {"schema_version": 1, "plan_sha256": data["plan_sha256"],
                                  "rubric_sha256": data["rubric_sha256"], **r}
    text = markdown(data)
    new_directory(out)
    (out / "evidence").mkdir()
    (out / "review").mkdir()
    for ticket, record in evidence_files.items():
        write(out / "evidence" / (ticket + ".json"), record)
    for name, obj in (("pending", pending), ("history", history), ("automatic", automatic)):
        write(out / "review" / (name + ".json"), obj)
    write(out / "results.json", data)
    write(out / "REPORT.md", text)
    return data
