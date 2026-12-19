"""Read the existing B ledgers and validated supervisor receipts. Never mount or run code here."""

from __future__ import annotations

import os
import re

from .safety import image_id, natural, object_id, require

# LF bytes of tests/phase2_runtime/fixtures/import_probe.py.txt, at the fixture root.
PROBE_SHA = "fa368aa8010fc4bcbac1b3c6ddc46be6336ec77deb54e627744da08ac05ee888"


def marker_observed(records):
    """Only a complete, source-bound, pre-teardown discovery record is positive proof."""
    for r in records:
        item = r["item"]
        if (r["branch"] == "repository" and item.get("path") == "test_import_probe.py"
                and item.get("sha256") == PROBE_SHA and item.get("stage") == "complete"
                and item.get("status") == "ready" and type(item.get("count")) is int
                and item["count"] == 1
                and item.get("cases") == ["test_import_probe.ImportProbe.test_marker_observed"]):
            return True
    return None


class ApprovedEngine:
    """Restrict B's local engine for this manager, including pre-task image probes."""

    def __init__(self, engine, images):
        self.engine = engine
        self.allowed = frozenset(images)
        self.probed = set()
        self.unresolved = False
        self.roles = []

    @property
    def probe_unknown(self):
        return self.unresolved

    def __getattr__(self, name):
        return getattr(self.engine, name)

    def probe(self, role, image_id, deadline):
        require(image_id in self.allowed, "unapproved_image_probe")
        require(not self.unresolved, "probe_unconfirmed")
        self.unresolved = True
        value = self.engine.probe(role, image_id, deadline)
        require(isinstance(value, dict) and bool(value), "probe_unconfirmed")
        self.unresolved = False
        self.roles.append(dict(role=role, image_id=image_id))
        self.probed.add(image_id)
        return value

    def create(self, execution, repo, modules, deadline):
        require(not self.unresolved and execution["image_id"] in self.allowed & self.probed, "unapproved_image")
        return self.engine.create(execution, repo, modules, deadline)


def plan_view(plan):
    b = plan.binding
    return dict(modules=list(plan.modules), source=plan.relative_path, source_hash=plan.source_hash,
                entry=b.target_module + "." + b.target_function if b else None,
                kind=plan.execution_type, selected=list(plan.selected_case_ids))


def _case_facts(item):
    """Project only closed values from an explicit test-method diagnostic."""
    reason = item.get("reason")
    if type(reason) is not str or "blocked" in item:
        return {}
    match = re.fullmatch(r"test (?:[\w./-]+:[1-9][0-9]* )?([^\r\n]{1,256})", reason)
    if not match:
        return {}
    detail = match[1]
    if item.get("category") == "failures" and "assertion_at" in item:
        page = {"test_first_page": "1&page_size=2", "test_second_page": "2&page_size=3"}.get(
            str(item.get("test")).rsplit(".", 1)[-1])
        if (page and re.fullmatch(r"test check_pagination\.py:[1-9][0-9]* " + re.escape(detail), reason)
                and detail == f"GET https://catalog.test/items?page={page}" + ' -> HTTP 422: {"missing":"limit"}'
                and not {"http_status", "missing", "outcome", "error_type", "actual", "input"} & item.keys()):
            return dict(http_status=422, missing="limit")
        if detail == "HTTP 422 missing limit.":
            return dict(http_status=422, missing="limit")
        if detail == '''A,"B,C" produced three fields. expected ["A","B,C"] actual ["A","\\"B","C\\""]''':
            return dict(input='A,"B,C"', expected=["A", "B,C"], actual=["A", '"B', 'C"'])
    if (item.get("category") == "errors" and "assertion_at" not in item
            and detail == "ModuleNotFoundError: No module named 'sheet_backend_ext' before assertion."):
        return dict(error_type="ModuleNotFoundError", module="sheet_backend_ext",
                    assertion_reached=False)
    return {}


def _project_cases(event, cases, *, omitted=False):
    selected = event["plan"].get("selected")
    if (not selected or event["started"] is not True or event["scope_verified"] is not True
            or (event["diagnostics_truncated"] is not False and not (
                omitted and event["diagnostics_truncated"] is None
                and event.get("attributed") is True and event.get("supervisor_start") is True))
            or event["ran"] != list(selected)
            or type(event["final_cases"]) is not int or event["final_cases"] != len(selected)
            or any(type(i) is not int for i in cases) or list(cases) != list(range(len(selected)))
            or any(row.get("test") != selected[i] or "terminal_at" not in row
                   or "blocked" in row for i, row in cases.items())):
        return
    if omitted:
        if any(row.get("category") not in ("failures", "errors", "passed", "skipped", "partial")
               or (row["category"] == "failures") != ("assertion_at" in row)
               or type(row.get("reason")) is not str for row in cases.values()):
            return
        event["diagnostics_truncated"] = False
    for index, item in cases.items():
        facts = _case_facts(item)
        if facts:
            event["stage"] = "case"
            event["cases"][index].update(facts)


class Receipts:
    """CatalogManager still authorizes the plan, Sandbox still executes and seals it."""

    def __init__(self, sandbox, link, control, *, allow_tests):
        self.sandbox, self.link, self.control = sandbox, link, control
        self.allow_tests = allow_tests is True and control.tests_permitted is True
        self.workspaces, self.images = sandbox.workspaces, sandbox.images
        self.calls = []
        self._discovery_data = None

    def snapshot(self):
        # CatalogManager adds post-prescan/registration status *after* the
        # sandbox returns. Keep these separate from the worker's status.
        if self._discovery_data is not None:
            event, data = self._discovery_data
            event.update(catalog_discovery_status=data.get("discovery_status"),
                         prescan_status=data.get("prescan_status"),
                         discovery_budget_ms=data.get("discovery_budget_ms"),
                         discovery_elapsed_ms=data.get("elapsed_ms"))
        return self.calls

    def execute(self, task_id, operation, image_id, execution_plan, timeout_seconds):
        self.link.check(task_id)
        require(not self.link.closing and self.allow_tests
                and image_id in self.control.images and operation in {"DISCOVER", "RUN_TESTS"},
                "sandbox_not_approved")
        require((operation == "DISCOVER" and self.link.budget is None)
                or (operation == "RUN_TESTS" and self.link.budget is not None
                    and self.link.budget.reserved_test_slots == 1 and self.link.test_end is not None),
                "sandbox_out_of_sequence")
        workspace_id = self.workspaces.manifest(task_id).workspace_id
        timeout_seconds = min(timeout_seconds, self.link.work_seconds(task_id))
        require(timeout_seconds > 0, "dispatch_expired")
        event = dict(operation=operation, image_id=image_id,
                     entered_ms=self.link.elapsed_ms(),
                     request_index=self.link.budget.model_calls if self.link.budget else 0,
                     test_id=execution_plan.group_id if operation == "RUN_TESTS" else None,
                     timeout_seconds=timeout_seconds, returned=False)
        self.calls.append(event)
        receipt = self.sandbox.execute(task_id, operation, image_id, execution_plan, timeout_seconds)
        data = receipt.data
        ident = data.get("execution_id")
        attributed = (object_id(ident) and data.get("task_id") == task_id
                      and data.get("commit_id") == self.control.commit_id
                      and data.get("group_id") == event["test_id"]
                      and data.get("workspace_id") == workspace_id
                      and data.get("image_id") == image_id and data.get("operation") == operation)
        # Never make an unattributed receipt look like a verified start.
        event.update(returned=True, attributed=attributed, execution_id=ident if attributed else None)
        if attributed:
            event.update(task_id=task_id, workspace_id=workspace_id, commit_id=self.control.commit_id)
        if not attributed:
            return receipt
        stamps = data.get("receipt_ms", {})
        event.update(timings_ms=data.get("timings_ms", {}), failure_stage=data.get("failure_stage"), error_code=data.get("error_code"),
                     diagnostics_truncated=data.get("diagnostics_truncated"),
                     started=receipt.started, duration_ms=receipt.duration_ms,
                     done_ms=stamps.get("done"), exit_ms=stamps.get("exit"),
                     status=receipt.status, exit_code=receipt.exit_code,
                     supervisor_start=data.get("start_source") == "supervisor.exec",
                     cleanup_ms=data.get("timings_ms", {}).get("cleanup"),
                     cleanup_budget_ms=data.get("cleanup_budget_ms"),
                     released=data.get("cleanup") == "released")
        if operation == "DISCOVER":
            self._discovery_data = event, data
            event.update(discovery_status=data.get("discovery_status"),
                         marker_seen=marker_observed(data.get("records", [])))
        if operation == "RUN_TESTS":
            cases = data.get("case_results", {})
            event.update(plan=plan_view(execution_plan), ran=list(data.get("ran_case_ids", [])),
                         cases=[{k: item[k] for k in ("test", "category", "assertion_at", "sub_pass",
                                                     "sub_skip") if k in item} for item in cases.values()],
                         scope_verified=data.get("scope_verified") is True,
                         assertions=sum(item.get("category") == "failures"
                                        and "assertion_at" in item for item in cases.values()),
                         confirmed_cases=len(data.get("ran_case_ids", [])),
                         final_cases=data.get("final_ran") if data.get("counts_complete") is True else None)
            _project_cases(event, cases, omitted="diagnostics_truncated" not in data)
            window = data.get("assertion_window")
            if (receipt.started is True and event["assertions"] and type(window) is list
                    and len(window) == 2):
                from math import isfinite
                if all(type(v) in (int, float) and isfinite(v) for v in window) and 0 < window[0] < window[1]:
                    event["assertion_window"] = window.copy()
        return receipt


class Ledger:
    """Read-only observations on the manager's own store. No access to another task's data."""

    def __init__(self, workspaces, control):
        self.workspaces, self.control = workspaces, control
        self.registry = workspaces.registry
        self.workspace_id = self.directory = None
        self.pinned = False

    def before_prepare(self, task_id):
        require(self.registry.get(task_id, timeout=0) is None
                and not self.registry.archived(task_id), "existing_task")

    def pin(self, ws, manifest):
        row = self.registry.get(ws.task_id, timeout=0)
        require(row and row["workspace_status"] == "ready"
                and row["workspace_id"] == manifest.workspace_id
                and row["workspace_path"] == ws.workspace_path
                and row["repo_url"].lower() == "https://github.com/" + self.control.repository
                and row["commit_id"] == manifest.commit_id == ws.commit_id == self.control.commit_id
                and row["requested_version"] == ws.requested_version
                and row["resolved_default_branch"] == ws.resolved_default_branch,
                "checkout_unverified")
        self.workspace_id = manifest.workspace_id
        proof = getattr(self.workspaces, "_verified_trees", {}).get(ws.task_id)
        if isinstance(proof, tuple) and proof[0] is manifest and set(proof[1].blobs) == set(manifest.files):
            from .safety import encode, sha
            self.files_sha256 = sha(encode(sorted(proof[1].blobs.items())))
            self.file_count = len(manifest.files)
        self.directory = self.workspaces.storage.directory(self.workspace_id)
        self.pinned = True

    def before_test(self, task_id):
        self.require_released(task_id)

    def require_released(self, task_id):
        row = self.registry.get(task_id, timeout=0)
        require(self.pinned and row and row["workspace_id"] == self.workspace_id
                and row["workspace_status"] == "ready" and row["commit_id"] == self.control.commit_id
                and not self.registry.pending_execution(row),
                "release_unconfirmed")
        with self.registry.transaction(timeout=0) as db:
            require(not db.execute("SELECT 1 FROM sandbox_executions WHERE create_pending=1 LIMIT 1")
                    .fetchone(), "creation_unconfirmed")

    def before_cleanup(self, task_id, snapshot):
        row = self.registry.get(task_id, timeout=0)
        if row and snapshot is not None:
            require(row["workspace_id"] == snapshot.workspace_id and snapshot.task_id == task_id,
                    "cleanup_identity_changed")

    def finish(self, task_id, preparing):
        with self.registry.transaction(timeout=0) as db:
            active = db.execute("SELECT 1 FROM workspaces WHERE task_id=?", (task_id,)).fetchone()
            history = db.execute(
                "SELECT repo_url,commit_id,preparation_status,cleanup_status FROM workspace_history "
                "WHERE task_id=?",
                (task_id,)).fetchone()
            locks = db.execute("SELECT count(*) FROM pending_cleanup WHERE task_id=?",
                               (task_id,)).fetchone()[0]
            rows = db.execute(
                "SELECT workspace_id,commit_id,execution_id,image_id,operation,group_id,started,container_id,"
                "status,exit_code,phase,create_pending,released_at,cleanup_error FROM sandbox_executions "
                "WHERE task_id=? ORDER BY registered_at,execution_id", (task_id,)).fetchall()
        executions = []
        for r in rows:
            require(self.pinned and r["workspace_id"] == self.workspace_id
                    and r["commit_id"] == self.control.commit_id and object_id(r["execution_id"])
                    and image_id(r["image_id"]) and r["image_id"] in self.control.images,
                    "ledger_mismatch")
            executions.append(dict(task_id=task_id, workspace_id=r["workspace_id"], commit_id=r["commit_id"],
                                   create_pending=bool(r["create_pending"]), phase=r["phase"], execution_id=r["execution_id"], image_id=r["image_id"],
                                   operation=r["operation"], test_id=r["group_id"],
                                   container_recorded=bool(r["container_id"]),
                                   started=None if r["started"] is None else bool(r["started"]),
                                   status=r["status"], exit_code=r["exit_code"],
                                   released=bool(r["released_at"] and r["phase"] == "finished"
                                                 and not r["cleanup_error"] and not r["create_pending"])))
        archived = bool(history and history["cleanup_status"] == "cleaned"
                        and history["repo_url"].lower() == "https://github.com/" + self.control.repository
                        and (not self.pinned or (history["commit_id"] == self.control.commit_id
                             and history["preparation_status"] == "succeeded")))
        removed = not os.path.lexists(self.directory) if self.directory is not None else None
        return dict(ledger_checked=True, workspace_active=bool(active), archived=archived,
                    workspace_removed=removed, pending_locks=locks, executions=executions,
                    prepare_attempted=preparing, pinned=self.pinned)


def cleanup_outcome(c):
    """Unobserved and interrupted cleanup are never positive release evidence."""
    if c.get("ledger_checked") is not True:
        return None
    if (any(c.get(k) is True for k in ("workspace_active", "sdk_pending", "pending", "interrupted"))
            or c.get("pending_locks") or any(e["released"] is False for e in c["executions"])):
        return False
    if (not all(c.get(k) is False for k in ("workspace_active", "sdk_pending", "pending"))
            or not natural(c.get("pending_locks")) or type(c["executions"]) is not list
            or any(e.get("released") is not True for e in c["executions"])
            or type(c.get("prepare_attempted")) is not bool or type(c.get("pinned")) is not bool):
        return None
    if c["prepare_attempted"] is False:
        return not c["executions"] and c["archived"] is False and c["pinned"] is False
    if c.get("exploration_closed") is not True or c.get("workspace_closed") is not True:
        return False
    if c.get("archived") is not True:
        return None
    if c["pinned"]:
        return c["workspace_removed"] is True
    return True  # Verified archived rollback before a usable manifest existed.
