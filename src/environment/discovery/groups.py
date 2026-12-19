"""Group by complete replay identity. Assign public IDs before applying Issue relevance."""
import re
from collections import Counter
from dataclasses import dataclass, replace

from ..sandbox.model import RUN_TESTS, ExecutionPlan, Fault, validate
from .events import group_plan
from .scan import sample_evidence

LABELS = {"plain": "普通字段", "empty": "中间空字段", "quoted_comma": "引号内逗号",
          "escaped_quote": "双引号转义", "mixed": "组合字段", "first_page": "基础分页",
          "page_offset": "页码偏移", "resize": "动态分页大小", "last_page": "末页边界",
          "sequence": "跨页一致性"}
SENSITIVE = re.compile(r"token|password|secret|auth|api_?key|gh[pousr]_|github_pat_|"
                       r"ignore_.*instructions?|system_prompt|[a-z0-9]{32,}", re.I)


@dataclass(frozen=True)
class Group:
    test_id: str
    description: str
    source: str
    plan: ExecutionPlan
    image_id: str
    relevance: int
    evidence: tuple


def display(name):
    if SENSITIVE.search(name) or not re.fullmatch(r"[A-Za-z0-9_./-]+", name):
        return "[已隐藏]"
    return name if len(name) <= 96 else "…" + name[-95:]


def describe(plan, relevance, duplicate):
    count = len(plan.selected_case_ids)
    if plan.binding:
        target = display(plan.binding.target_function)
        if duplicate:
            target = f"{display(plan.relative_path)} 中 {target}"
        scenarios = "、".join(LABELS[case] for case in plan.selected_case_ids)
        subject = "CSV" if plan.binding.template_id == "csv" else "分页"
        return f"检查 {target} 的{subject}处理（{scenarios}），共 {count} 个用例"
    module, = plan.modules
    label = display(plan.relative_path if duplicate else module)
    matches = []
    for case in plan.selected_case_ids:
        name = case.rsplit(".", 1)[-1]
        score = relevance.score(name)
        if score >= 2 and not SENSITIVE.search(name):
            matches.append((score, name))
    best = max((s for s, _ in matches), default=0)
    focus = list(dict.fromkeys(display(n) for s, n in matches if s == best))[:3]
    return f"检查 {label}，共 {count} 个用例" + ("，包括 " + "、".join(focus) if focus else "")


def compatibility(plan, sample):
    if not sample or plan.modules != ("check_pagination",) or plan.relative_path != "check_pagination.py":
        return False
    prefix = "check_pagination.CatalogPaginationTests."
    return (plan.source_hash == sample["files"][plan.relative_path]
            and len(plan.selected_case_ids) == 2
            and set(plan.selected_case_ids) == {prefix + name for name in ("test_first_page", "test_second_page")})


def identity(plan):
    b = plan.binding
    return (plan.relative_path, plan.import_root, plan.extra_root or "", plan.modules,
            (b.target_module, b.target_function, b.template_id, b.parameter_map, b.pagination, b.definition_line) if b else (),
            plan.selected_case_ids, plan.source_hash)


def groups(scan, records, image_id, relevance):
    unique = {}
    rejected = []
    for record in records:
        if record["item"]["status"] != "ready":
            continue
        try:
            plan = group_plan(record, scan)
            path = plan.relative_path
            facts = scan.structures.get(path)
            if path not in scan.candidates or (facts and facts["sha256"] != plan.source_hash):
                raise ValueError
            validate(scan.task_id, RUN_TESTS, image_id, replace(plan, group_id="pending"), 1)
            evidence = (record["seq"],)
            if plan.binding:
                proof = next(f for f in facts["functions"] if f["name"] == plan.binding.target_function)
                if type(proof["line"]) is not int or plan.binding.definition_line != proof["line"]:
                    raise ValueError
                evidence += (proof["line"], tuple(proof["clues"]), tuple(proof["calls"]))
            unique.setdefault(plan, evidence)
        except (KeyError, IndexError, TypeError, Fault, ValueError, StopIteration):
            rejected.append(dict(seq=record["seq"], reason="UNVERIFIED_SCOPE"))
    counts = Counter(p.binding.template_id for p in unique if p.binding)
    names = Counter(p.modules for p in unique)
    sample = sample_evidence(scan.structures)
    serial = Counter()
    table = {}
    for plan in sorted(unique, key=identity):
        # File-level scan relevance may include a different function in the
        # same file. Rank a registered group using its own symbols only.
        score = relevance.score(plan.relative_path.rsplit("/", 1)[-1])
        source = "adapter"
        if plan.binding:
            template = plan.binding.template_id
            serial[template] += 1
            test_id = "adapter_" + template
            if counts[template] > 1:
                test_id += f"_{serial[template]:03d}"
            score = max(score, relevance.score(plan.binding.target_function), min(2, relevance.score(template)))
        elif compatibility(plan, sample):
            test_id = "pagination_repro"
        else:
            source = "repository"
            serial["repo"] += 1
            test_id = f"repo_{serial['repo']:03d}"
        if test_id in table:
            raise ValueError("duplicate catalog ID")
        bound = replace(plan, group_id=test_id)
        validate(scan.task_id, RUN_TESTS, image_id, bound, 1)
        if test_id == "pagination_repro":
            description = "检查商品目录第一页和第二页的返回数据"
        else:
            description = describe(plan, relevance, names[plan.modules] > 1)
        if plan.modules:
            for case in plan.selected_case_ids:
                cls, method = case.rsplit(".", 2)[-2:]
                score = max(score, relevance.score(cls), relevance.score(method))
        table[test_id] = Group(test_id, description, source, bound, image_id, score, unique[plan])
    return table, rejected
