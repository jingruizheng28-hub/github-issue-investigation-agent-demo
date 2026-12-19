"""The opt-in, serial real environment path. No alternate execution backend."""
from contextlib import ExitStack
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from time import monotonic
import unittest

import httpx
from agent import GitHubIssueClient, TaskRuntime, TaskInitializationError, TestResultValidationError
from agent.ports import EnvironmentOperationError
from environment import WorkspaceConfig, WorkspaceManager
from environment.catalog import CatalogManager
from environment.checkout import _environment
from environment.sandbox.docker import SLOT, _run
from environment.sandbox.model import Deadline
from tests.real_environment import RealFixture, real_environment_suite

from .observe import Halt, Observer
from .plan import JOINT
from .samples import FILES, ISSUE, PAGE, REPO, digest, local_remote, volume


class Gap(Exception):
    pass


def local_http(request):
    if str(request.url) != "https://api.github.com/repos/phase1-local/controlled/issues/1":
        raise Halt("本地 Issue 请求越界")
    return httpx.Response(200, json=dict(number=1, html_url=ISSUE, title="Catalog pages unavailable",
                                         body="Both requests for catalog items fail."))


def check_slot():
    output = _run(["container", "ls", "-aq", "--filter", "name=^/" + SLOT + "$"],
                  Deadline(monotonic() + 3, monotonic))
    if output:
        raise Halt("共享执行位已占用")


def compare_plans(tasks, group):
    a, b = tasks
    return (group in a["plans"] and a["plans"][group] == b["plans"].get(group)
            and a["plans"][group]["source_hash"] is not None)


def joint(job, obs, issues, config, details):
    fixture = RealFixture(**config)
    method, = (case for case in real_environment_suite(obs, issues, fixture)
               if case._testMethodName == job.name)
    result = unittest.TestResult()
    method.run(result)
    details.update(suite="failed" if result.failures else "error" if result.errors else
                   "skipped" if result.skipped else "passed" if result.testsRun == 1 else "unverified",
                   assertions=len(result.failures), suite_errors=len(result.errors), method=job.name)
    if result.skipped:
        details["gap"] = "原方法跳过"
    if job.name == JOINT["A05"] and len(obs.batch()) == 2:
        details["comparable"] = compare_plans(obs.batch(), fixture.passing_group)


class Driver(Observer):
    def __init__(self, book, stack):
        super().__init__()
        self.book = book
        self.stack = stack
        self.remote = None
        self.overhead = None
        self.config = book.data["fixture"]
        self.coverage = {}
        self.issue_digest = None
        self.failure = None
        self.repo_url = None
        self.batch_start = 0
        self.pr4 = callable(getattr(CatalogManager, "run_tests", None))

    def prepare_service(self):
        self.guard()
        if self.failure:
            raise Gap(self.failure)
        if hasattr(self, "catalog"):
            return
        try:
            check_slot()
            version = _run(["version", "--format", "{{.Server.Version}}"],
                           Deadline(monotonic() + 4, monotonic)).decode("ascii")
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}(?:-[A-Za-z0-9.]+)?", version):
                raise Gap("Docker 版本不可核实")
            self.book.data["versions"]["docker"] = version
            # Separate from all reports. Retain this root if any ownership is uncertain.
            self.private = Path(tempfile.mkdtemp(prefix="pr5-state-", dir=self.book.folder.parent))
            ws = WorkspaceManager(WorkspaceConfig(self.private),
                                  usable_seconds=lambda tid: self.query(tid, "usable_seconds"),
                                  remaining_seconds=lambda tid: self.query(tid, "remaining_seconds"))
            self.attach(CatalogManager(ws))
            self.book.data["images"] = {role: dict(image_id=img.image_id, python=img.python,
                                                   error=img.error_code, available=img.available)
                                        for role, img in self.catalog.sandbox.images.items()}
            if not any(i.available for i in self.catalog.sandbox.images.values()):
                self.failure = "无已验证的预构建镜像"
                raise Gap(self.failure)
        except (Halt, Gap):
            raise
        except Exception:
            self.failure = "执行位、引擎版本或真实服务初始化不可用"
            raise Gap(self.failure) from None

    def batch(self):
        return list(self.records.values())[self.batch_start:]

    def response(self, response):
        self.api = None
        if response.status_code == 200:
            response.read()
            value = response.json()
            if not isinstance(value, dict) or "pull_request" in value:
                return
            if (isinstance(value.get("title"), str)
                    and isinstance(value.get("body") or "", str)):
                self.api = (value.get("html_url"), value.get("number"), digest(value["title"]),
                            digest(value.get("body") or ""))

    def compare_blobs(self, tid, path, pin, hashes):
        git = shutil.which("git.exe" if os.name == "nt" else "git")
        if not git or not set(FILES) <= hashes.keys():
            return False
        for key in FILES:
            left = self.query(tid, "usable_seconds")
            if left <= 0:
                return False
            result = subprocess.run(
                [git, "-c", "credential.helper=", "-c", f"core.hooksPath={os.devnull}",
                 "cat-file", "blob", pin + ":" + key],
                cwd=path, env=_environment(path.parent, "file"), timeout=min(2, left),
                stdin=subprocess.DEVNULL, capture_output=True, check=False)
            if result.returncode or digest(result.stdout) != hashes[key]:
                self.stop("公开样例关键文件与固定提交 blob 不一致", tid)
        return True

    def build_test_catalog(self, task_id, issue):
        entries = super().build_test_catalog(task_id, issue)
        rec = self.records[task_id]
        if self.public:
            if self.issue_digest is not None and rec["issue"] != self.issue_digest:
                self.stop("公开 Issue 内容已变化", task_id)
            self.issue_digest = rec["issue"]
            for name in ("passing_group", "failing_group", "timeout_group", "error_group", "verbose_group"):
                group = self.config.get(name)
                if group not in rec["plans"]:
                    continue
                plan = rec["plans"][group]
                if name in ("passing_group", "failing_group"):
                    if self.coverage.setdefault(name, plan) != plan:
                        self.extra["gap"] = "两版同组执行计划或源码不一致"
                        raise Gap(self.extra["gap"])
        return entries

    def run_tests(self, task_id, test_id, timeout_seconds):
        if self.records[task_id].get("unknown_start"):
            raise Gap("前次启动未知，禁止追加请求")
        return super().run_tests(task_id, test_id, timeout_seconds)

    def start_job(self, job):
        self.batch_start = len(self.records)
        self.public = job.public
        self.extra = {}
        self.guard()
        if not self.pr4 and job.name not in ("stable", "empty", "public_default", "public_issue",
                                             "pin_broken", "pin_fixed", "unknown"):
            if not ("F06" in job.ids and job.name == "broken"):
                raise Gap("实际 CatalogManager.run_tests 尚未交付")
        self.prepare_service()
        check_slot()
        if job.public:
            self.repo_url = self.config["repo_url"]
            self.issue_url = self.config["issue_url"]
            remote = None
        else:
            self.repo_url, self.issue_url = REPO, ISSUE
            if self.remote is None:
                self.remote = self.stack.enter_context(local_remote(self.book.folder.parent))
                self.expected_hashes = self.remote.hashes
                self.book.data["versions"]["local_commits"] = dict(self.remote.versions)
            remote = self.remote
        boundary = "github_team_fixture" if job.public else "local"
        if boundary not in self.book.data["environments"]:
            self.book.data["environments"].append(boundary)
        self.clock = type(self.clock)()
        transport = None if job.public else httpx.MockTransport(local_http)
        hooks = {"response": [self.response]} if job.public else {}
        with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, event_hooks=hooks) as client:
            issues = GitHubIssueClient(client)
            with self.observe(remote, issues):
                try:
                    if job.name in JOINT.values():
                        joint(job, self, issues, self.config, self.extra)
                    else:
                        rt = TaskRuntime(self, issues) if job.public else TaskRuntime(self, issues, clock=self.clock)
                        self.scenario(job.name, rt, remote)
                except TaskInitializationError as exc:
                    self.extra["stage"] = exc.stage
                    if exc.stage == "fetch_issue" or (job.public and exc.stage == "prepare_workspace"):
                        self.extra["external"] = "公开 Issue 或 GitHub 版本获取失败"
                        self.extra["http_status"] = getattr(exc.__cause__, "status_code", None)
                    elif isinstance(exc.__cause__, Gap):
                        self.extra["gap"] = "公开清单或输入不可比"
                    elif "IMAGE_" in str(exc.__cause__) or "ENGINE_" in str(exc.__cause__):
                        self.extra["gap"] = "当前镜像或引擎不可用"
                    else:
                        self.extra["fault"] = "任务初始化失败"
                except TestResultValidationError:
                    self.extra["validation_rejected"] = True
                    self.extra["fault"] = "A #11 校验拒绝 B 返回，核查可空值和状态组合"
                finally:
                    self.clock.release()
                    for rec in self.batch():
                        tid = rec["task_id"]
                        if tid in self.live and not rec["cleanup"]:
                            try:
                                self.close(tid)
                            except Exception:
                                self.extra["cleanup_error"] = True
                    if self.block:
                        self.extra["halt"] = self.block

    def scenario(self, name, rt, remote):
        def create(pin):
            self.guard()
            check_slot()
            return rt.create_task(self.repo_url, self.issue_url, pin)

        def run(task, group):
            self.guard()
            if group not in {e.test_id for e in task.catalog}:
                if self.public:
                    raise Gap("配置组未登记，未替换为其他组")
                self.extra["fault"] = "预期本地测试组未登记"
                return
            return rt.run_registered_test(task, group)

        def by_file(task, stem):
            candidates = [e.test_id for e in task.catalog
                          if self.plans[task.task_id, e.test_id].relative_path == f"test_{stem}.py"
                          and self.plans[task.task_id, e.test_id].execution_type == "repository_module"]
            if len(candidates) != 1:
                self.extra["fault"] = "本地方法没有唯一登记范围"
                raise Gap("缺已批准执行计划")
            return candidates[0]

        if self.public:
            cfg = self.config
            if name == "public_stable":
                a, b = create(cfg["commit"]), create(cfg["other_commit"])
                group = cfg["passing_group"]
                self.extra["comparable"] = compare_plans(self.batch(), group)
                if not self.extra["comparable"]:
                    raise Gap("对照组不一致")
                run(a, group)
                self.close(a.task_id)
                run(b, group)
                return
            pin = cfg["commit"] if name.endswith("broken") else cfg["other_commit"] if name.endswith("fixed") else None
            task = create(pin)
            if name in ("public_broken", "public_fixed"):
                if cfg["failing_group"] != PAGE:
                    raise Gap("未确认该公开失败组与分页断言对应")
                run(task, PAGE)
            return

        pins = remote.versions
        if name == "move":
            remote.move("broken")
            a = create(None)
            self.extra["moved"] = remote.move("fixed")
            run(a, PAGE)
            run(create(None), PAGE)
        elif name == "isolation":
            a, b = create(pins["broken"]), create(pins["fixed"])
            plan = self.plans[a.task_id, PAGE]
            run(a, PAGE)
            self.close(a.task_id)
            self.close(a.task_id)
            try:
                self.catalog.lookup(a.task_id, PAGE)
                self.stop("关闭后仍可查表", a.task_id)
            except EnvironmentOperationError:
                self.extra["revoked"] = not self.catalog.authorize(
                    a.task_id, "RUN_TESTS", self.records[a.task_id]["image_id"], plan)
            self.guard()
            run(b, PAGE)
        elif name in ("broken", "fixed", "wrong", "empty"):
            t = create(pins[name])
            if name != "empty" and self.pr4:
                run(t, PAGE)
            elif not self.pr4 and name == "broken":
                self.extra["missing_pr4"] = True
        elif name.startswith("volume_") and name != "volume_upstream":
            size = name.split("_")[1]
            if size == "calibrate":
                count = 100
            else:
                if self.overhead is None:
                    raise Gap("缺少独立短输出校准")
                count = int(size) - self.overhead
                self.extra["target"] = int(size)
            t = create(remote.commit(size, volume(count)))
            result = run(t, by_file(t, "volume"))
            if result:
                total = sum(map(len, (result.summary, result.stdout, result.stderr)))
                if size == "calibrate" and not result.truncated and total >= count:
                    self.overhead = total - count
                elif size != "calibrate":
                    op = self.records[t.task_id]["requests"][0]["operations"][0]
                    self.extra["uncut"] = len(result.summary) + op["output_chars"]
        else:
            t = create(pins["controls"])
            if name == "stable":
                return
            if name == "unknown":
                rt.run_registered_test(t, "unknown_pr5")
                return
            if name == "quota":
                for stem in ("stable", "zero", "stable"):
                    run(t, by_file(t, stem))
                return
            if name.startswith("remaining_"):
                self.clock.advance(t.deadline_monotonic, float(name.split("_")[1]))
                run(t, by_file(t, "stable"))
                return
            run(t, by_file(t, name.removeprefix("volume_")))
