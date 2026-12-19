"""One controlled task, the unmodified A loop and one append-only B record."""

from __future__ import annotations

import asyncio
from datetime import datetime, UTC
import os
from pathlib import Path
import uuid

from agent.github import GitHubIssueClient, GitHubIssueError
from agent.investigation import investigate
from agent.loop import State, StopReason
from agent.report import ReportError
from agent.runtime import TaskInitializationError
from shared import TaskStatus

from . import SCHEMA_VERSION
from .admission import (Target, authorization, check_origins, controlled_directories,
                        dependency_files, preflight)
from .explorer import ObservedExploration
from .lifecycle import BoundRuntime, BudgetLink, TaskPort
from .observer import ObservedModel, SDKBoundary, totals
from .reports import render
from .resources import ApprovedEngine, Ledger, Receipts
from .safety import Blocked, decode, encode, excerpt, object_id, public, put, read, require, sha
from .trace import audit_snapshot, correlate
from .verification import assess, limits


class CheckedIssue:
    def __init__(self, client, control):
        self.client, self.control = client, control
        self.verified = False
        self.status_code = None

    def fetch_issue(self, issue_url, *, timeout):
        try:
            issue = self.client.fetch_issue(issue_url, timeout=timeout)
        except GitHubIssueError as exc:
            self.status_code = exc.status_code
            raise
        self.control.check_issue(issue)
        self.issue_object_sha256 = sha(encode(dict(title=issue.title, body=issue.body)))
        self.verified = True
        return issue


def _services(target, control, link, data_dir):
    # Only after validation and a specific grant. No PR5 driver or SDK demo.
    try:
        from environment.exploration import RepositoryExploration
    except ImportError:
        raise Blocked("pr6_unavailable") from None
    from environment import WorkspaceConfig, WorkspaceManager
    from environment.sandbox import Sandbox

    check_origins()
    require(not any(data_dir.iterdir()), "dedicated_empty_data_required")
    workspaces = WorkspaceManager(WorkspaceConfig(data_dir=data_dir),
                                  usable_seconds=link.work_seconds,
                                  remaining_seconds=link.cleanup_seconds, clock=link.clock)
    require(not workspaces.registry.current(timeout=0), "workspace_recovery_pending")
    with workspaces.registry.transaction(timeout=0) as db:
        require(not db.execute("SELECT 1 FROM pending_cleanup LIMIT 1").fetchone()
                and not db.execute("SELECT 1 FROM sandbox_executions WHERE released_at IS NULL "
                                   "OR create_pending=1 LIMIT 1").fetchone(), "recovery_pending")
    # Restrict the newly created manager only. No class or global mutation.
    engine = ApprovedEngine(workspaces.executions.engine, control.images)
    workspaces.executions.engine = engine
    if target.allow_tests:
        sandbox = Sandbox(workspaces)
    else:
        sandbox, exploration = RepositoryExploration._with_approved_sandbox(workspaces)
    require(sandbox.workspaces is workspaces and workspaces.executions.engine is engine
            and not engine.probe_unknown, "reader_images_unverified")
    available = {img.image_id for img in sandbox.images.values() if img.available}
    require(available and available == set(control.images) == engine.allowed == engine.probed, "trusted_images_mismatch")
    if not target.allow_tests:
        require(sandbox.images.get("general") and sandbox.images["general"].available
                and sandbox.images["general"].image_id in engine.probed, "general_required")
    receipts = Receipts(sandbox, link, control, allow_tests=target.allow_tests)
    catalog = None
    if target.allow_tests:
        from environment import CatalogManager

        catalog = CatalogManager(workspaces, sandbox=receipts)
        exploration = RepositoryExploration(workspaces)
    require(all(callable(getattr(exploration, name, None)) for name in (
        "bind_issue", "before_test", "close_task", "list_repository_files", "search_code", "read_file")),
        "pr6_incompatible")
    roles = set(sandbox.images) if target.allow_tests else {"general"}
    require(workspaces.catalog is catalog and workspaces.exploration is exploration
            and exploration.workspaces is workspaces and not engine.probe_unknown
            and set(exploration._images) == roles
            and all(exploration._images[role] is sandbox.images[role]
                    and sandbox.images[role].role == role for role in roles),
            "reader_images_unverified")
    port = TaskPort(target, control, link, workspaces, catalog, exploration, Ledger(workspaces, control))
    port.probes = engine.roles
    return port, receipts


def _terminal(task, result, failed):
    if not task or task.status is not TaskStatus.READY:
        return
    if task.budget.is_expired():
        task.status = TaskStatus.TIMED_OUT
    elif (failed or not result or result.loop.state == State.FAILED
          or result.loop.reason == StopReason.TASK_CANCELLED):
        task.status = TaskStatus.FAILED
    else:
        task.status = TaskStatus.COMPLETED


def _save(directory, run, audit, evidence, rendered):
    try:
        public([run, audit, evidence])
        require(len(encode(audit)) <= 2_000_000 and len(encode(evidence)) <= 2_000_000,
                "record_too_large")
        for value in rendered.values():
            public(value.decode())
            require(len(value) <= 2_000_000, "record_too_large")
    except Blocked:
        # Fail closed before any final file. Preserve counters and resource facts.
        def isolate(value):
            if isinstance(value, dict):
                return {k: isolate(v) for k, v in value.items() if excerpt(k) == k and excerpt(k + "=") == k + "="}
            if isinstance(value, (tuple, list)):
                return [isolate(v) for v in value]
            if isinstance(value, str):
                return excerpt(value)
            return value

        run, audit = isolate(run), isolate(audit)
        audit.update(report_validated=None, trace_recovered=False, projection_withheld=True)
        if len(encode(audit)) > 2_000_000:
            audit.update(actions=[], reads=[], tests=[], sandbox=[], plans={})
            audit["catalog"]["entries"] = []
            for row in audit["requests"]:
                for key in ("catalog_ids", "evidence_ids", "history_ids", "hypothesis_updates"):
                    row.pop(key, None)
        run["failure_stage"] = run.get("failure_stage") or "projection_withheld"
        evidence, rendered = [], {}
    files = dict(rendered)
    report = decode(files["report.json"]) if files else None
    markdown = files["report.md"].decode() if files else None
    receipt = assess(run, audit, evidence, report, markdown)
    public([run, audit, evidence, receipt, report, markdown])
    files.update({"run.json": encode(run), "audit.json": encode(audit),
                  "evidence.jsonl": b"".join(encode(e) for e in evidence)})
    for name, data in files.items():
        put(directory, name, data)
    receipt["files"] = {name: sha(data) for name, data in files.items()}
    receipt["files"]["started.json"] = sha(read(directory / "started.json"))
    put(directory, "verification.json", encode(receipt))  # Last write marks a sealed record.
    return receipt


def _record(directory, start, target, control, versions, link, task, issues, port,
            calls, reads, receipts, result, report, rendered, failure, report_validated):
    loop = result.loop if result else None
    tests = port.tests if port else []
    audit = audit_snapshot(calls, reads, tests, receipts)
    cleanup = port.cleanup if port else {"ledger_checked": None, "executions": []}
    cleanup["sdk_pending"] = any(c["sdk_pending"] for c in audit["requests"])
    if cleanup["sdk_pending"] or cleanup.get("pending"):
        failure = failure or "cleanup_pending"
    calls_snapshot = audit["requests"]
    executed = cleanup.get("executions", [])
    images = set(e["image_id"] for e in executed)
    versions.update(image_id=next(iter(images)) if len(images) == 1 else None, model=control.model,
                    image_ids=sorted(images), verified_images=sorted(control.images) if port else None)
    confirmed = any(c["sdk_entered"] and c["sdk_ok"] and c["response"] == "returned" for c in calls_snapshot)
    identity = {k: start[k] for k in ("schema_version", "run_id", "task_id", "issue_number")}
    pinned = bool(port and port.ledger.pinned)
    identity.update(repository=task.issue.repository_full_name if task else control.repository,
                    commit_id=port.snapshot.commit_id if pinned else None)
    u = dict(model_calls=task.budget.model_calls if task else None,
             tool_calls=loop.tool_calls if loop else None,
             steps=len(loop.turns) if loop else None,
             test_runs=task.budget.consumed_test_runs if task else None,
             elapsed_ms=link.final_elapsed(), **totals(calls_snapshot))
    u["estimated_input_bytes"] = sum(c["estimated_input"] for c in calls) if calls and all(
        "estimated_input" in c for c in calls) else None
    u["sdk_calls"] = sum(c["sdk_calls"] for c in calls_snapshot) if calls_snapshot and all(
        c["sdk_calls"] is not None for c in calls_snapshot) else None
    u["elapsed_scope"] = "task_acceptance_through_cleanup"
    run = dict(**identity, requested_version=target.requested_version.lower()
               if target.requested_version else None, approved_commit=control.commit_id,
               allow_tests=target.allow_tests, model_real=True if confirmed else (None if calls else False),
               environment_real=pinned, issue_source="controlled_public_github",
               issue_sha256=control.issue_sha256, versions=versions, budget=limits(), usage=u,
               catalog_status=port.catalog_status if port else "not_reached",
               external_investigation=False, status=loop.state.value if loop else "failed",
               stop_reason=loop.reason.value if loop else failure or "not_started",
               failure_stage=failure, task_status=task.status.value if task else None,
               accepted_at=task.created_at.isoformat() if task else None)
    run.update(started_at=getattr(link, "started_at", None), finished_at=datetime.now(UTC).isoformat(),
               workspace_id=port.ledger.workspace_id if pinned else None,
               clock_id=getattr(link, "clock_id", None) if link.budget is not None else None,
               context_id=getattr(port, "context_id", None), loop_elapsed_ms=loop.elapsed_ms if loop else None,
               files_sha256=getattr(port.ledger, "files_sha256", None) if pinned else None,
               model_settings_sha256=sha(encode([versions["provider"], control.model, limits()["runtime"]])))
    audit.update(target=dict(repo_url=target.repo_url, issue_url=target.issue_url,
                             requested_version=target.requested_version, allow_tests=target.allow_tests),
                 issue_object_sha256=getattr(issues, "issue_object_sha256", None),
                 probes=getattr(port, "probes", []), plans=getattr(port, "plans", {}),
                 clock_error=link.clock_error, terminal_status=run["task_status"],
                 sdk_returns=sum(c["sdk_returned"] is True for c in calls_snapshot),
                 adapter_returns=sum(c["response"] == "returned" for c in calls))
    run["input_sha256"] = sha(encode([audit["target"], audit["issue_object_sha256"],
                                      run["commit_id"]])) if pinned and issues and issues.verified else None
    audit.update(identity, cleanup=cleanup, report_validated=report_validated,
                 approval=control.scope(),
                 trace_recovered=False, issue_verified=bool(issues and issues.verified),
                 github_error_status=issues.status_code if issues else None,
                 clock_bound=link.budget is not None, budget_queries=link.queries,
                 b_budget_queries=link.b_queries, timing=link.timeline,
                 budget_released=not link.active,
                 reserved_slots=task.budget.reserved_test_slots if task else None,
                 saved_count=len(task.test_results) if task else 0,
                 catalog=dict(status=port.catalog_status if port else "not_reached",
                              dispatched=bool(port and port.dispatched),
                              entries=[dict(test_id=i, description=d, source=s) for i, d, s in port.entries]
                              if port else []))
    observed = port.snapshot if port else None
    audit["checkout"] = dict(
        workspace_id=run["workspace_id"], files_sha256=run["files_sha256"],
        file_count=getattr(port.ledger, "file_count", None) if pinned else None,
        pinned=pinned, observed_commit=observed.commit_id if observed and observed.task_id == link.task_id
        and object_id(observed.commit_id, 40) else None,
        requested_head=target.requested_version is None,
        default_branch=excerpt(port.workspace.resolved_default_branch, 120) if pinned else None,
    )
    rows = []
    if loop:
        try:
            rows = correlate(start["run_id"], task, result, calls, reads, audit, report)
            audit["trace_recovered"] = True
        except Exception:
            run["failure_stage"] = run["failure_stage"] or "evidence_correlation"
    audit["retry_events"] = [c["request_index"] for c in calls_snapshot
                             if c.get("turn_action") == "model"
                             and c.get("turn_outcome") in {"ModelTimeout", "ModelRateLimited"}]
    return _save(directory, run, audit, rows, rendered)


def _configured(settings, provider="cortensor_portal"):
    require(settings.get("DEEPSEEK_API_KEY" if provider == "deepseek" else "CORTENSOR_API_KEY", "").strip(), "provider_not_configured")


async def run(target: Target, *, control_file: Path, baseline: Path, pr6_manifest: Path,
              pr7_manifest: Path, output: Path, data_dir: Path):
    """Execute a single pre-approved controlled target. No automatic retries here."""
    control = authorization(control_file)
    control.check(target)
    local = preflight(baseline, pr6_manifest, pr7_manifest, control)
    if local["gaps"]:
        raise Blocked(local["gaps"][0])
    output, data_dir = controlled_directories(output, data_dir, control_file)
    _configured(os.environ, control.provider)
    local["versions"]["provider"] = control.provider
    run_id, task_id = uuid.uuid4().hex, uuid.uuid4().hex
    directory = output / run_id
    directory.mkdir(mode=0o700, exist_ok=False)
    start = dict(schema_version=SCHEMA_VERSION, run_id=run_id, task_id=task_id,
                 allow_tests=target.allow_tests, issue_number=control.issue_number,
                 approved_commit=control.commit_id)
    put(directory, "started.json", encode(start))
    link = BudgetLink(task_id)
    link.started_at = datetime.now(UTC).isoformat()
    link.clock_id = uuid.uuid4().hex
    issues = port = receipts = explorer = model = task = result = report = None
    failure = report_validated = None
    rendered = {}
    stage = "load_services"
    try:
        import httpx
        from agent.openminion_adapter import OpenMinionAdapter
        from openminion.modules.llm.runtime.client import LLMClient

        require(dependency_files(loaded=True) == local["versions"]["dependency_sha256"],
                "dependency_changed")
        require(LLMClient.__module__ == "openminion.modules.llm.runtime.client", "sdk_class_mismatch")
        stage = "environment_setup"
        port, receipts = _services(target, control, link, data_dir)
        explorer = ObservedExploration(port)
        check_origins()
        with httpx.Client(trust_env=False) as client:
            issues = CheckedIssue(GitHubIssueClient(client), control)
            runtime = BoundRuntime(port, issues)
            stage = "create_task"
            task = runtime.create_task(target.repo_url, target.issue_url, target.requested_version)
            port.bind_session(task)
            stage = "investigation"
            with SDKBoundary(LLMClient.call_sync) as sdk:
                model = ObservedModel(OpenMinionAdapter(control.model, provider=control.provider, observe_sdk=sdk.observe_input), sdk, port)
                def observe(ctx):
                    from uuid import uuid4
                    require(not hasattr(port, "observed_context"), "duplicate_context")
                    port.observed_context = ctx
                    port.context_id = uuid4().hex
                result = await investigate(task, runtime, explorer, model, allow_tests=target.allow_tests,
                                           on_context=observe)
            stage = "report"
            link.mark(stage)
            report_validated = False
            report, rendered = render(task, result)
            report_validated = True
    except TaskInitializationError as exc:
        task = exc.session
        if task is not None:
            try:
                link.bind(task)
            except Blocked:
                pass  # No inferred budget binding for an inconsistent session.
        failure = "initialization_" + exc.stage
        if isinstance(exc.__cause__, Blocked):
            failure = str(exc.__cause__)
    except (KeyboardInterrupt, asyncio.CancelledError):
        failure = "task_cancelled"
    except ReportError:
        failure = "report_invalid"
    except Blocked as exc:
        failure = str(exc)
    except Exception:
        failure = stage
    finally:
        try:
            _terminal(task, result, failure)
        except Blocked:
            failure = "clock_unavailable"
        finally:
            if port:
                try:
                    port.finish()
                except Exception:
                    port.cleanup.update(interrupted=True, pending=True)
                    failure = failure or "cleanup_interrupted"
            else:
                link.release()
    return _record(directory, start, target, control, local["versions"], link, task, issues, port,
                   model.calls if model else [], explorer.calls if explorer else [],
                   receipts.snapshot() if receipts else [], result, report, rendered,
                   failure, report_validated)
