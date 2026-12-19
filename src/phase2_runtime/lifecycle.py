"""Task-local authority, clock and EnvironmentPort for A #11."""

from __future__ import annotations

import asyncio
import math
import time
from typing import Callable

from agent import BudgetConfig, TaskExecutionError, TaskRuntime, TestResultValidationError
from agent.context import sanitize, citation_text
from shared import ExecutionStatus, TaskStatus, TestCatalogEntry, TestOutcome, TestResult

from .safety import Blocked, excerpt, natural, public, require, signals


class BudgetLink:
    """A samples our clock once in BudgetState.__init__, before fetching the issue.

    During create_task A doesn't expose its budget. Mirror *that exact first
    tick* with the same frozen config until the session can be bound. Never
    start a second timer on prepare, return, rollback or cleanup.
    """

    def __init__(self, task_id: str, now: Callable[[], float] = time.monotonic):
        self.task_id, self.now = task_id, now
        self.config = BudgetConfig()
        self.started = self.deadline = self.budget = None
        self.active = self.used = False
        self.queries = {"initialization": 0, "session": 0, "cleanup": 0}
        self.b_queries = {"initialization": 0, "session": 0, "cleanup": 0}
        self.timeline = []
        self.closing = False
        self.clock_error = False
        self.test_end = self.cleanup_start = self.cleanup_end = None

    def allocate(self):
        require(not self.used, "task_already_allocated")
        self.used = self.active = True
        return self.task_id

    def clock(self):
        try:
            tick = self.now()
            require(math.isfinite(tick) and tick >= getattr(self, "_last", tick), "clock_unavailable")
            self._last = tick
        except Exception:
            self.clock_error = True
            raise Blocked("clock_unavailable") from None
        if self.active and self.started is None:
            self.started = tick
            self.deadline = tick + self.config.task_timeout_seconds
        if self.started is not None:
            # A #11 begin_model_call reads started then usable_seconds immediately before generate.
            self.previous_sample_ms = getattr(self, "sample_ms", None)
            self.sample_ms = int(1000 * (tick - self.started))
        return tick

    def bind(self, task):
        self.check(task.task_id)
        require(task.budget.config == self.config and self.started == task.budget.started_monotonic
                and self.deadline == task.deadline_monotonic == task.budget.deadline_monotonic
                and (self.budget is None or self.budget is task.budget), "clock_mismatch")
        self.budget = task.budget

    def check(self, task_id):
        require(self.active and self.started is not None and type(task_id) is str
                and task_id == self.task_id, "unknown_budget")

    def remaining_seconds(self, task_id):
        self.check(task_id)
        key = "cleanup" if self.closing else ("session" if self.budget else "initialization")
        self.queries[key] += 1
        if self.budget:
            require(self.budget.deadline_monotonic == self.deadline, "clock_mismatch")
            return self.budget.remaining_seconds()
        return max(0.0, self.deadline - self.clock())

    def usable_seconds(self, task_id):
        left = self.remaining_seconds(task_id)
        return max(0.0, left - self.config.finalization_reserve_seconds)

    def work_seconds(self, task_id):
        self.check(task_id)
        self.b_queries["session" if self.budget else "initialization"] += 1
        left = self.usable_seconds(task_id)
        if self.test_end is not None:
            left = min(left, max(0.0, self.test_end - self.clock()))
        return left

    def cleanup_seconds(self, task_id):
        self.check(task_id)
        stage = "cleanup" if self.closing else "session" if self.budget else "initialization"
        self.b_queries[stage] += 1
        left = self.remaining_seconds(task_id)
        if self.cleanup_end is not None:
            left = min(left, max(0.0, self.cleanup_end - self.clock()))
        return left

    def final_elapsed(self):
        try:
            return self.elapsed_ms()
        except Blocked:
            return None

    def elapsed_ms(self):
        return int(1000 * (self.clock() - self.started)) if self.started is not None else None

    def mark(self, stage):
        self.timeline.append(dict(stage=stage, elapsed_ms=self.elapsed_ms()))

    def release(self):
        self.active = False


def quota(task):
    return dict(consumed=task.budget.consumed_test_runs, reserved=task.budget.reserved_test_slots,
                saved=len(task.test_results), status=task.status.value,
                remaining_seconds=task.budget.remaining_seconds())


def _acknowledged(result):
    return result is None or result is True


def result_view(result: TestResult, task_id, test_id, commit):
    """Preserve nulls, never copy streams or a foreign result's content."""
    if not isinstance(result, TestResult) or any(
        type(getattr(result, name, None)) is not str or getattr(result, name) != expected
        for name, expected in (("task_id", task_id), ("test_id", test_id), ("commit_id", commit))
    ):
        return {"identity_ok": False}
    # Capture enough for settlement, even if A must reject the rest. The
    # observer may not convert a malformed return into an EnvironmentPort error.
    kinds = dict(started=(bool, type(None)), tests_run=(int, type(None)),
                 exit_code=(int, type(None)), duration_ms=(int,), truncated=(bool,),
                 summary=(str,), stdout=(str,), stderr=(str,), rejection_reason=(str, type(None)),
                 execution_status=(ExecutionStatus,), test_outcome=(TestOutcome,))
    invalid = [k for k, types in kinds.items() if type(getattr(result, k, ...)) not in types]
    if invalid:
        return dict(identity_ok=True, invalid_fields=invalid, task_id=task_id, test_id=test_id,
                    commit_id=commit, started=None if "started" in invalid else result.started,
                    tests_run=None if "tests_run" in invalid else result.tests_run)
    texts = [result.summary, result.stdout, result.stderr]
    summary = sanitize(result.summary)
    cited = sanitize(result.rejection_reason or result.summary)
    return dict(identity_ok=True, task_id=task_id, test_id=test_id, commit_id=commit,
                execution_status=result.execution_status.value, test_outcome=result.test_outcome.value,
                started=result.started, tests_run=result.tests_run, exit_code=result.exit_code,
                duration_ms=result.duration_ms, truncated=result.truncated,
                rejected_because=bool((result.rejection_reason or "").strip()),
                reason_supplied=result.rejection_reason is not None, text_chars=sum(map(len, texts)),
                summary=excerpt(summary), summary_chars=len(result.summary),
                stdout_chars=len(result.stdout), stderr_chars=len(result.stderr),
                citation_summary=excerpt(citation_text(cited), 300), citation_truncated=result.truncated or len(cited) > 300,
                citation_chars=len(cited), detail_clipped=len(summary) > 512 or summary != result.summary,
                http_status=signals(summary))


def consistent(r):
    """Phase 1 agreement plus the 17 Dec addendum. No change to A's validation."""
    if not r or r.get("identity_ok") is not True or r.get("invalid_fields"):
        return False
    started, ran, code = r["started"], r["tests_run"], r["exit_code"]
    status, outcome = r["execution_status"], r["test_outcome"]
    if (not natural(r["duration_ms"]) or type(r["truncated"]) is not bool
            or not natural(r["text_chars"]) or r["text_chars"] > 4000
            or (code is not None and type(code) is not int)
            or (ran is not None and not natural(ran))
            or status not in {"completed", "rejected", "timed_out", "error"}
            or outcome not in {"passed", "failed", "inconclusive"}
            or (status == "rejected") != r["rejected_because"]
            or (status != "rejected" and r["reason_supplied"])):
        return False
    if started is None:
        return (ran is None and code is None and status == "error" and outcome == "inconclusive")
    if started is False:
        return ran == 0 and code is None and status in {"rejected", "error"} and outcome == "inconclusive"
    if started is not True or status == "rejected":
        return False
    if status == "completed" and (ran is None or code is None):
        return False
    if outcome == "passed":
        return status == "completed" and code == 0 and ran > 0
    if outcome == "failed":
        if ran == 0 or (status == "completed" and code == 0):
            return False
        if status == "timed_out":
            return None  # E26 awaits a shared decision.
    return True


class TaskPort:
    """One instance, one fixed task. Only the trusted host constructs this adapter."""

    def __init__(self, target, control, link, workspaces, catalog, exploration, ledger):
        control.check(target)
        require(target.allow_tests is False or catalog is not None, "catalog_unavailable")
        self.target, self.control, self.link = target, control, link
        self.workspaces, self.catalog, self.exploration = workspaces, catalog, exploration
        self.ledger = ledger
        self.task = self.workspace = self.snapshot = self.current = None
        self.tests = []
        self.entries = ()
        self.catalog_status = "not_reached"
        self.preparing = self.bound_issue = self.dispatched = self.closed = self.blocked = False
        self.cleanup = {"attempted": False, "exploration_closed": None, "workspace_closed": None}

    def check(self, task_id, commit=None):
        self.link.check(task_id)
        require(not self.closed and not self.blocked and self.snapshot is not None,
                "task_inactive")
        require(self.snapshot is self.workspaces.manifest(task_id)
                and self.snapshot.task_id == task_id == self.workspace.task_id
                and self.snapshot.commit_id == self.workspace.commit_id == self.control.commit_id
                and (commit is None or commit == self.snapshot.commit_id), "pin_changed")
        if self.task is not None:
            require(self.task.workspace is self.workspace and self.task.budget is self.link.budget
                    and self.task.task_id == self.task.request.task_id == task_id
                    and self.task.request.repo_url == self.target.repo_url
                    and self.task.request.issue_url == self.target.issue_url
                    and self.task.issue.repository_full_name.lower() == self.control.repository
                    and self.task.issue.issue_number == self.control.issue_number,
                    "session_changed")

    def prepare_workspace(self, task_id, repo_url, requested_version):
        self.link.check(task_id)
        require(not self.preparing and not self.closed and self.link.usable_seconds(task_id) > 0
                and (repo_url, requested_version) == (self.target.repo_url, self.target.requested_version),
                "preparation_not_permitted")
        self.ledger.before_prepare(task_id)
        self.preparing = True
        self.link.mark("prepare")
        self.workspace = ws = self.workspaces.prepare_workspace(task_id, repo_url, requested_version)
        self.snapshot = self.workspaces.manifest(task_id)
        require(ws.requested_version == requested_version, "request_changed")
        self.check(task_id)
        self.ledger.pin(ws, self.snapshot)
        self.link.mark("pinned")
        return ws

    def build_test_catalog(self, task_id, issue):
        self.check(task_id)
        require(self.catalog_status == "not_reached" and self.task is None, "catalog_already_bound")
        self.catalog_status = "failed"
        self.control.check_issue(issue)
        require(self.link.usable_seconds(task_id) > 0, "initialization_timeout")
        require(_acknowledged(self.exploration.bind_issue(task_id, issue)), "bind_issue_failed")
        self.bound_issue = True
        if not self.target.allow_tests:
            self.catalog_status = "skipped_unauthorized"
            self.link.mark(self.catalog_status)
            return []
        self.check(task_id)
        require(self.link.usable_seconds(task_id) > 0, "initialization_timeout")
        self.dispatched = True
        self.link.mark("discovery")
        entries = self.catalog.build_test_catalog(task_id, issue)
        self.check(task_id)
        self.ledger.require_released(task_id)
        require(isinstance(entries, list) and all(
            isinstance(e, TestCatalogEntry) and type(e.test_id) is str and e.test_id.strip()
            and type(e.description) is str and e.source in ("repository", "adapter") for e in entries)
            and len({e.test_id for e in entries}) == len(entries), "invalid_catalog")
        entries_view = tuple((e.test_id, e.description, e.source) for e in entries)
        public(entries_view)
        self.entries = entries_view
        if callable(getattr(self.catalog, "lookup", None)):
            from .resources import plan_view
            self.plans = {e.test_id: plan_view(self.catalog.lookup(task_id, e.test_id).plan)
                          for e in entries}
        self.catalog_status = "registered" if entries else "empty"
        self.link.mark(self.catalog_status)
        return entries

    def bind_session(self, task):
        self.link.bind(task)
        require(self.task is None and task.workspace is self.workspace
                and task.status is TaskStatus.READY and self.bound_issue
                and self.entries == tuple((e.test_id, e.description, e.source) for e in task.catalog),
                "session_mismatch")
        self.task = task
        self.check(task.task_id)
        self.link.mark("session_bound")

    def run_tests(self, task_id, test_id, timeout_seconds):
        entered = self.link.clock()
        self.check(task_id)
        row, task = self.current, self.task
        require(self.target.allow_tests and self.control.tests_permitted and row is not None
                and row["test_id"] == test_id and type(test_id) is str
                and test_id in {entry[0] for entry in self.entries}
                and task.status is TaskStatus.RUNNING_TEST
                and task.budget.reserved_test_slots == 1 and not row["environment_entered"]
                and type(timeout_seconds) is int and 1 <= timeout_seconds <= 15, "execution_denied")
        self.link.test_end = min(entered + timeout_seconds,
                                 self.link.deadline - self.link.config.finalization_reserve_seconds)
        row.update(environment_entered=True, timeout_seconds=timeout_seconds,
                   entered_ms=int((entered - self.link.started) * 1000),
                   reserved_at_entry=task.budget.reserved_test_slots)
        try:
            return self._dispatch(task_id, test_id, timeout_seconds, task, row)
        finally:
            self.link.test_end = None

    def _dispatch(self, task_id, test_id, timeout_seconds, task, row):
        try:
            if task.budget.effective_test_timeout() == 0:
                return self._reject(row, "no_time")
            require(_acknowledged(self.exploration.before_test(task_id)), "switch_failed")
            self.ledger.before_test(task_id)
            self.check(task_id)
        except Exception:
            self.blocked = True
            return self._reject(row, "switch_failed")
        row["exploration_released"] = True
        row["window_seconds"] = self.link.work_seconds(task_id)
        seconds = min(timeout_seconds, task.budget.effective_test_timeout(), math.floor(row["window_seconds"]))
        if seconds < 1:
            return self._reject(row, "no_time")
        row.update(dispatched=True, dispatched_seconds=seconds)
        result = self.catalog.run_tests(task_id, test_id, seconds)
        try:
            self.ledger.require_released(task_id)
            row["release_confirmed"] = True
        except Exception:
            self.blocked = True
            row["release_confirmed"] = False
            # The result must still reach A for charging and validation.
        return self._capture(row, result)

    def _reject(self, row, reason):
        from environment.results import result

        row["rejection"] = reason
        return self._capture(row, result(self.snapshot, row["test_id"], "rejected", reason))

    def _capture(self, row, result):
        row["b_result"] = result_view(result, self.link.task_id, row["test_id"], self.control.commit_id)
        if consistent(row["b_result"]) is False:
            self.blocked = True
        return result

    def cleanup_workspace(self, task_id):
        self.link.check(task_id)
        if self.closed:
            return
        self.closed = self.link.closing = True
        start = self.link.cleanup_start = self.link.clock()
        self.link.cleanup_end = min(self.link.deadline, start + 20)
        self.cleanup["allowance_ms"] = max(0, int((self.link.cleanup_end - start) * 1000))
        self.cleanup["attempted"] = True
        self.link.mark("cleanup")
        if not self.preparing:
            return
        try:
            require(_acknowledged(self.exploration.close_task(task_id)), "close_not_confirmed")
            self.cleanup["exploration_closed"] = True
        except BaseException:
            self.cleanup["exploration_closed"] = False
            raise  # Do not remove a potentially mounted checkout.
        try:
            self.ledger.before_cleanup(task_id, self.snapshot)
            self.workspaces.cleanup_workspace(task_id)
            self.cleanup["workspace_closed"] = True
        except BaseException:
            self.cleanup["workspace_closed"] = False
            raise

    def finish(self):
        """Also used when create_task failed before returning any session."""
        try:
            if self.link.active and self.link.started is not None and not self.closed:
                self.cleanup_workspace(self.link.task_id)
        except (Exception, KeyboardInterrupt, asyncio.CancelledError):
            self.cleanup["interrupted"] = True
        try:
            facts = self.ledger.finish(self.link.task_id, self.preparing)
            self.cleanup.update(facts)
        except (Exception, KeyboardInterrupt, asyncio.CancelledError):
            self.cleanup["ledger_checked"] = False
        finally:
            if self.link.cleanup_start is not None:
                try:
                    self.cleanup["elapsed_ms"] = int((self.link.clock() - self.link.cleanup_start) * 1000)
                except Blocked:
                    self.cleanup["interrupted"] = True
            self.cleanup["pending"] = bool(self.cleanup.get("ledger_checked") is not True
                                          or self.cleanup.get("workspace_active")
                                          or self.cleanup.get("pending_locks")
                                          or self.cleanup.get("interrupted")
                                          or self.cleanup["exploration_closed"] is False
                                          or self.cleanup["workspace_closed"] is False
                                          or any(not x["released"] for x in self.cleanup.get("executions", [])))
            self.link.release()


class BoundRuntime(TaskRuntime):
    """A retains admission, settlement, validation and saving. Observe their actual effects."""

    def __init__(self, port: TaskPort, issues):
        super().__init__(port, issues, port.link.config, clock=port.link.clock,
                         task_id_factory=port.link.allocate)

    def run_registered_test(self, task, test_id):
        p = self.environment
        if (not p.target.allow_tests or task is not p.task or task is None
                or p.current is not None or type(test_id) is not str):
            raise TaskExecutionError("Unbound test request")
        try:
            p.check(task.task_id)
            require(p.entries == tuple((e.test_id, e.description, e.source) for e in task.catalog),
                    "catalog_changed")
            public(test_id)
        except Blocked:
            raise TaskExecutionError("Unbound test request") from None
        row = dict(test_id=test_id, request_index=task.budget.model_calls,
                   before=quota(task), environment_entered=False, dispatched=False,
                   exploration_released=None, b_result=None, saved=None, test_result_index=None,
                   runtime_outcome="interrupted")
        p.tests.append(row)
        p.current = row
        try:
            result = super().run_registered_test(task, test_id)
            row["runtime_outcome"] = "returned"
            return result
        except TestResultValidationError:
            row["runtime_outcome"] = "validation_failed"
            raise
        except TaskExecutionError:
            row["runtime_outcome"] = "execution_failed"
            raise
        finally:
            p.current = None
            row["after"] = quota(task)
            index = row["before"]["saved"]
            if len(task.test_results) == index + 1:
                row["test_result_index"] = index
                row["saved"] = result_view(task.test_results[index], task.task_id, test_id,
                                           p.control.commit_id)
            row["charge"] = row["after"]["consumed"] - row["before"]["consumed"]
