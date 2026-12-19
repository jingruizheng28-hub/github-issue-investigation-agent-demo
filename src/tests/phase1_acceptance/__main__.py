"""Explicit developer entry point. All external activity requires an idle window."""
import argparse
import ast
from contextlib import ExitStack
from dataclasses import asdict
import importlib
from importlib.metadata import version
import importlib.util
from pathlib import Path
import re
import sys

from .judge import judge
from .plan import Invalid, fixture, read_json, select
from .report import Journal, check, previous_record, verify
from .samples import ROOT, REPO, digest


def fingerprint(baseline, pr4):
    from shared.config import DEFAULTS
    actual = {}
    for sub in ("agent", "environment", "sandbox_images", "shared", "tests/phase1_acceptance"):
        for p in sorted((ROOT / sub).rglob("*")):
            if p.suffix in (".py", ".lock", ".toml", ".md") or p.name in ("Dockerfile", ".dockerignore"):
                actual[p.relative_to(ROOT).as_posix()] = digest(p.read_bytes())
    for rel in ("config/defaults.toml", "tests/real_environment.py", "tests/__init__.py"):
        actual[rel] = digest((ROOT / rel).read_bytes())
    meta = dict(python=sys.version.split()[0], docker=None, config=asdict(DEFAULTS),
                config_sha256=actual["config/defaults.toml"], pr4_patch=pr4,
                pr4_entry=None, imports={}, files_sha256=digest(str(sorted(actual.items()))),
                A_PR=11, A_SHA=None, B2=None, B3patch=None)
    module = ast.parse((ROOT / "environment/catalog.py").read_bytes())
    meta["pr4_declared"] = any(isinstance(m, ast.FunctionDef) and m.name == "run_tests"
                               for c in module.body if isinstance(c, ast.ClassDef) and c.name == "CatalogManager"
                               for m in c.body)
    if baseline.is_file():
        m = read_json(baseline)
        for key, size in (("A11", 40), ("B2", 40), ("B3patch", 64)):
            if not re.fullmatch("[a-fA-F0-9]{%d}" % size, m[key]):
                raise Invalid("组合清单的版本字段无效")
        mismatches = [k for k in actual if not k.startswith("tests/phase1_acceptance/")
                      and m["files"].get(k) != actual[k]]
        # Include image metadata and deletions. Never read paths supplied by a manifest.
        mismatches.extend(k for k in m["files"] if k.startswith(("agent/", "environment/", "sandbox_images/",
                                                                  "shared/")) and k not in actual)
        meta.update(baseline_sha256=digest(baseline.read_bytes()), changed_count=len(mismatches),
                    B2=m["B2"], B3patch=m["B3patch"], B3round=int(m["B3round"]),
                    A_SHA=m["A11"] if not any(k.startswith(("agent/", "shared/", "tests/"))
                                              for k in mismatches) else None)
    return meta


def dependencies(meta):
    meta.setdefault("imports", {})
    packages = ("httpx", "jsonschema")
    meta["dependencies"] = {k: bool(importlib.util.find_spec(k)) for k in packages}
    if not meta["dependencies"]["httpx"]:
        return "缺 A 导入依赖 httpx"
    names = ("shared", "shared.contracts", "shared.config", "agent", "agent.runtime", "agent.github",
             "environment", "environment.catalog", "environment.workspace", "environment.sandbox.service",
             "agent.budget", "agent.session", "agent.ports", "environment.sandbox.model",
             "environment.sandbox.protocol", "environment.sandbox.lifecycle", "environment.checkout",
             "tests", "tests.real_environment", "tests.phase1_acceptance", "tests.phase1_acceptance.__main__")
    if meta.get("pr4_declared"):
        names += ("environment.results", "environment.sandbox.cases", "environment.sandbox.attempt",
                  "sandbox_images.redaction")
    try:
        meta["package_versions"] = {k: version(k) for k in packages if meta["dependencies"][k]}
        meta["import_sha256"] = {}
        for name in names:
            m = importlib.import_module(name)
            loc = Path(m.__file__).resolve().relative_to(ROOT).as_posix()
            expected = name.replace(".", "/")
            if loc not in (expected + ".py", expected + "/__init__.py"):
                return "导入来源不符"
            meta["imports"][name] = loc
            meta["import_sha256"][name] = digest((ROOT / loc).read_bytes())
        from agent import BudgetConfig, runtime
        from environment import catalog, workspace
        from shared import contracts
        from shared.config import DEFAULTS
        from tests import real_environment
        modules = [runtime, catalog, workspace, real_environment]
        if meta.get("pr4_declared"):
            modules.append(importlib.import_module("environment.results"))
        for module in modules:
            for key in ("TestResult", "ExecutionStatus", "TestOutcome", "IssueInfo",
                        "WorkspaceResult", "TestCatalogEntry", "TaskStatus"):
                if getattr(module, key, getattr(contracts, key)) is not getattr(contracts, key):
                    return "共享类型来源冲突"
        budget = asdict(BudgetConfig())
        if any(budget[k] != v for section in (DEFAULTS.runtime, DEFAULTS.execution)
               for k, v in asdict(section).items()):
            return "A/B 预算配置不一致"
        meta["pr4_entry"] = callable(getattr(catalog.CatalogManager, "run_tests", None))
        meta["A_config"] = budget
    except Exception as exc:
        meta["import_error_type"] = type(exc).__name__
        return "真实组合导入或配置核对失败"
    return None


def negative_link():
    from agent import TaskRuntime
    from .contract import Counterexample
    class Guard(Counterexample):
        prepares = 0
        fetches = 0

        def prepare_workspace(self, *args):
            self.prepares += 1
            raise RuntimeError

        def fetch_issue(self, *args, **kwargs):
            self.fetches += 1
            raise RuntimeError

    guard = Guard()
    rejected = False
    try:
        TaskRuntime(guard, guard).create_task(REPO, "https://github.com/phase1-local/other/issues/1")
    except ValueError:
        rejected = True
    except Exception:
        pass
    ok = rejected and guard.prepares == guard.fetches == 0
    return check("passed" if ok else "failed", "异仓链接在取数前拒绝" if ok else "异仓链接校验失败",
                 dict(prepares=guard.prepares, fetches=guard.fetches))


def run(book, idle, approved, unavailable):
    driver = None
    complete = True
    if unavailable:
        book.data["limitations"].append(unavailable)
    meta = book.data["versions"]
    if meta.get("pr4_entry") is False or meta.get("pr4_declared") is False:
        book.data["limitations"].append("缺实际 CatalogManager.run_tests，未验证执行与结果转换。")
    if meta.get("dependencies", {}).get("jsonschema") is False:
        book.data["limitations"].append("缺 jsonschema，E28 真实工具入口不可用。")
    if not idle:
        book.data["limitations"].append("未确认独占空闲时段，未探测或使用 Docker。")
    with ExitStack() as stack:
        for job in book.jobs:
            name = job.name
            checks = {}
            tasks = []
            details = {}
            missing = [k for k in job.required if k not in book.data["fixture"]]
            reason = None
            interrupted = False
            real = name != "cross_repo" and not name.startswith("contract_")
            if missing:
                reason = "缺自建库字段 " + ", ".join(missing)
            elif job.public and not approved:
                reason = "未确认自建公开样例授权和预检"
            elif unavailable:
                reason = unavailable
            elif real and not idle:
                reason = "未确认空闲执行时段"
            elif real and driver and driver.block:
                reason = "安全暂停，" + driver.block
            if real and not job.public and meta.get("pr4_declared") is False and name not in (
                    "stable", "empty", "unknown"):
                if reason:
                    reason += "，缺 PR4 真实入口"
            if reason:
                book.save(job, {k: check("unverified", reason) for k in job.ids})
                continue
            try:
                if name == "cross_repo":
                    checks["F01"] = negative_link()
                elif not real:
                    from .contract import probe
                    key, = job.ids
                    checks[key], details["controlled_A_only"] = probe(key)
                else:
                    from .driver import Driver, Gap, Halt
                    driver = driver or Driver(book, stack)
                    try:
                        driver.start_job(job)
                    except Gap as exc:
                        driver.extra["gap"] = str(exc)
                    except Halt as exc:
                        driver.block = driver.block or str(exc)
                    finally:
                        tasks = driver.batch()
                        details = driver.extra
                        if driver.block:
                            details["halt"] = driver.block
                            complete = False
                            book.data["limitations"].append(driver.block)
                    for key in job.ids:
                        if details.get("missing_pr4") and key != "F06":
                            checks[key] = check("unverified", "缺 PR4 真实入口")
                        else:
                            checks[key] = judge(key, name, tasks, details)
            except (KeyboardInterrupt, SystemExit):
                complete = False
                interrupted = True
                reason = "人工中止，未补发请求"
            except ImportError:
                reason = "缺工具依赖 jsonschema 或其他真实模块"
            except Exception:
                complete = False
                reason = "验收程序发生异常，请核对分项断点和真实接口"
                if driver and real and any(t["task_id"] in driver.live for t in tasks):
                    driver.block = "异常后未确认资源安全"
            for k in job.ids:
                checks.setdefault(k, check("unverified", reason or "观察不足"))
            book.save(job, checks, tasks, **details)
            if interrupted:
                book.data["limitations"].append(reason)
                break
    return complete


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Invalid("参数无效，见 --help")


def main(argv=None):
    p = Parser(description=__doc__)
    p.add_argument("--scope", choices=("local", "all"), default="local")
    p.add_argument("--out", type=Path)
    p.add_argument("--fixture", type=Path)
    p.add_argument("--baseline", type=Path, default=ROOT.parent / "INITIAL-COMBINED.json")
    p.add_argument("--pr4-sha256")
    p.add_argument("--idle-confirmed", action="store_true", help="调度方已确认独占且无其他任务")
    p.add_argument("--approved-repo", help="已授权且两版已预检的自建仓库完整 URL，必须与配置一致")
    p.add_argument("--only")
    p.add_argument("--previous", type=Path)
    p.add_argument("--after", choices=("repair", "dependency", "recovery"))
    p.add_argument("--verify", type=Path)
    try:
        args = p.parse_args(argv)
        if args.verify:
            if any((args.out, args.fixture, args.only, args.previous, args.approved_repo, args.idle_confirmed)):
                raise Invalid("核验模式只读")
            verify(args.verify)
            print("报告、分类与证据一致")
            return 0
        if not args.out or (args.scope == "local" and (args.fixture or args.approved_repo)):
            raise Invalid("需要独立输出目录，本地范围不接受公开参数")
        if any(x is not None for x in (args.only, args.previous, args.after)) and not all(
                (args.only, args.previous, args.after)):
            raise Invalid("复验需同时提供 --only、--previous 和 --after")
        if args.pr4_sha256 and not re.fullmatch("[a-fA-F0-9]{64}", args.pr4_sha256):
            raise Invalid("PR4 摘要无效")
        selected = select(args.scope, args.only)
        cfg = fixture(args.fixture) if args.fixture else {}
        if args.approved_repo and args.approved_repo != cfg.get("repo_url"):
            raise Invalid("授权目标不符")
        old = previous_record(args.previous, args.scope, selected, cfg) if args.previous else None
        out = args.out.resolve()
        if (out.is_relative_to(ROOT) or any(re.fullmatch("[a-f0-9]{32}", part) for part in out.parts)
                or (out / "results.json").exists() or (out / "checkpoints").is_dir()
                or args.previous and out.is_relative_to(args.previous.parent.resolve())):
            raise Invalid("输出目录不能位于程序仓库或旧运行内部")
        meta = fingerprint(args.baseline, args.pr4_sha256)
        meta["offline_only"] = not args.idle_confirmed
        gap = dependencies(meta)
        if not meta["A_SHA"] and args.idle_confirmed:
            gap = "缺可核实的 A 快照或清单，不能启动真实服务"
        book = Journal(out, args.scope, selected, meta, cfg, old, args.after)
        print("A #11", meta["A_SHA"], "B2", meta["B2"], "B3", meta["B3patch"],
              "PR4 declaration", meta["pr4_declared"], "entry", meta["pr4_entry"], args.scope, selected,
              "local Git", "broken/fixed/wrong/empty/controls",
              "GitHub", args.approved_repo or "禁用", "输出", book.folder.name, flush=True)
        complete = False
        try:
            complete = run(book, args.idle_confirmed, bool(args.approved_repo), gap)
        except (Exception, KeyboardInterrupt):
            book.data["limitations"].append("程序中断，保留已落盘事实，禁止自动重放")
        book.finish(complete)
        print(book.data["overall"], book.data["selected_passed"])
        return 0 if complete and selected == book.data["selected_passed"] else 1
    except Invalid as e:
        print(str(e), file=sys.stderr)
    except Exception:
        print("输入、依赖或证据完整性检查失败", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
