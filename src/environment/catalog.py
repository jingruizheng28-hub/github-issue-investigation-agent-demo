"""B's in-memory catalog. A receives copies of public entries, never an execution plan."""
from __future__ import annotations

import math
import re
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agent.ports import EnvironmentOperationError
from shared.config import DEFAULTS
from shared.contracts import IssueInfo, TestCatalogEntry, TestResult, WorkspaceResult

from .discovery.events import PROBLEMS
from .discovery.groups import Group, groups
from .discovery.scan import PreScanResult, Relevance, choose_image, prescan
from .results import convert, result, unavailable
from .sandbox.attempt import Attempt, bind, remaining
from .sandbox.model import Fault, validate
from .sandbox import DISCOVER, RUN_TESTS, ExecutionPlan, Sandbox, SandboxResult

if TYPE_CHECKING:
    from .workspace import Manifest, WorkspaceManager


@dataclass
class _Task:
    snapshot: Manifest
    image_id: str | None = None
    scan: PreScanResult | None = None
    discovery: ExecutionPlan | None = None
    result: SandboxResult | None = None
    groups: dict[str, Group] | None = None
    published: dict[str, Group] | None = None


def _error(code):
    return EnvironmentOperationError(f"{code} [build_test_catalog] no verified catalog available")


class CatalogManager:
    def __init__(self, workspaces: WorkspaceManager, sandbox: Sandbox | None = None):
        self.workspaces = workspaces
        self._guard = workspaces._guard
        self._tasks: dict[str, _Task] = {}
        service = sandbox or Sandbox(workspaces)
        with self._guard:
            if workspaces.catalog is not None or workspaces._busy or workspaces._live:
                raise ValueError("initialize the catalog once, before accepting tasks")
            self.sandbox = service
            if self.sandbox.workspaces is not workspaces:
                raise ValueError("different workspace manager")
            workspaces.catalog = self

    def discard(self, task_id):
        # Called with the workspace guard held, including pending physical cleanup.
        self._tasks.pop(task_id, None)

    def prepare_workspace(self, task_id: str, repo_url: str, requested_version: str | None) -> WorkspaceResult:
        return self.workspaces.prepare_workspace(task_id, repo_url, requested_version)

    def cleanup_workspace(self, task_id: str) -> None:
        self.workspaces.cleanup_workspace(task_id)

    def _live(self, task_id):
        state = self._tasks.get(task_id)
        if state is None or state.snapshot is not self.workspaces.manifest(task_id):
            raise _error("INVALID_TASK")
        return state

    def authorize(self, task_id, operation, image_id, plan):
        with self._guard:
            try:
                state = self._live(task_id)
            except EnvironmentOperationError:
                return False
            if image_id != state.image_id:
                return False
            if operation == DISCOVER:
                return state.discovery is plan and state.groups is None
            group, _ = self._group(state, plan.group_id)
            return operation == RUN_TESTS and group is not None and group.plan is plan

    def _group(self, state, test_id):
        if state.groups is None:
            return None, ("rejected", "清单尚未就绪")
        group = state.groups.get(test_id)
        if not group:
            return None, ("rejected", "本任务未登记该测试组")
        if (not state.published or state.published.get(test_id) is not group or group.test_id != test_id
                or group.plan.group_id != test_id or group.image_id != state.image_id
                or group.plan.relative_path not in state.snapshot.files):
            return None, ("rejected", "测试组、来源或计划归属不符")
        try:
            validate(state.snapshot.task_id, RUN_TESTS, state.image_id, group.plan, 1)
        except (Fault, ValueError, TypeError):
            return None, ("rejected", "测试组绑定或执行范围非法")
        if not any(i.available and i.image_id == group.image_id for i in self.sandbox.images.values()):
            return None, ("error", "固定镜像不可用")
        return group, None

    def lookup(self, task_id: str, test_id: str) -> Group:
        if type(task_id) is not str or type(test_id) is not str:
            raise _error("INVALID_GROUP")
        with self._guard:
            group, problem = self._group(self._live(task_id), test_id)
            if problem:
                raise _error("INVALID_GROUP")
            return group

    def run_tests(self, task_id: str, test_id: str, timeout_seconds: int) -> TestResult:
        clock = self.workspaces._clock
        entered = clock()
        if type(task_id) is not str or not task_id.strip() or type(test_id) is not str:
            raise EnvironmentOperationError("INVALID_IDENTITY [run_tests]")
        with self._guard:
            snapshot = self.workspaces.manifest(task_id)
            if type(snapshot.commit_id) is not str or not re.fullmatch("[a-f0-9]{40}", snapshot.commit_id):
                raise EnvironmentOperationError("INVALID_COMMIT [run_tests]")
        answer = self._run(snapshot, test_id, timeout_seconds, entered)
        answer.duration_ms = max(0, round((clock() - entered) * 1000))
        return answer

    def _run(self, snapshot, test_id, seconds, entered):
        if type(seconds) is not int or seconds <= 0:
            return result(snapshot, test_id, "rejected", "时限必须为正整数秒")
        task_id, clock = snapshot.task_id, self.workspaces._clock
        limit = min(seconds, DEFAULTS.execution.test_timeout_seconds, 15)
        try:
            end = min(entered + limit, clock() + remaining(self.workspaces._usable, task_id, limit))
            with self._guard:
                state = self._tasks.get(task_id)
                if state is None or state.snapshot is not snapshot:
                    return result(snapshot, test_id, "rejected", "清单未建立或已撤销")
                group, problem = self._group(state, test_id)
                if problem:
                    return result(snapshot, test_id, *problem)
            end = min(end, clock() + remaining(self.workspaces._usable, task_id, limit))
        except Fault:
            return result(snapshot, test_id, "error", "任务时间查询失败")
        call = Attempt(snapshot, group, end)
        try:
            reader = self.workspaces.exploration
            switch = reader.testing(task_id, end) if reader is not None else nullcontext()
            with switch, bind(call):
                left = end - clock()
                if left <= 0:
                    return result(snapshot, test_id, "rejected", "启动前时限已耗尽")
                receipt = self.sandbox.execute(task_id, RUN_TESTS, group.image_id, group.plan, left)
            return convert(call, receipt)
        except EnvironmentOperationError:
            if not call.claimed:
                return result(snapshot, test_id, "error", "检索容器释放未确认，未派发测试")
            return unavailable(call)
        except Exception:
            # Never redispatch. The sandbox may already have sent the start request.
            return unavailable(call)

    def _budget(self, task_id, maximum):
        if self.workspaces._usable is None:
            return maximum
        available = self.workspaces._usable(task_id)
        if type(available) not in (float, int) or not math.isfinite(available) or available <= 0:
            raise _error("NO_TIME")
        return min(maximum, available)

    def build_test_catalog(self, task_id: str, issue: IssueInfo) -> list[TestCatalogEntry]:
        if type(task_id) is not str or not task_id.strip():
            raise _error("INVALID_TASK")
        try:
            with self._guard:
                if task_id in self._tasks:
                    raise _error("ALREADY_BUILT")
                state = _Task(self.workspaces.manifest(task_id))
                self._tasks[task_id] = state
            return self._build(task_id, state, issue)
        except EnvironmentOperationError:
            raise
        except Exception as exc:
            raise _error("CATALOG_INTERRUPTED") from exc

    def _build(self, task_id, state, issue):
        clock = self.workspaces._clock
        with self.workspaces.use_workspace(task_id) as repo:
            with self._guard:
                self._live(task_id)
            state.scan = scan = prescan(repo, state.snapshot, issue, clock=clock,
                                        usable=self._budget(task_id, DEFAULTS.prescan.timeout_ms / 1000))
            if not scan.plan or scan.status == "failed":
                raise _error(scan.warnings[-1]["code"] if scan.warnings else "PRESCAN_FAILED")
            image = choose_image(scan, self.sandbox.images)
            if not image.available:
                raise _error(image.error_code or "IMAGE_MISSING")
        # Close the static use lease before the executor takes its own. No refresh of the clock.
        start = clock()
        limit = self._budget(task_id, DEFAULTS.discovery.discovery_timeout_seconds)
        reserve = min(DEFAULTS.sandbox.cleanup_timeout_seconds, limit / 5)
        plan = ExecutionPlan((), discovery=scan.plan)
        with self._guard:
            self._live(task_id)
            state.image_id = image.image_id
            state.discovery = plan
        try:
            work = limit - reserve - max(0, clock() - start)
            if work <= 0:
                raise _error("NO_TIME")
            state.result = result = self.sandbox.execute(task_id, DISCOVER, image.image_id, plan, work)
        finally:
            with self._guard:
                state.discovery = None
        data = result.data
        data.update(discovery_budget_ms=round(limit * 1000), reserve_ms=round(reserve * 1000),
                    elapsed_ms=round((clock() - start) * 1000), prescan_status=scan.status)
        with self._guard:
            self._live(task_id)
        table, rejected = groups(scan, data.get("records", []), state.image_id, Relevance(issue))
        if rejected:
            data["rejected_groups"] = rejected
        if rejected or scan.status != "completed" or data["discovery_status"] != "completed":
            data["discovery_status"] = "partial" if table else "failed"
        if data["discovery_status"] == "failed":
            reason = next((r["item"]["status"] for r in data.get("records", [])
                           if r["item"]["status"] in PROBLEMS), None)
            if not reason and any(t.get("status") == "timeout" for t in data.get("timeline", [])):
                reason = "BRANCH_TIMEOUT"
            if not reason and scan.status == "partial" and scan.warnings:
                reason = scan.warnings[-1]["code"]
            raise _error(data.get("error_code") or reason or "DISCOVERY_FAILED")
        entries = [TestCatalogEntry(test_id=g.test_id, source=g.source, description=g.description)
                   for g in sorted(table.values(), key=lambda g: -g.relevance)]
        with self._guard:
            if self._live(task_id) is not state or state.groups is not None:
                raise _error("REGISTRATION_CHANGED")
            state.groups = table
            state.published = table.copy()
        return entries
