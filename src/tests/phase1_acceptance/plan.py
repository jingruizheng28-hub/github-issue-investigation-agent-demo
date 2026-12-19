"""Independent expectations and selection. No test ID is inferred from a number."""
from dataclasses import dataclass
import json
import re

from .samples import REPO

JOINT = dict(zip(("A01", "A02", "A03", "A04", "A05"), (
    "test_registered_and_unknown", "test_timeout", "test_runner_error",
    "test_truncation", "test_two_pins_and_cleanup_retry",
)))
EXPECTED = {
    "F01": "真实同仓 Issue 内容和身份一致，异仓链接在准备前拒绝",
    "F02": "两个指定提交与任务、独立检出和关键文件摘要相符",
    "F03": "省略版本时绑定启动阶段唯一一次默认分支与 HEAD",
    "F04": "移动本地远端后原任务仍使用原计划、镜像和提交，新任务读取新 HEAD",
    "F05": "常规 unittest 仓库组完整登记，发现不扣次",
    "F06": "pagination_repro 对外 adapter，内部 repository_module，无绑定，两方法齐全",
    "F07": "空清单正常完成发现，ready、Issue、副本保留，名额和结果为空",
    "F08": "两例 HTTP 422 缺 limit，completed / failed，退出 1，保存一份扣一次",
    "F09": "两页 [1,2] 和 [4,5,6] 均通过，退出 0，保存一份扣一次",
    "F10": "两次 200，第二页 [1,2,3] 与 [4,5,6] 不符，只有第二例失败",
    "F11": "类级跳过覆盖全部方法，已启动零例，completed / inconclusive，扣一次",
    "F12": "未知组在 A 拒绝并保存，无启动、无扣次",
    "F13": "同一任务先启动两次，第三次因无名额拒绝并保存",
    "F14": "无可信失败，15 秒超时，终止进程树，inconclusive，扣一次",
    "F15": "21 秒派发 1 秒，20.9、20、0.6 秒拒绝，无多扣，受控收尾",
    "F16": "三段合计 3999、4000 不误截，4001 截断，保留失败、脱敏和上游标志",
    "F17": "真实执行的三个标识、两个状态、保存位置、名额、回收均可核实",
    "F18": "两任务同组异版，重复清理安全，旧任务不能借用存活副本",
    "A01": "未知、通过、失败依次发生，累计扣两次",
    "A02": "无先行失败，超时并终止进程树",
    "A03": "执行阶段运行器错误，error / inconclusive",
    "A04": "真实超长输出仍通过，截断且三段合规",
    "A05": "双版本同组均通过，先清一份不影响另一份，重复清理安全",
    "P01": "自建库同 Issue 两个固定版本，稳定组可比，分页从失败转通过",
    "E22": "A 拒绝错身份、非法枚举、计数、超限和矛盾组合，保留旧记录",
    "E23": "保留启动和计数未知，区分已启动零例与未启动，分别结算",
    "E25": "真实失败后运行器中断仍为 error / failed，A 保存并扣一次",
    "E26": "B 目标为先失败后超时仍 failed，伪日志不算断言，待 A 确认",
    "E27": "A 按任务登记只读时间，准备至回滚或清理可用，随后注销，签名待确认",
    "E28": "实际工具行提供脱敏摘要、状态和截断，序列化合规，报告兼容",
}
SETS = dict(phase1=list(EXPECTED)[:18], joint_checks=list(JOINT),
            supplementary=list(EXPECTED)[23:])
PUBLIC = {"F01", "F02", "F03", "P01", *JOINT}
DUAL = {"F08", "F09", "F17"}
PROBES = ("E22", "E23", "E25", "E26", "E27", "E28")
FIELDS = ("repo_url", "issue_url", "commit", "other_commit", "passing_group",
          "failing_group", "timeout_group", "error_group", "verbose_group")
PINS = FIELDS[:4]


class Invalid(ValueError):
    """Only developer-defined messages, never input strings."""


def unique_pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Invalid("JSON 有重复字段")
    return obj


def read_json(path, maximum=8_000_000):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > maximum:
        raise Invalid("输入文件不存在、过大或为链接")
    try:
        result = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique_pairs,
                            parse_constant=lambda _: None)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise Invalid("无效 JSON") from None
    if type(result) is not dict:
        raise Invalid("需要 JSON 对象")
    return result


def fixture(path):
    data = read_json(path, 4096)
    if not data or data.keys() - set(FIELDS) or any(type(v) is not str for v in data.values()):
        raise Invalid("只接受 RealFixture 的字符串字段")
    repo = data.get("repo_url", "")
    if (not re.fullmatch(r"https://github\.com/[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}/[A-Za-z0-9_.-]{1,100}", repo)
            or repo.rsplit("/", 1)[1] in (".", "..") or repo.lower().endswith(".git")
            or repo.lower() in {REPO, "https://github.com/jingruizheng28-hub/github-issue-investigation-agent"}
            or re.search(r"(?i)gh[pousr]_|github_pat_|token|secret|password", repo)):
        raise Invalid("需要独立自建库的规范 GitHub 链接")
    if "issue_url" in data and not re.fullmatch(re.escape(repo) + r"/issues/[1-9][0-9]{0,11}", data["issue_url"]):
        raise Invalid("需要同仓 Issue 链接")
    for key in PINS[2:]:
        if key in data and not re.fullmatch("[0-9a-f]{40}", data[key]):
            raise Invalid("需要完整小写 SHA")
    if data.get("commit") and data.get("other_commit") == data["commit"]:
        raise Invalid("两个提交必须不同")
    groups = [data[k] for k in FIELDS[4:] if k in data]
    if len(groups) != len(set(groups)) or any(not re.fullmatch(
            r"pagination_repro|repo_[0-9]{3,6}|adapter_(?:pagination|csv)(?:_[0-9]+)?", g) for g in groups):
        raise Invalid("测试组必须为互异的登记 ID")
    return data


def select(scope, only=None):
    available = set(EXPECTED) - (PUBLIC if scope == "local" else set())
    if only is not None:
        ids = only.split(",")
        if len(set(ids)) != len(ids) or not set(ids) <= available:
            raise Invalid("重跑编号重复、未知或与范围不符")
        available = set(ids)
    return [key for key in EXPECTED if key in available]


@dataclass(frozen=True)
class Job:
    name: str
    ids: tuple
    public: bool = False
    required: tuple = ()


def schedule(selected, scope):
    jobs = []

    def add(name, ids, public=False, required=()):
        keys = tuple(k for k in ids.split() if k in selected)
        if keys and (not public or scope == "all"):
            jobs.append(Job(name, keys, public, required))

    add("cross_repo", "F01")
    for key in PROBES:
        add("contract_" + key, key)
    add("broken", "F08 F17 F06")
    add("fixed", "F09")
    add("wrong", "F10")
    for name, key in zip(("move", "stable", "empty", "zero", "unknown", "quota",
                          "timeout", "isolation", "after_error", "after_timeout"),
                         "F04 F05 F07 F11 F12 F13 F14 F18 E25 E26".split()):
        add(name, key)
    for seconds in (21, 20.9, 20, 0.6):
        add("remaining_" + str(seconds), "F15")
    for size in ("calibrate", "3999", "4000", "4001", "upstream"):
        add("volume_" + size, "F16")
    add("public_default", "F03", True, PINS[:2])
    add("public_issue", "F01", True, PINS[:2])
    for kind, pin, key in (("broken", "commit", "F08 F17"), ("fixed", "other_commit", "F09")):
        add("pin_" + kind, "F02", True, (*PINS[:2], pin))
        add("public_" + kind, key + " P01", True, (*PINS[:2], pin, "failing_group"))
    add("public_stable", "P01", True, (*PINS, "passing_group"))
    for key, method in JOINT.items():
        add(method, key, True, FIELDS)
    return jobs
