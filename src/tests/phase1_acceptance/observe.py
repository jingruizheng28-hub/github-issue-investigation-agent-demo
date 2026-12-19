"""Observe owned service instances in one serial driver, without replacing A validation."""
from contextlib import contextmanager, ExitStack
from itertools import count
import math
from pathlib import Path
import re
import sys
from time import monotonic
from unittest.mock import patch

from agent import TaskRuntime, TaskSession
from environment.checkout import Checkout, parse_head
from shared import ExecutionStatus, TestOutcome, TestResult

from .samples import FILES, MARK, METHODS, digest


class Halt(RuntimeError):
    """A sticky stop, including inside unittest and initialization rollback."""


def token(text):
    # Known vocabulary only. Do not copy arbitrary repository text or exceptions.
    if not isinstance(text, str):
        return None
    if (text in METHODS or re.fullmatch(
            r"(?:[a-f0-9]{32,64}|sha256:[a-f0-9]{64}|pagination_repro|repo_\d+|"
            r"adapter_(?:csv|pagination)(?:_\d+)?|unregistered_step4b_probe|unknown_pr5|"
            r"test_(?:stable|zero|after_error|after_timeout|volume|timeout|upstream|error)"
            r"(?:\.py|\.Probe\.test_(?:ok|zero|wait|exit|a|b|long|volume))|"
            r"check_pagination\.py|catalog_(?:service|client)\.py|empty\.py)", text)):
        return text
    return "hash-" + digest(text)[:16]


def primitive(value):
    if value is None or type(value) in (int, bool):
        return value
    return "invalid"


def quota(t):
    b = t.budget
    return dict(consumed=b.consumed_test_runs, reserved=b.reserved_test_slots,
                available=b.available_test_slots, remaining=b.remaining_seconds(),
                saved=len(t.test_results), state=t.status.value)


def result_view(r):
    if not isinstance(r, TestResult):
        return None
    status, outcome = r.execution_status, r.test_outcome
    texts = (r.summary, r.stdout, r.stderr)
    reason = r.rejection_reason
    return dict(task_id=token(r.task_id), test_id=token(r.test_id), commit_id=token(r.commit_id),
                execution_status=status.value if isinstance(status, ExecutionStatus) else None,
                test_outcome=outcome.value if isinstance(outcome, TestOutcome) else None,
                started=primitive(r.started), tests_run=primitive(r.tests_run), exit_code=primitive(r.exit_code),
                duration_ms=primitive(r.duration_ms), truncated=primitive(r.truncated), lengths=list(map(len, texts)),
                summary_sha256=digest(r.summary), reason=reason if reason in (
                    "Unknown test ID", "No usable test time", "No test slot available") else bool(reason),
                marker_leak=any(MARK in s for s in (*texts, reason or "")),
                important="important difference" in r.summary or "13 != 17" in r.summary,
                mentions_422=any("422" in s and "limit" in s for s in texts))


def signals(text):
    """Extract only specific diagnostic observations, never classify from stdout."""
    return dict(http_422="422" in text and "limit" in text and "missing" in text,
                page_two="page=2" in text and "page_size=3" in text,
                wrong="[1, 2, 3]" in text and "[4, 5, 6]" in text,
                difference="first difference" in text or "13 != 17" in text)


def project_cases(data, plan, started, cutoff):
    """Attribute only PR4's ordered records. Never promote detail previews or stdout."""
    raw = data.get("case_results")
    if raw is None:
        return dict(case_evidence=False, cases=[], failures_detail=[])
    if (type(raw) is not dict or data.get("scope_mismatch") or data.get("runner_error") == "SCOPE_CHANGED"
            or data.get("plan_digest") != digest(plan.payload()) or data.get("start_source") != "supervisor.exec"
            or started is None or cutoff is None or not started < cutoff):
        raise Halt("执行计划、开始时刻或用例来源不符")
    selected = plan.selected_case_ids
    categories = {"running", "passed", "failures", "errors", "skipped", "fixtures_skipped",
                  "expected_failures", "unexpected_successes", "partial"}
    rows, failures, entered = [], [], []
    last = started
    for index, item in raw.items():
        if (type(index) is not int or index != len(rows) or index >= len(selected)
                or item.get("test") != selected[index] or item.get("category") not in categories):
            raise Halt("逐例回执与登记位置或名称不符")
        category = item["category"]
        blocked = "blocked" in item
        if not blocked:
            entered.append(item["test"])
        elif category not in ("fixtures_skipped", "errors"):
            raise Halt("初始化阻断记录类别不符")
        if ("assertion_at" in item) != (category == "failures"):
            raise Halt("断言与逐例分类矛盾")
        for k in ("assertion_at", "terminal_at"):
            if k in item:
                stamp = item[k]
                if type(stamp) not in (int, float) or not last <= stamp < cutoff:
                    raise Halt("断言或终态超出可信执行窗口")
                last = stamp
        reason = item.get("reason", "")
        row = dict(position=index, test=token(item["test"]), category=category,
                   blocked=blocked, reason_sha256=digest(reason) if reason else None,
                   assertion_at=item.get("assertion_at"), terminal_at=item.get("terminal_at"))
        rows.append(row)
        if category == "failures":
            failures.append(dict(test=row["test"], **signals(reason)))
    if entered != data.get("ran_case_ids", []):
        raise Halt("实名启动与逐例记录冲突")
    return dict(case_evidence=True, cases=rows, failures_detail=failures,
                final_ran=data.get("final_ran"), final_received=data.get("final_received"),
                exit_received=data.get("exit_received"), confirmed_starts=len(entered),
                plan_digest=data["plan_digest"])


def isolation(info, repo):
    h, c = info["HostConfig"], info["Config"]
    mounts = {m["Destination"]: m for m in info["Mounts"]}
    limits = {k: h[k] for k in ("NanoCpus", "Memory", "MemorySwap", "PidsLimit")}
    env = {"PATH", "LANG", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256", "PYTHONUNBUFFERED",
           "PYTHONDONTWRITEBYTECODE", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"}
    checks = dict(nonroot=c["User"] == "65532:65532", unprivileged=h["Privileged"] is False,
                  capabilities=h["CapDrop"] == ["ALL"] and not h["CapAdd"],
                  no_new_privileges=h["SecurityOpt"] == ["no-new-privileges"],
                  offline=h["NetworkMode"] == "none" and h["IpcMode"] == "none",
                  private_pid=h.get("PidMode", "") in ("", "private"),
                  readonly=h["ReadonlyRootfs"] is True,
                  environment=all(v.partition("=")[0] in env for v in c["Env"]),
                  tmp=h["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=67108864,mode=1777"},
                  mounts=len(info["Mounts"]) == 2 and set(mounts) == {"/workspace", "/workspace/.git"}
                  and all(m["RW"] is False for m in mounts.values())
                  and mounts["/workspace/.git"]["Type"] == "tmpfs"
                  and mounts["/workspace"]["Type"] == "bind"
                  and Path(mounts["/workspace"]["Source"]) == repo,
                  resources=limits == dict(NanoCpus=2_000_000_000, Memory=2**30,
                                           MemorySwap=2**30, PidsLimit=128))
    return dict(limits=limits, checks=checks, ok=all(checks.values()))


class Clock:
    """Only F15 advances the acceptance clock to a specified dispatch boundary."""

    def __init__(self):
        self.offset = 0
        self.boundary = None

    def __call__(self):
        return self.boundary if self.boundary is not None else monotonic() + self.offset

    def advance(self, deadline, remaining):
        self.boundary = deadline - remaining

    def release(self):
        if self.boundary is not None:
            self.offset = self.boundary - monotonic()
            self.boundary = None


class Observer:
    def __init__(self):
        # The serial observer can see multiple callbacks in a single clock tick.
        self.events = count(1)
        self.sessions = {}
        self.records = {}
        self.live = {}
        self.plans = {}
        self.ids = set()
        self.block = None
        self.protected = set()
        self.clock = Clock()
        self.stage = "prepare"
        self.current = None
        self.active = None
        self.expected_hashes = {}
        self.prepares = 0
        self.issues = []
        self.budget_ids = set()
        self.api = None

    def stop(self, reason, protect=None):
        self.block = self.block or reason
        if protect:
            self.protected.add(protect)
        raise Halt(self.block)

    def guard(self):
        if self.block:
            raise Halt(self.block)

    def query(self, tid, name):
        budget = self.live[tid]
        value = getattr(budget, name)()
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid time")
        q = self.records[tid]["queries"]
        sample = dict(stage=self.stage, name=name, at=monotonic(), seconds=value)
        if q and (q[-1]["stage"], q[-1]["name"], q[-1]["request"]) == (
                self.stage, name, len(self.records[tid]["requests"])):
            q[-1].update(last_at=sample["at"], last_seconds=value)
        else:
            q.append(dict(sample, request=len(self.records[tid]["requests"])))
        return value

    def attach(self, catalog):
        self.catalog = catalog
        self.ws = catalog.workspaces
        self.engine = self.ws.executions.engine

    def session(self, t):
        tid = t.task_id
        if (tid in self.sessions or not re.fullmatch("[a-f0-9]{32}", tid)
                or id(t.budget) in self.budget_ids):
            self.stop("任务或预算身份冲突", tid)
        self.budget_ids.add(id(t.budget))
        self.sessions[tid] = t
        self.live[tid] = t.budget
        self.records[tid] = dict(task_id=tid, requested=t.request.requested_version,
                                 budget_start=t.budget.started_monotonic, deadline=t.deadline_monotonic,
                                 requests=[], operations=[], queries=[], cleanup=[], heads=[])

    def observe_runtime(self, frame, event, result):
        # The suite constructs its own TaskRuntime. Read only the exact trusted frames.
        if event not in ("call", "return") or frame.f_code not in self.codes:
            return
        args = frame.f_locals
        try:
            if frame.f_code == TaskSession.__init__.__code__:
                if event == "return":
                    self.session(args["self"])
            elif frame.f_code == TaskRuntime.create_task.__code__:
                if event == "return" and result is not None:
                    rec = self.records[result.task_id]
                    rec["initial"] = quota(result)
                    rec["catalog_saved"] = sorted(token(e.test_id) for e in result.catalog) == sorted(rec["plans"])
                    rec["issue_saved"] = result.issue == self.issues[-1]
                    rec["a_commit"] = token(result.workspace.commit_id)
                    if (not rec["issue_saved"] or rec["a_commit"] != rec["commit_id"]
                            or result.workspace.task_id != result.task_id):
                        self.stop("A 保存的任务、Issue 或提交不符", result.task_id)
            else:
                t = args["task"]
                rec = self.records[t.task_id]
                if event == "call":
                    self.current = dict(test_id=token(args["test_id"]), before=quota(t),
                                        calls=0, start=monotonic(), start_event=next(self.events), operations=[])
                    rec["requests"].append(self.current)
                else:
                    self.clock.release()
                    r = self.current
                    r.update(after=quota(t), end=monotonic(), returned=result_view(result),
                             saved_index=len(t.test_results)-1 if result is not None
                             and t.test_results and t.test_results[-1] is result else None)
                    if result is not None and (result.task_id, result.test_id, result.commit_id) != (
                            t.task_id, args["test_id"], rec["commit_id"]):
                        self.stop("A 返回身份不符", t.task_id)
                    self.current = None
        except Exception:
            self.block = self.block or "运行层观测失效"

    @contextmanager
    def observe(self, remote, issues):
        if sys.getprofile() is not None:
            self.stop("当前线程已有观察器")
        self.codes = {TaskRuntime.create_task.__code__, TaskSession.__init__.__code__,
                      TaskRuntime.run_registered_test.__code__}
        transfer = Checkout._transfer
        fetch = issues.fetch_issue
        execute = self.catalog.sandbox.execute
        inspect = self.engine.inspect
        start = self.engine.start

        def origin(url):
            if url != self.repo_url:
                self.stop("本地远端不符")
            return remote.repo.as_uri(), "file"

        def traced_transfer(obj, stage, args, timeout):
            answer = transfer(obj, stage, args, timeout)
            if stage == "remote":
                branch, sha = parse_head(answer.encode())
                self.records[obj.row["task_id"]]["heads"].append(
                    dict(branch=token(branch) if branch not in ("main", "master", "acceptance") else branch,
                         sha=sha, at=monotonic(), source_match=obj.row["repo_url"] == self.repo_url))
                self.branch = branch
            return answer

        def traced_fetch(url, **kw):
            self.guard()
            if url != self.issue_url:
                self.stop("Issue 请求越界")
            issue = fetch(url, **kw)
            if (issue.html_url != url or issue.repository_full_name.lower() != self.repo_url.removeprefix("https://github.com/").lower()
                    or issue.issue_number != int(url.split("/")[-1])):
                self.stop("Issue 来源失效")
            if remote is None and self.api != (url, issue.issue_number, digest(issue.title), digest(issue.body)):
                self.stop("原始 Issue 响应与客户端结果不一致")
            self.issues.append(issue)
            return issue

        def traced_inspect(cid, deadline):
            info = inspect(cid, deadline)
            op = self.active
            if op is not None:
                if info is None:
                    op["absent_id"] = token(cid)
                elif info["State"]["Status"] == "created":
                    proof = isolation(info, self.path)
                    op["isolation"] = proof
                    op["inspected_id"] = token(cid)
                    if not proof["ok"] or info["Image"] != op["image_id"]:
                        self.stop("实际挂载、镜像或容器隔离不符", op["task_id"])
            return info

        def traced_start(cid, transcript, startup, end):
            self.guard()
            op = self.active
            if op.get("inspected_id") != cid or "start_call" in op:
                self.stop("容器启动归属不明或重复启动", op["task_id"])
            op.update(start_call=monotonic(), cutoff=end.end, startup_cutoff=startup.end)
            try:
                return start(cid, transcript, startup, end)
            finally:
                op.update(started_at=transcript.started_at, done_at=transcript.final_at,
                          exited_at=transcript.exited_at, start_return=monotonic())

        def traced_execute(task_id, operation, image_id, execution_plan, timeout_seconds):
            self.guard()
            rec = self.records[task_id]
            plan = execution_plan
            if (task_id != self.active_task or operation != self.stage
                    or operation == "RUN_TESTS" and (
                        self.plans.get((task_id, plan.group_id)) is not plan
                        or self.current["test_id"] != token(plan.group_id)
                        or rec["image_id"] != image_id or self.current["operations"])):
                self.stop("执行偏离登记计划、任务或镜像", task_id)
            op = self.active = dict(task_id=task_id, operation=operation, image_id=token(image_id),
                                    group_id=token(plan.group_id), limit=timeout_seconds, at=monotonic())
            target = rec if operation == "DISCOVER" else self.current
            target["operations"].append(op)
            try:
                answer = execute(task_id, operation, image_id, plan, timeout_seconds)
                self.capture(op, rec, answer)
                return answer
            finally:
                self.active = None

        with ExitStack() as stack:
            if remote:
                stack.enter_context(patch.object(Checkout, "_origin", staticmethod(origin)))
            for obj, name, fn in ((Checkout, "_transfer", traced_transfer), (issues, "fetch_issue", traced_fetch),
                                  (self.engine, "inspect", traced_inspect), (self.engine, "start", traced_start),
                                  (self.catalog.sandbox, "execute", traced_execute)):
                stack.enter_context(patch.object(obj, name, fn))
            sys.setprofile(self.observe_runtime)
            try:
                yield
            finally:
                sys.setprofile(None)

    def capture(self, op, rec, answer):
        data, out = answer.data, answer.output
        tid = rec["task_id"]
        op.update(status=answer.status, started=answer.started, exit_code=answer.exit_code,
                  duration_ms=answer.duration_ms, finished=monotonic(),
                  failure_code=data.get("error_code") if data.get("error_code") in (
                      "TIME_LIMIT", "RESULT_INCOMPLETE", "WORKER_KILLED", "RUNNER_ERROR",
                      "INVALID_REPORT", "ISOLATION_ERROR", "SCOPE_CHANGED") else token(data.get("error_code")),
                  failure_stage=data.get("stage") if data.get("stage") in (
                      "create", "start", "run", "verify", "cleanup") else None,
                  ran_case_ids=list(map(token, data.get("ran_case_ids", ()))),
                  failures_detail=[], omissions=len(data.get("fixture_omissions", ())),
                  upstream=out.get("truncated"), output_chars=sum(len(out.get(k, "")) for k in ("stdout", "stderr")))
        for k in ("ran", "passed", "skipped", "failures", "errors", "counts_complete", "scope_verified",
                  "timings_ms", "receipt_ms", "cleanup_budget_ms", "fixtures_skipped"):
            if k in data:
                op[k] = data[k]
        for k in ("container_id", "execution_id"):
            op[k] = token(data.get(k))
        if data.get("error_code") in ("ISOLATION_ERROR", "ISOLATION_UNCONFIRMED", "OWNERSHIP_UNKNOWN",
                                      "ENGINE_CHANGED", "SANDBOX_BUSY", "SCOPE_CHANGED", "INVALID_REPORT",
                                      "SOURCE_CHANGED", "REGISTRATION_CHANGED", "INVALID_MOUNT"):
            self.stop("执行位、隔离或回执来源异常", tid)
        if not data.get("execution_id"):
            if answer.started is not False:
                self.stop("缺少执行身份", tid)
            return
        for k in ("task_id", "operation", "group_id", "image_id", "workspace_id", "commit_id"):
            if data.get(k) != (rec[k] if k in ("workspace_id", "commit_id") else op[k]):
                self.stop("沙箱回执身份不符", tid)
        if data["execution_id"] in self.ids or data.get("container_id") in self.ids:
            self.stop("重复执行或容器身份", tid)
        self.ids.add(data["execution_id"])
        if data.get("container_id"):
            self.ids.add(data["container_id"])
        op["released"] = data.get("cleanup") == "released"
        op["tree_gone"] = bool(op["container_id"] and op.get("absent_id") == op["container_id"]
                               and op.get("inspected_id") == op["container_id"] and op["released"])
        if not op["released"] or (answer.started is not False and not op["tree_gone"]):
            self.stop("无法确认容器进程树终止或执行位释放", tid)
        if op["operation"] == "RUN_TESTS" and answer.started is True:
            try:
                plan = self.plans[tid, op["group_id"]]
                op.update(project_cases(data, plan, op.get("started_at"), op.get("cutoff")))
            except Halt as exc:
                self.stop(str(exc), tid)
            except Exception:
                self.stop("逐例回执不可核实", tid)

    def verify_checkout(self, tid):
        rec = self.records[tid]
        ws = self.ws
        with ws.use_workspace(tid) as repo:
            head = (repo / ".git/HEAD").read_text("ascii").strip()
            if head != rec["commit_id"]:
                self.stop("工作副本提交已漂移", tid)
            hashes = {}
            for name in (*FILES, *self.expected_hashes.get(head, {})):
                path = repo / name
                if path.is_file():
                    if path.is_symlink() or path.resolve() != path or path.stat().st_size > 262144:
                        self.stop("关键文件来源失效", tid)
                    hashes[name] = digest(path.read_bytes())
            expected = self.expected_hashes.get(head, rec.get("hashes"))
            if expected is not None and hashes != expected:
                self.stop("关键文件摘要不符", tid)
            rec.update(hashes=hashes, actual_head=head)
            return repo

    def prepare_workspace(self, task_id, repo_url, requested_version):
        self.guard()
        self.prepares += 1
        tid = self.active_task = task_id
        self.stage = "prepare"
        if tid not in self.live or repo_url != self.repo_url:
            self.stop("准备任务的身份或仓库错误", tid)
        rec = self.records[tid]
        issue = self.sessions[tid].issue
        rec.update(issue=dict(url=issue.html_url, number=issue.issue_number, title=digest(issue.title),
                              body=digest(issue.body)), repo=repo_url, prepare_at=monotonic(),
                   api_verified=self.api is not None)
        result = self.catalog.prepare_workspace(tid, repo_url, requested_version)
        row = self.ws.registry.get(tid)
        rec.update(prepared=monotonic(), workspace_id=token(row["workspace_id"]),
                   commit_id=token(result.commit_id))
        self.path = Path(result.workspace_path)
        if (any(other.get("workspace_id") == rec["workspace_id"] for other in self.records.values()
                if other is not rec) or len(rec["heads"]) != 1 or not rec["heads"][0]["source_match"]
                or self.branch != result.resolved_default_branch or result.task_id != tid
                or result.commit_id != (requested_version or rec["heads"][0]["sha"])
                or row["commit_id"] != result.commit_id or row["workspace_path"] != result.workspace_path
                or result.requested_version != requested_version or rec["requested"] != requested_version
                or row["repo_url"] != repo_url or self.verify_checkout(tid) != self.path):
            self.stop("请求、首次解析、检出或登记身份不符", tid)
        if self.api is not None and requested_version:
            # Compare raw committed blobs with the materialized key files, independently
            # of the catalog. The API preflight never accepts paths from the repository.
            rec["source_checked"] = self.compare_blobs(tid, self.path, requested_version, rec["hashes"])
        return result

    def build_test_catalog(self, task_id, issue):
        self.guard()
        tid = self.active_task = task_id
        self.stage = "DISCOVER"
        rec = self.records[tid]
        rec["discover_at"] = monotonic()
        entries = self.catalog.build_test_catalog(tid, issue)
        state = self.catalog._tasks[tid]
        if (state.snapshot.commit_id != rec["commit_id"] or state.snapshot.workspace_id != rec["workspace_id"]
                or len(rec["operations"]) != 1 or rec["operations"][0]["image_id"] != state.image_id):
            self.stop("发现快照归属不符", tid)
        rec.update(image_id=state.image_id, plans={}, discovered=monotonic(),
                   discovery_status=state.result.data.get("discovery_status"),
                   prescan_status=state.result.data.get("prescan_status"),
                   discovery_ms=state.result.data.get("elapsed_ms"), prescan_ms=state.scan.stats.get("scan_ms"))
        for entry in entries:
            g = self.catalog.lookup(tid, entry.test_id)
            plan = g.plan
            self.plans[tid, entry.test_id] = plan
            rec["plans"][token(entry.test_id)] = dict(
                source=entry.source, path=token(plan.relative_path), cases=list(map(token, plan.selected_case_ids)),
                execution_type=plan.execution_type, unbound=plan.binding is None,
                plan_sha256=digest(plan.payload()), source_hash=token(plan.source_hash))
        return entries

    def run_tests(self, task_id, test_id, timeout_seconds):
        self.guard()
        self.clock.release()
        tid = self.active_task = task_id
        self.stage = "RUN_TESTS"
        rec = self.records[tid]
        r = self.current
        r["calls"] += 1
        if (r["calls"] != 1 or r is not rec["requests"][-1] or token(test_id) != r["test_id"]
                or (tid, test_id) not in self.plans or tid not in self.live):
            self.stop("未授权或重复派发", tid)
        self.path = self.verify_checkout(tid)
        session = self.sessions[tid]
        r.update(pre_dispatch=monotonic(), timeout=timeout_seconds, reserved=quota(session))
        run = self.catalog.run_tests
        clock = self.ws._clock
        first = True

        def observed_clock():
            nonlocal first
            stamp = clock()
            if first:
                first = False
                # Only the catalog's own first read is its entry timestamp.
                # Never substitute a nested sandbox read or the return time.
                if sys._getframe(1).f_code is getattr(run, "__code__", None):
                    r["dispatch"] = stamp
                    r["pre_dispatch_remaining"] = r["reserved"]["remaining"]
                    r["reserved"]["remaining"] = session.budget.remaining_seconds()
            return stamp

        with patch.object(self.ws, "_clock", observed_clock):
            result = run(tid, test_id, timeout_seconds)
            r["b_return"] = monotonic()
        r["b"] = result_view(result)
        if (result.task_id, result.test_id, result.commit_id) != (tid, test_id, rec["commit_id"]):
            self.stop("B 返回身份不符", tid)
        if result.started is None:
            rec["unknown_start"] = True
        self.guard()
        return result

    def cleanup_workspace(self, task_id):
        self.close(task_id, "A 回滚或原套件")

    def close(self, tid, caller="PR5"):
        self.stage = "cleanup"
        rec = self.records[tid]
        info = dict(caller=caller, at=monotonic(), ok=False)
        rec["cleanup"].append(info)
        if tid in self.protected:
            info["protected"] = True
            return
        ws = self.ws
        try:
            self.catalog.cleanup_workspace(tid)
            with ws.registry.transaction() as db:
                pending = db.execute("SELECT count(*) FROM pending_cleanup WHERE task_id=?", (tid,)).fetchone()[0]
                rows = db.execute("SELECT * FROM sandbox_executions WHERE task_id=?", (tid,)).fetchall()
            ledger = {r["execution_id"]: r for r in rows}
            observed = rec["operations"] + [o for req in rec["requests"] for o in req["operations"]]
            for op in observed:
                if op.get("execution_id"):
                    row = ledger.pop(op["execution_id"], None)
                    op["ledger"] = bool(row and row["released_at"] and not row["create_pending"]
                                        and row["workspace_id"] == rec["workspace_id"]
                                        and row["commit_id"] == rec["commit_id"]
                                        and all(row[k] == op[k] for k in (
                                            "container_id", "image_id", "operation", "group_id", "started", "exit_code")))
                    if not op["ledger"]:
                        self.stop("执行账本身份或回收状态不符", tid)
            info.update(archived=ws.registry.archived(tid), pending=pending, remaining_executions=len(ledger),
                        revoked=tid not in self.catalog._tasks and tid not in ws._manifests,
                        absent=ws.registry.get(tid) is None and tid not in ws._live and tid not in ws._busy
                        and ("workspace_id" not in rec or not ws.storage.directory(rec["workspace_id"]).exists()))
            info["ok"] = bool(info["revoked"] and info["absent"] and not pending and not ledger
                              and (info["archived"] or "workspace_id" not in rec))
            if not info["ok"]:
                self.stop("清理后仍有资源或映射", tid)
        except BaseException:
            self.block = self.block or "关闭异常，资源待核实"
            raise
        finally:
            info["end"] = monotonic()
            self.live.pop(tid, None)
            info["budget_bridge_removed"] = tid not in self.live
            info["end_event"] = next(self.events)
