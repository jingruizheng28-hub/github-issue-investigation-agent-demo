"""Append-only observations and two reproducible views."""
from datetime import UTC, datetime
import html
import json
from pathlib import Path
import re
import uuid

from .plan import DUAL, EXPECTED, Invalid, PUBLIC, SETS, read_json, schedule, select
from .samples import digest

WORDS = dict(failed="失败", unverified="未验证", skipped="跳过", passed="通过")


def now():
    return datetime.now(UTC).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def write(path, text):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        f.write(text)


def md(value):
    text = html.escape(" ".join(str(value).split()))
    return re.sub(r"([\\|\[\]()\x60*_#!~])", r"\\\1", text)


def stats(rows):
    groups = {v: [r["id"] for r in rows if r["verdict"] == v] for v in WORDS}
    return {v: dict(count=len(keys), ids=keys) for v, keys in groups.items()}


def verdict(rows):
    groups = stats(rows)
    if groups["passed"]["count"] == 18:
        return "协议 18 项全部通过"
    if groups["passed"]["count"]:
        return "部分通过"
    return "未通过" if groups["failed"]["count"] else "尚无法判断"


def combine(key, selected, parts):
    if key not in selected:
        return "skipped", "不在本轮范围内"
    bad = [p for p in parts if p["verdict"] == "failed"]
    if bad:
        return "failed", "、".join(dict.fromkeys(p["reason"] for p in bad))
    good = [p for p in parts if p["verdict"] == "passed"]
    if good and (key in DUAL or len(good) == len(parts)):
        return "passed", "、".join(p["scenario"] for p in good) + " 的必要观察符合预期"
    return "unverified", "、".join(dict.fromkeys(
        p["reason"] for p in parts if p["verdict"] != "passed")) or "缺少必要观察"


def project(d):
    rows = {}
    for key, expected in EXPECTED.items():
        parts = [dict(scenario=name, environment=job["environment"], **job["checks"][key])
                 for name, job in d["journal"].items() if key in job["checks"]]
        status, reason = combine(key, d["selected"], parts)
        env = list(dict.fromkeys(p["environment"] for p in parts))
        prev = (d.get("previous") or {}).get("verdicts", {}).get(key)
        action = {"failed": f"复核 {key} 差异，整改后连同建表、记账和清理复验",
                  "unverified": f"补齐 {key} 所列条件后单独复验",
                  "skipped": "需要时纳入后续范围", "passed": None}[status]
        rows[key] = dict(id=key, environment=env or ["github_team_fixture" if key in PUBLIC else "local"],
                         expected=expected, observed=parts, verdict=status, reason=reason, impact=expected,
                         next_action=action, previous_verdict=prev,
                         evidence=[p["link"] for p in parts if "link" in p])
    for name, ids in SETS.items():
        d[name] = [rows[key] for key in ids]
    d["summary"] = {k: stats(d[k]) for k in SETS}
    d["overall"] = verdict(d["phase1"])
    d["selected_passed"] = [k for k in d["selected"] if rows[k]["verdict"] == "passed"]
    d["not_rerun"] = [k for k in EXPECTED if k not in d["selected"]]
    if d["previous"]:
        d["changed"] = [k for k in ("versions", "fixture", "images")
                        if d["previous"]["digests"].get(k) != digest(encode(d[k]))]


def markdown(d):
    v = d["versions"]
    lines = ["# Phase 1 开发验收", "",
             f"**{d['overall']}** · {'完整结束' if d['complete'] else '未完成'} · {d['scope']}",
             "", f"运行 {d['run_id']}　{d['started_at']} 至 {d['ended_at'] or '中断点'}",
             "", f"本轮选中 {len(d['selected'])} 项，其中通过 {len(d['selected_passed'])} 项。",
             "", "选中 " + md("、".join(d["selected"])), "",
             "版本与导入见 [结构化记录](results.json)。", "",
             "|输入|本轮记录|", "|---|---|",
             *[f"|{md(label)}|{md(v.get(k) if v.get(k) is not None else '未核实')}|"
               for label, k in (("A #11", "A_SHA"), ("B-PR2", "B2"), ("B-PR3", "B3patch"),
                                ("B-PR4", "pr4_patch"), ("真实入口", "pr4_entry"), ("配置", "config_sha256"),
                                ("Python", "python"), ("Docker", "docker"))],
             "", "自建样例 " + md(d["fixture"]), "", "镜像 " + md(d["images"]),
             "", "实际启动环境 " + md("、".join(d["environments"]) or "无"),
             "", "安全限制与待确认事项", ""]
    if d["schema_version"] == 2 and v.get("offline_only"):
        lines[0] = "# Phase 1 离线开发自测（未进行真实联验）"
    lines.extend("- " + md(s) for s in d["limitations"])
    if d["previous_run_id"]:
        lines += ["", "## 分项复验", "",
                  f"关联 {d['previous_run_id']}，依据 {md(d['after'])}。仅比较本次选中项。",
                  "", "有差异的输入 " + md("、".join(d["changed"]) or "无"),
                  "", "未重跑 " + md("、".join(d["not_rerun"]) or "无")]
    for section, title in zip(SETS, ("协议 18 项", "A 原套件与独立观察", "自建对照与接口补充")):
        lines += ["", "## " + title, ""]
        for v, group in d["summary"][section].items():
            lines.append(f"- {WORDS[v]} {group['count']}　" + "、".join(group["ids"]))
        for row in d[section]:
            if row["verdict"] in ("unverified", "failed"):
                lines.append(f"- {row['id']}　{md(row['reason'])}。{md(row['next_action'])}")
        lines += ["", "|编号|预期与影响范围|结论|原因|前次|", "|---|---|---|---|---|"]
        for row in d[section]:
            lines.append("|" + "|".join(map(md, (row["id"], row["expected"], WORDS[row["verdict"]],
                                                 row["reason"], row["previous_verdict"] or "—"))) + "|")
        for row in d[section]:
            for p in row["observed"]:
                link = f"[证据]({p['link']})" if "link" in p else "无执行证据"
                lines += ["", f"- {row['id']} · {md(p['scenario'])} · {md(p['environment'])} · "
                          f"{WORDS[p['verdict']]}　{md(p['reason'])}　{md(p.get('facts', ''))}　{link}"]
    lines += ["", "## 任务与清理", ""]
    for t in d["tasks"]:
        lines.append(f"- {md(t['task_id'])}　{md(t.get('commit_id'))}　{md(t.get('cleanup', '未确认'))}")
    return "\n".join(lines) + "\n"


def check(verdict, reason, facts=""):
    return dict(verdict=verdict, reason=reason, facts=facts)


def piece(folder, name, part):
    link = f"evidence/{name}.json"
    path = folder / link
    if path.resolve() != folder.resolve() / link or not path.is_file():
        raise Invalid("证据缺失或越界")
    payload = read_json(path)
    if (digest(path.read_bytes()) != part["sha256"] or payload["scenario"] != name
            or any(p.get("link") != link for p in part["checks"].values())
            or encode(payload["checks"]) != encode(part["checks"])):
        raise Invalid("证据冲突")
    # A matching digest only identifies the submitted bytes. Replay claims
    # of success, retaining historical failures and unavailable observations.
    from .judge import judge
    tasks = payload["tasks"]
    if type(tasks) is not list:
        raise Invalid("场景任务格式错误")
    extra = {k: v for k, v in payload.items() if k not in ("scenario", "checks", "tasks")}
    for key, item in part["checks"].items():
        if item["verdict"] != "passed" or name == "cross_repo" or name.startswith("contract_"):
            continue
        facts = item["facts"]
        if not tasks or type(facts) is not dict:
            raise Invalid("通过项缺少任务或摘要")
        actual = judge(key, name, tasks, extra, replay=True)
        if actual["verdict"] != "passed":
            raise Invalid("通过结论缺少对应的原始证据或与证据矛盾")
        # Early F15 records predate the separate clock measurements.
        expected = actual["facts"]
        if key == "F15" and "controlled_remaining_s" not in facts:
            expected = {k: v for k, v in expected.items() if k in ("tasks", "commit", "results")}
        if encode(facts) != encode(expected):
            raise Invalid("通过项的观察摘要与证据矛盾")
    return payload


class Journal:
    def __init__(self, out, scope, selected, versions, fixture, previous=None, after=None):
        run = uuid.uuid4().hex
        self.folder = Path(out).resolve() / run
        self.folder.mkdir(parents=True, exist_ok=False)
        (self.folder / "evidence").mkdir()
        (self.folder / "checkpoints").mkdir()
        self.seq = 0
        self.task_ranges = {}
        self.jobs = schedule(selected, scope)
        self.data = dict(
            schema_version=2, run_id=run, previous_run_id=previous and previous["run_id"],
            previous=previous, after=after, started_at=now(), ended_at=None, scope=scope,
            selected=selected, complete=False, versions=versions, fixture=fixture, images={},
            limitations=["未运行模型或第三方仓库。受控契约反例只作开发自测。",
                         "本地替换 Git 远端、Issue 传输及指定时钟。A #11 暂无按任务查询提供方。",
                         "E26 组合和 E27 查询生命周期待双方确认。"],
            environments=[], tasks=[], journal={},
        )
        for j in self.jobs:
            env = ("github_team_fixture" if j.public else
                   "controlled_A" if j.name.startswith("contract_") else "local")
            self.data["journal"][j.name] = dict(
                environment=env, checks={k: check("unverified", "尚未执行或已中断") for k in j.ids})
        self.snapshot()

    def snapshot(self):
        self.seq += 1
        project(self.data)
        write(self.folder / "checkpoints" / f"{self.seq:04}.json", encode(self.data))

    def save(self, job, checks, tasks=(), **details):
        part = self.data["journal"][job.name]
        if set(checks) != set(job.ids) or "sha256" in part:
            raise Invalid("场景与选择不符或重复")
        link = "evidence/" + job.name + ".json"
        checks = {k: dict(checks[k], link=link) for k in job.ids}
        payload = encode(dict(scenario=job.name, checks=checks, tasks=tasks, **details))
        write(self.folder / link, payload)
        part.update(checks=checks, sha256=digest(payload))
        table = self.data["tasks"]
        start = len(table)
        table.extend(json.loads(payload)["tasks"])
        self.task_ranges[job.name] = slice(start, len(table))
        self.snapshot()

    def finish(self, complete):
        if sum(s.stop - s.start for s in self.task_ranges.values()) != len(self.data["tasks"]):
            raise Invalid("任务主表有遗漏或多余记录")
        if any("sha256" not in p for p in self.data["journal"].values()):
            complete = False
        retained = []
        for name, part in self.data["journal"].items():
            if "sha256" not in part:
                continue
            try:
                evidence = piece(self.folder, name, part)
            except (Invalid, KeyError, OSError, TypeError, IndexError):
                complete = False
                self.data["limitations"].append(name + " 证据缺失或冲突，请查断点")
                part.pop("sha256")
                for key in part["checks"]:
                    part["checks"][key] = check("unverified", "证据缺失或冲突")
                continue
            rows = self.data["tasks"][self.task_ranges[name]]
            if encode(rows) != encode(evidence["tasks"]):
                raise Invalid("任务主表与场景证据冲突")
            retained.extend(rows)
        # Rows from lost pieces remain in the original checkpoints only.
        self.data["tasks"] = retained
        self.data.update(ended_at=now(), complete=complete)
        self.snapshot()
        write(self.folder / "results.json", encode(self.data))
        write(self.folder / "REPORT.md", markdown(self.data))
        verify(self.folder / "results.json")


def verify(path):
    folder = path.parent
    d = read_json(path, 32_000_000)
    if (path.name != "results.json" or type(d["schema_version"]) is not int or d["schema_version"] not in (1, 2)
            or not re.fullmatch("[0-9a-f]{32}", d["run_id"]) or folder.name != d["run_id"]
            or d["scope"] not in ("local", "all")
            or select(d["scope"], ",".join(d["selected"])) != d["selected"]):
        raise Invalid("原记录身份或范围不符")
    before = encode(d)
    jobs = schedule(d["selected"], d["scope"])
    if d["schema_version"] == 1:
        jobs = [j for j in jobs if j.name not in ("contract_E25", "contract_E26")]
    if [j.name for j in jobs] != list(d["journal"]):
        raise Invalid("场景遗漏或重复")
    all_tasks = []
    seen = set()
    for j in jobs:
        part = d["journal"][j.name]
        expected_env = "github_team_fixture" if j.public else "controlled_A" if j.name.startswith("contract_") else "local"
        if part["environment"] != expected_env or ("sha256" not in part and d["complete"]):
            raise Invalid("场景环境或完整性不符")
        if list(part["checks"]) != list(j.ids) or any(
                p["verdict"] not in ("passed", "unverified", "failed") for p in part["checks"].values()):
            raise Invalid("场景判断无效")
        if "sha256" in part:
            tasks = piece(folder, j.name, part)["tasks"]
            if any(p["verdict"] == "passed" for p in part["checks"].values()):
                for task in tasks:
                    for group in [task, *task["requests"]]:
                        for op in group["operations"]:
                            for field in ("execution_id", "container_id"):
                                value = op.get(field)
                                if value and value in seen:
                                    raise Invalid("通过项之间存在重复操作身份")
                                if value:
                                    seen.add(value)
            all_tasks.extend(tasks)
        elif any(p["verdict"] != "unverified" or "link" in p for p in part["checks"].values()):
            raise Invalid("缺少必要证据")
    if len({t["task_id"] for t in d["tasks"]}) != len(d["tasks"]):
        raise Invalid("任务身份重复")
    project(d)
    if (before != encode(d) or markdown(d) != (folder / "REPORT.md").read_text("utf-8")
            or encode(all_tasks) != encode(d["tasks"])):
        raise Invalid("汇总、明细、任务或 Markdown 不符")
    return d


def previous_record(path, scope, selected, fixture):
    d = verify(path)
    if (scope != d["scope"] or not set(selected) <= set(d["selected"])
            or any(d["fixture"].get(k) and d["fixture"][k] != fixture.get(k)
                   for k in ("repo_url", "issue_url"))):
        raise Invalid("前次范围、仓库或 Issue 与重跑不符")
    # Never forward arbitrary old metadata or old observations to a new report.
    return dict(run_id=d["run_id"], digests={k: digest(encode(d[k])) for k in ("versions", "images", "fixture")},
                sha256=digest(path.read_bytes()), verdicts={
                    r["id"]: r["verdict"] for group in SETS for r in d[group]})
