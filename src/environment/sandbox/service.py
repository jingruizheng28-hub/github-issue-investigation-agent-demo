"""One operation, one PR1 use lease, at most one container and one start request."""
import hashlib
import sqlite3
from contextlib import ExitStack

from shared.config import DEFAULTS

from ..diagnostics import Failure
from ..registry import now
from .attempt import current, remaining
from .docker import DockerEngine
from .images import check_images
from .model import DISCOVER, Deadline, ExecutionPlan, Fault, SandboxResult, check_modules, validate
from .protocol import Transcript


class Sandbox:
    def __init__(self, workspaces):
        self.workspaces = workspaces
        self.images = check_images(workspaces.executions.engine)

    def execute(self, task_id: str, operation: str, image_id: str, execution_plan: ExecutionPlan,
                timeout_seconds: float) -> SandboxResult:
        request = _Request(self.workspaces, self.images)
        return request.execute(task_id, operation, image_id, execution_plan, timeout_seconds)


class _Request:
    def __init__(self, workspaces, images):
        self.workspaces = workspaces
        self.ledger = workspaces.executions
        self.clock = self.ledger.clock
        self.entered = self.since = self.clock()
        self.engine = self.ledger.engine
        self.images = images
        self.stage = "validate"
        self.timings = {}
        self.data = dict(container_created=False, timings_ms=self.timings)
        self.execution = None
        self.call = current.get()

    def _stage(self, stage, at=None):
        stamp = self.clock() if at is None else at
        self.timings[self.stage] = max(0, round((stamp - self.since) * 1000))
        self.stage, self.since = stage, stamp

    def _image(self, image_id, deadline):
        match = next((i for i in self.images.values() if i.image_id == image_id), None)
        if match is None:
            codes = {image.error_code for image in self.images.values()}
            if codes == {"ENGINE_OFFLINE"}:
                raise Fault("ENGINE_OFFLINE", "Local Linux engine unavailable")
            if "IMAGE_MISSING" in codes:
                raise Fault("IMAGE_MISSING", "Prebuilt image unavailable")
            raise Fault("INVALID_IMAGE", "Image not registered at startup", rejected=True)
        if not match.available:
            raise Fault(match.error_code, "Image did not pass the offline startup probe")
        if type(self.engine) is DockerEngine:
            engine_id, metadata = self.engine.preflight(image_id, deadline)
        else:
            engine_id = self.engine.identity(deadline)
            metadata = self.engine.image(image_id, deadline)
        if metadata["Id"] != image_id:
            raise Fault("IMAGE_MISMATCH", "Pinned image unavailable")
        return engine_id

    def execute(self, task_id, operation, image_id, plan, seconds):
        self.report = Transcript(operation, started=False, on_start=self._confirm_start)
        self.status = "error"
        with ExitStack() as context:
            try:
                effective = validate(task_id, operation, image_id, plan, seconds)
                cutoff = self.entered + effective
                if self.call:
                    self.call.claim(task_id, operation, image_id, plan)
                    cutoff = min(cutoff, self.call.end)
                end = Deadline(cutoff, self.clock)
                startup = Deadline(min(end.end, self.entered + DEFAULTS.sandbox.startup_timeout_seconds),
                                   self.clock)
                self.data.update(operation=operation, modules=list(plan.modules), group_id=plan.group_id,
                                 timeout_seconds=effective, requested_seconds=seconds)

                def tighten():
                    nonlocal startup, end
                    if not plan.scoped:
                        return
                    now_at_query = self.clock()
                    left = remaining(self.workspaces._usable, task_id, max(0, end.end - now_at_query))
                    end = Deadline(min(end.end, now_at_query + left), self.clock)
                    startup = Deadline(min(startup.end, end.end), self.clock)
                    if end.end <= self.clock():
                        raise Fault("NO_TIME", "No execution budget before launch", rejected=True)
                    return startup, end

                tighten()
                self._stage("workspace")
                repo = context.enter_context(self.workspaces.use_workspace(task_id))
                self._authorize(task_id, operation, image_id, plan)
                try:
                    check_modules(repo, plan)
                except (OSError, Failure, ValueError):
                    raise Fault("INVALID_PLAN", "Missing or unsafe module source", rejected=True)
                try:
                    workspace = self._mount(task_id, repo, startup, plan.relative_path)
                except (OSError, Failure):
                    raise Fault("INVALID_MOUNT", "Unsafe workspace mount", rejected=True)
                tighten()
                self._stage("image")
                engine_id = self._image(image_id, startup)
                tighten()
                self._stage("register")
                self.execution = self.ledger.register(workspace, operation, image_id, plan.group_id,
                                                      engine_id, startup)
                self.data.update({k: self.execution[k] for k in (
                    "task_id", "workspace_id", "commit_id", "image_id", "execution_id"
                )})
                if self.call:
                    self.call.execution_id = self.execution["execution_id"]
                tighten()
                self._run(repo, workspace, plan, startup, end, tighten)
                self.status = "completed"
            except Exception as exc:
                self._failure(exc)
            finally:
                if self.call:
                    self.call.started = self.report.started
                self._stage("cleanup")
                if self.execution is not None:
                    self._finish()
        output = self.report.output.value()
        self._stage("return")
        self.data.update(self.report.facts)
        if self.report.events:
            self.data.update(self.report.events.summary(self.status))
        elif operation == DISCOVER:
            self.data["discovery_status"] = "completed" if self.status == "completed" else "failed"
        if operation == "RUN_TESTS" and self.report.started is True and any(
                row.get("category") == "failures" and "assertion_at" in row
                for row in self.data.get("case_results", {}).values()):
            from math import isfinite
            window = [self.report.started_at, self.report.deadline]
            if all(type(v) in (int, float) and isfinite(v) for v in window) and 0 < window[0] < window[1]:
                self.data["assertion_window"] = window
        result = SandboxResult(self.status, self.report.started, self.report.exit_code,
                               self.data, output, max(0, round((self.clock() - self.entered) * 1000)))
        if self.report.scope:
            self.data.update(scope_mismatch=self.report.scope.mismatch,
                             final_received=self.report.final_at is not None,
                             exit_received=self.report.exited_at is not None)
        if self.call:
            self.call.seal(result)
        return result

    def _authorize(self, task_id, operation, image_id, plan):
        catalog = getattr(self.workspaces, "catalog", None)
        if catalog is None:
            if not plan.scoped:
                return
        elif catalog.authorize(task_id, operation, image_id, plan):
            return
        raise Fault("INVALID_PLAN", "No live registration for this task and operation", rejected=True)

    def _mount(self, task_id, repo, startup, entry=None):
        manager = self.workspaces
        options = {}
        if hasattr(manager, "manifest") or hasattr(manager, "_verified_trees"):
            from ..exploration.scope import Fault as ScopeFault, verify_paths, verify_workspace
            proof = getattr(manager, "_verified_trees", {}).get(task_id)
            if not proof or proof[0].task_id != task_id or proof[1] is None:
                raise Fault("INVALID_MOUNT", "Missing checkout proof", rejected=True)
            snapshot, tree = proof
            _, verified = verify_workspace(manager, snapshot, tree, snapshot.commit_id)
            if verified != repo:
                raise Fault("INVALID_MOUNT", "Checkout changed", rejected=True)
            if entry:
                try:
                    verify_paths(repo, tree, (entry,), startup)
                except ScopeFault as exc:
                    if exc.code != "INTEGRITY":
                        raise
                    raise Fault("SOURCE_CHANGED", "Unverified module source", rejected=True) from exc
            options["tree"] = tree
        return manager.storage.check_mount(task_id, repo, startup.remaining, **options)

    def _run(self, repo, workspace, plan, startup, end, tighten):
        self._stage("create")
        startup.check()
        self.data["container_created"] = None
        args = self.report.arguments(plan, self.execution["execution_id"])
        cid = self.engine.create(self.execution, repo, args, startup)
        self.data.update(container_id=cid, container_created=True)
        self.execution = self.ledger.update(self.execution, container_id=cid, phase="created",
                                             create_pending=False)
        self.engine.verify_created(self.execution, repo, args, startup)
        self._authorize(self.execution["task_id"], self.execution["operation"], self.execution["image_id"], plan)
        try:
            self.workspaces.storage.check(workspace, require_repo=True)
        except (Failure, OSError):
            raise Fault("INVALID_MOUNT", "Workspace identity changed before start")
        if plan.relative_path:
            try:
                check_modules(repo, plan)
                digest = hashlib.sha256()
                with (repo / plan.relative_path).open("rb") as stream:
                    while block := stream.read(65536):
                        startup.check()
                        digest.update(block)
                if digest.hexdigest() != plan.source_hash:
                    raise ValueError
            except (Failure, ValueError, OSError):
                raise Fault("SOURCE_CHANGED", "Unverified module source", rejected=True)
        if hasattr(self.workspaces, "manifest") or hasattr(self.workspaces, "_verified_trees"):
            try:
                self._mount(self.execution["task_id"], repo, startup)
            except (Failure, OSError):
                raise Fault("INVALID_MOUNT", "Checkout changed before start")
        self._stage("start")
        startup.check()
        self.execution = self.ledger.update(self.execution, phase="starting", started=None)
        try:
            startup.check()
            if plan.scoped:
                startup, end = tighten()
                self._authorize(self.execution["task_id"], self.execution["operation"],
                                self.execution["image_id"], plan)
                startup.check()
            self.report.deadline = end.end
            if self.call:
                self.call.started = None
            self.engine.start(cid, self.report, startup, end)
        finally:
            if self.report.started is True:
                self._stage("run", self.report.started_at)
                self.data["receipt_ms"] = {
                    key: round(1000 * (stamp - self.entered), 3) if stamp is not None else None
                    for key, stamp in (("done", self.report.final_at), ("exit", self.report.exited_at))
                }
                if self.report.exited_at is not None:
                    self._stage("client_teardown", self.report.exited_at)
                    self._stage("verify")
            elif self.report.started is None:
                self._verify_start(startup)
        if self.report.started is None:
            raise Fault("STARTUP_STATE_UNKNOWN", "Worker start could not be confirmed")
        if self.report.started is False:
            raise Fault("START_FAILED", "Worker did not start")
        # A complete, timely receipt still needs full protocol validation.
        # CLI teardown and the separate cleanup budget cannot extend worker time.
        if self.report.exited_at is None or self.report.final_at is None:
            end.check()
        self.report.verify()
        if plan.relative_path and self.report.facts.get("scope_verified") is not True:
            raise Fault("SCOPE_CHANGED", "Missing execution scope evidence")

    def _confirm_start(self):
        # Record positive proof before running a potentially long test group.
        # A failed non-blocking update cannot negate proof; _finish retries it.
        try:
            self.execution = self.ledger.update(self.execution, phase="running", started=True,
                                                 verification="supervisor.exec")
        except (Fault, sqlite3.Error):
            self.data["record_warning"] = "Initial start evidence write unconfirmed"

    def _verify_start(self, deadline):
        # Only affirmative failure evidence can turn unknown into False. An
        # absent container, a running supervisor or a silent log proves neither.
        self.data["verification"] = "no_time"
        try:
            deadline.check()
            self.data["verification"] = "inspect_inconclusive"
            info = self.engine.locate(self.execution, deadline)
            deadline.check()
            state = info["State"] if info else {}
            if (state.get("Status") == "created" and state.get("Error")
                    and state.get("StartedAt", "").startswith("0001-01-01")):
                self.report.started = False
                self.data["verification"] = "engine_refused_start"
        except Exception:
            self.data["verification"] = "inspect_unavailable"

    def _failure(self, exc):
        if self.report.started is None:
            exc = Fault("STARTUP_STATE_UNKNOWN", "Worker start could not be confirmed")
        elif self.data.get("verification") == "engine_refused_start":
            exc = Fault("START_FAILED", "Engine confirmed the worker did not start")
        elif isinstance(exc, sqlite3.Error) or isinstance(exc.__cause__, sqlite3.Error):
            exc = Fault("DATABASE_ERROR", "Execution registration unavailable")
        elif self.stage == "workspace" and not isinstance(exc, Fault):
            exc = Fault("INVALID_TASK", "Workspace not available", rejected=True)
        elif self.stage == "create" and not isinstance(exc, Fault):
            exc = Fault("CREATE_UNKNOWN", "Container creation or verification interrupted")
        elif not isinstance(exc, Fault):
            exc = Fault("SANDBOX_ERROR", "Sandbox operation interrupted")
        if exc.rejected:
            self.status = "rejected"
            if self.data["container_created"] is not True:
                self.data["container_created"] = False
        elif exc.code == "TIME_LIMIT" and self.report.started is True:
            self.status = "timed_out"
        self.data.update(error_code=exc.code, stage=self.stage, message=str(exc))

    def _finish(self):
        terminal = dict(
            phase="finished", finished_at=now(), status=self.status,
            started=self.report.started, exit_code=self.report.exit_code,
            error_code=self.data.get("error_code"), failure_stage=self.data.get("stage"),
            verification=self.data.get("verification") or self.report.facts.get("start_source"),
            create_pending=self.data["container_created"] is None,
            container_id=self.data.get("container_id"),
        )
        try:
            self.execution = self.ledger.update(self.execution, **terminal)
        except Exception:
            # Still kill/remove an owned container when the result write failed.
            self.ledger.defer(self.execution, terminal)
            self.data["record_warning"] = "Initial execution result write unconfirmed"
        warning = self.ledger.release(self.execution, data=self.data, start=self.since)
        if warning:
            self.data.update(cleanup="pending", cleanup_warning=warning)
        else:
            self.data["cleanup"] = "released"
