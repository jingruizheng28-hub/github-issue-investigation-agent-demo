"""A #11 with real Git, workspace, catalog, sandbox service and ledger. Inject discovery and engine I/O."""
import base64
import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch
from importlib.util import find_spec
from unittest import SkipTest

if find_spec('agent') is None and find_spec('shared.contracts') is None:
    raise SkipTest('PR4 contract checks require the combined A and B tree')

from agent import TaskRuntime, TaskExecutionError, TestResultValidationError, TaskInitializationError
from agent.ports import EnvironmentOperationError
from environment.catalog import CatalogManager
from environment.sandbox import DISCOVER, SandboxResult
from shared import TaskStatus, TestResult
from tests.fakes import FakeIssueClient, ISSUE, REPO
from tests.workspaces.support import WorkspaceCase, git

from .test_discovery_contract import ready
from .test_results import callbacks, fixture, load, note
from .test_round2 import frame
from .test_sandbox_execution import ControlledEngine, IMAGES

SOURCE = b"import unittest\nclass Checks(unittest.TestCase):\n def test_000(self): pass\n def test_001(self): pass\n"


class Engine(ControlledEngine):
    def start(self, cid, report, startup, end):
        if self.mode in ("disconnect", "refused", "denied"):
            return super().start(cid, report, startup, end)
        self.calls.append("start")
        report.started = None
        self.wait(self.start_delay, startup)
        report.consume(b"B\n", self.now)
        self.limits.append(end.remaining())
        if self.mode == "load":
            report.consume(frame(dict(load(0), load_issues=[{"code": "DEPENDENCY_MISSING"}])), self.now)
            report.consume(frame(dict(kind="done", error="DEPENDENCY_MISSING")), self.now)
            report.consume(b"XMg==\n", self.now)
            return
        report.consume(frame(load(2)), self.now)
        modes = ["fail" if self.mode.startswith("fail") else "ok", "ok"]
        events = callbacks(fixture(modes))
        for event in events:
            if "test" in event:
                event["test"] = event["test"].replace("suite.", "test_sample.")
            report.consume(frame(event), self.now)
            if event.get("test", "").endswith("001") and event["kind"] == "start_test":
                if self.mode.endswith("timeout"):
                    self.wait(90, end)
                elif self.mode.endswith("abort"):
                    raise OSError
        if self.mode.endswith("lost"):
            raise OSError
        code = b"1" if modes[0] == "fail" else b"0"
        report.consume(b"X" + base64.b64encode(code) + b"\n", self.now)
        self.now += self.run_delay


class RuntimeChecks(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.init()
        self.source_file = self.source / "test_sample.py"
        self.source_file.write_bytes(SOURCE)
        git(self.source, "add", "test_sample.py")
        self.sha = self.commit("first")
        self.engine = Engine()
        self.manager.executions.engine = self.engine
        self.manager.executions.clock = lambda: self.engine.now
        with patch("environment.sandbox.service.check_images", return_value=IMAGES.copy()):
            self.b = CatalogManager(self.manager)
        self.key = "one"
        self.a = TaskRuntime(self.b, FakeIssueClient(), task_id_factory=lambda: self.key,
                             clock=lambda: self.engine.now)
        self.runs = []
        self.results = []
        self.discover = "completed"
        sandbox = self.b.sandbox.execute
        run = self.b.run_tests

        def dispatch(task, op, image, plan, seconds):
            if op == DISCOVER:
                roots = json.loads(plan.discovery)["roots"]
                item = ready(roots[0]["modules"][0], "test_000", "test_001")
                item["sha256"] = hashlib.sha256(SOURCE).hexdigest()
                records = [dict(branch="repository", seq=1, job=0, retry=False, item=item)]
                data = dict(records=[] if self.discover in ("empty", "failed") else records,
                            discovery_status="completed" if self.discover != "failed" else "failed")
                return SandboxResult("completed", True, 0, data, {}, 1)
            self.runs.append((task, plan, seconds))
            return sandbox(task, op, image, plan, seconds)

        def observe(*args):
            answer = run(*args)
            self.results.append(answer)
            note(dispatch=[args[0],str(args[1])[:64],str(args[2])[:20]], controlled_engine=True, result=asdict(answer))
            return answer

        self.enterContext(patch.object(self.b.sandbox, "execute", side_effect=dispatch))
        self.enterContext(patch.object(self.b, "run_tests", side_effect=observe))
        self.addCleanup(self.finish)

    def finish(self):
        self.engine.refuse_remove = self.engine.offline = False
        self.manager.executions.remaining = None
        for row in self.db.current():
            self.b.cleanup_workspace(row["task_id"])

    def create(self, key="one"):
        self.key = key
        task = self.a.create_task(REPO, ISSUE, self.sha)
        self.assertEqual(task.status, TaskStatus.READY)
        self.assertEqual(task.workspace.commit_id, self.sha)
        self.assertEqual(task.test_results, [])
        self.slots(task, 0)
        return task

    def slots(self, task, consumed):
        budget = task.budget
        values = (budget.consumed_test_runs, budget.reserved_test_slots, budget.available_test_slots)
        self.assertEqual(values, (consumed, 0, 2 - consumed))
        note(task=task.task_id, state=task.status.value, budget=values, saved=len(task.test_results),
             sandbox_calls=len(self.runs), starts=self.engine.calls.count("start"))

    def saved(self, task, expected):
        value = self.a.run_registered_test(task, "repo_001")
        self.assertIs(task.test_results[-1], value)
        self.assertIs(self.results[-1], value)
        self.assertIs(type(value), TestResult)
        self.assertEqual((value.execution_status.value, value.test_outcome.value), expected)
        self.assertEqual((value.task_id, value.commit_id), (task.task_id, task.workspace.commit_id))
        return value

    def test_E01_E02_init_and_rollback(self):
        self.discover = "empty"
        task = self.create()
        self.assertEqual(task.catalog, [])
        self.assertTrue(Path(task.workspace.workspace_path).exists())
        self.b.cleanup_workspace("one")
        self.archived("one")
        self.discover = "failed"
        self.key = "broken"
        with self.assertRaises(TaskInitializationError) as exc:
            self.a.create_task(REPO, ISSUE, self.sha)
        self.assertEqual(exc.exception.stage, "build_test_catalog")
        self.archived("broken")
        self.assertFalse(self.b._tasks)
        self.key = "again"
        with patch.object(self.b, "cleanup_workspace", side_effect=OSError), self.assertRaises(
                TaskInitializationError) as exc:
            self.a.create_task(REPO, ISSUE, self.sha)
        self.assertEqual(exc.exception.stage, "build_test_catalog")
        self.assertIsNone(self.b._tasks["again"].groups)
        self.b.cleanup_workspace("again")
        self.archived("again")
        self.key = "before"
        with patch.object(self.manager, "_usable", return_value=float("nan")), self.assertRaises(
                TaskInitializationError) as exc:
            self.a.create_task(REPO, ISSUE, self.sha)
        self.assertEqual(exc.exception.stage, "prepare_workspace")
        self.assertIsNone(self.db.get("before"))

    def test_E03_E04_E05_E07_validation(self):
        self.b.prepare_workspace("one", REPO, self.sha)
        run = self.b.run_tests
        self.assertEqual(run("one", "repo_001", 1).execution_status, "rejected")
        self.b.build_test_catalog("one", FakeIssueClient().fetch_issue(ISSUE, timeout=1))
        for key in ("NO", " repo_001", "repo_001 ", "REPO_001", "", "X"*5000):
            r = run("one", key, 1)
            self.assertEqual((r.test_id, r.commit_id, r.execution_status), (key, self.sha, "rejected"))
            self.assertTrue(r.rejection_reason)
            self.assertIsNone(r.exit_code)
        for task, name in [(False, "repo_001"), ("one", 1), ("closed", "repo_001")]:
            with self.assertRaises(EnvironmentOperationError):
                run(task, name, 1)
        for seconds in (True, 0, -1, 0.5, "8"):
            self.assertEqual(run("one", "repo_001", seconds).execution_status, "rejected")
        table = self.b._tasks["one"].groups
        group = table["repo_001"]
        for plan in (replace(group.plan), replace(group.plan, group_id="other")):
            with patch.dict(table, repo_001=replace(group, plan=plan)):
                self.assertEqual(run("one", "repo_001", 1).execution_status, "rejected")
        with patch.dict(self.b.sandbox.images, clear=True):
            self.assertEqual(run("one", "repo_001", 1).execution_status, "error")
        self.assertFalse(self.runs)
        self.manager._clock = lambda: self.engine.now
        for sec in (1, 30, 10**500):
            r = run("one", "repo_001", sec)
            self.assertEqual(r.test_outcome, "passed", r)
            self.assertIs(group.plan, self.runs[-1][1])
            self.assertEqual(self.runs[-1][2], min(sec, 15))
        self.b.cleanup_workspace("one")
        with self.assertRaises(EnvironmentOperationError):
            run("one", "repo_001", 8)

    def test_E06_E07_E27_deadline_budget_and_revocation(self):
        task = self.create()
        self.manager._clock = lambda: self.engine.now
        run = lambda: self.b.run_tests("one", "repo_001", 8)
        for value in (False, -0.1, float("nan"), float("inf"), "1", None, 0):
            with patch.object(self.manager, "_usable", return_value=value):
                r = run()
                self.assertIs(r.started, False)
                self.assertEqual(r.execution_status, "rejected" if type(value) is int else "error")
        with patch.object(self.manager, "_usable", side_effect=KeyError):
            self.assertEqual(run().execution_status, "error")
        self.assertFalse(self.engine.calls)
        self.engine.create_delay = 1
        self.engine.start_delay = 1
        self.engine.remove_delay = 0.25
        self.engine.run_delay = 10
        group = self.b._group
        def slow(*args):
            self.engine.now += 0.2
            return group(*args)
        with patch.object(self.b, "_group", side_effect=slow):
            r = run()
        self.assertEqual(r.test_outcome, "passed")
        self.assertLessEqual(self.engine.limits[-1], 5.8)
        self.assertEqual(r.duration_ms, 13050)
        self.engine.run_delay = 0
        def expiry(*args):
            self.manager._usable = lambda task: 0
        with patch.object(self.engine, "verify_created", expiry), patch.object(self.manager, "_usable", return_value=5):
            self.assertEqual(run().execution_status, "rejected")
        self.assertEqual(self.engine.calls.count("start"), 1)
        def revoke(*args):
            with self.assertRaises(EnvironmentOperationError):
                self.b.cleanup_workspace("one")
        with patch.object(self.engine, "verify_created", revoke):
            self.assertEqual(run().execution_status, "rejected")
        self.assertEqual(self.engine.calls.count("start"), 1)
        with self.assertRaises(TaskExecutionError):
            self.a.run_registered_test(task, "repo_001")
        self.slots(task, 1)
        self.assertEqual(task.status, "failed")
        self.assertFalse(task.test_results)

    def test_E19_E20_E21_saved_once_and_two_pins(self):
        one = self.create()
        self.sha = self.commit("second")
        two = self.create("two")
        self.manager._clock = lambda: self.engine.now
        self.assertNotEqual(one.workspace.commit_id, two.workspace.commit_id)
        self.assertNotEqual(one.workspace.workspace_path, two.workspace.workspace_path)
        self.a.run_registered_test(one, "unknown")
        self.assertFalse(self.results)
        self.slots(one, 0)
        with patch.object(self.manager, "_usable", return_value=0):
            self.saved(one, ("rejected", "inconclusive"))
        self.slots(one, 0)
        self.saved(one, ("completed", "passed"))
        self.slots(one, 1)
        self.engine.mode = "fail"
        self.saved(two, ("completed", "failed"))
        self.slots(two, 1)
        self.b.cleanup_workspace("two")
        self.b.cleanup_workspace("two")
        self.archived("two")
        self.assertNotIn("two", self.b._tasks)
        self.saved(one, ("completed", "failed"))
        self.slots(one, 2)
        self.assertEqual(self.a.run_registered_test(one, "repo_001").execution_status, "rejected")
        self.assertEqual(len(self.runs), 3)
        self.assertEqual(self.engine.calls.count("start"), 3)
        self.assertEqual(len(one.test_results), 5)
        self.assertEqual(one.status, "ready")

    def test_E14_E16_E23_E25_warning_and_slot(self):
        task = self.create()
        self.manager._clock = lambda: self.engine.now
        self.engine.mode = "denied"
        self.assertIs(self.saved(task, ("error", "inconclusive")).started, False)
        self.slots(task, 0)
        self.engine.mode = "load"
        r = self.saved(task, ("error", "inconclusive"))
        self.assertEqual((r.started, r.tests_run, r.exit_code), (True, 0, 2))
        self.slots(task, 1)
        self.engine.mode = "fail"
        self.engine.refuse_remove = True
        self.manager.executions.remaining = lambda key: 0.6
        value = self.saved(task, ("completed", "failed"))
        self.assertIn("回收待确认", value.summary)
        self.slots(task, 2)
        self.assertEqual(self.b.run_tests("one", "repo_001", 1).execution_status, "rejected")
        with self.assertRaises(EnvironmentOperationError):
            self.b.cleanup_workspace("one")
        self.assertTrue(Path(task.workspace.workspace_path).exists())
        self.engine.refuse_remove = False
        self.b.cleanup_workspace("one")
        self.archived("one")

    def test_E15_E20_E23_E25_E26_legacy_validation(self):
        for mode, status, outcome, started, ran in (
            ("disconnect", "error", "inconclusive", None, None), ("timeout", "timed_out", "inconclusive", True, None),
            ("failabort", "error", "failed", True, None), ("faillost", "error", "failed", True, 2),
            ("failtimeout", "timed_out", "failed", True, None)):
            with self.subTest(mode=mode):
                task = self.create(mode)
                self.engine.mode = mode
                starts = self.engine.calls.count("start")
                with patch.object(self.manager, "_clock", lambda: self.engine.now), self.assertRaises(
                        TestResultValidationError) as exc:
                    self.a.run_registered_test(task, "repo_001")
                answer = self.results[-1]
                self.assertEqual(self.engine.calls.count("start"), starts + 1)
                self.assertEqual((answer.execution_status, answer.test_outcome, answer.started, answer.tests_run),
                                 (status, outcome, started, ran))
                self.assertFalse(task.test_results)
                self.assertEqual(task.status, "failed")
                self.slots(task, 1)
                note(mode=mode, rejected=str(exc.exception), serialized=json.loads(json.dumps(asdict(answer))))
                self.b.cleanup_workspace(mode)


    def test_E05_E27_real_budget_post_init_controlled_provider(self):
        import inspect
        from agent.budget import BudgetState
        # There is no A registry at #11. Only the driver can wire the actual budget after create.
        queries = []
        registry = {}
        def usable(key):
            queries.append((key, key in registry))
            return registry[key].usable_seconds()
        one = self.create()
        self.engine.now = 10
        two = self.create("two")
        registry.update(one=one.budget, two=two.budget)
        self.manager._clock = lambda: self.engine.now
        self.manager._usable = usable
        self.manager.executions.remaining = lambda key: registry[key].remaining_seconds()
        note(runtime_registry=hasattr(self.a, "usable_seconds"),
             usable_signature=str(inspect.signature(BudgetState.usable_seconds)),
             before_create_queries=queries.copy())
        for left, expected in ((50, 15), (28.7, 8), (25, 5), (21, 1), (20.9, 0), (20, 0)):
            with self.subTest(left=left):
                self.engine.now = 120 - left
                before = len(self.results)
                self.engine.mode = "denied"
                actual = self.a.run_registered_test(one, "repo_001")
                self.slots(one, 0)
                self.assertIs(actual.started, False)
                self.assertEqual(len(self.results) - before, int(expected > 0))
                if expected:
                    self.assertEqual(self.b.run_tests.call_args.args[2], expected)
                note(total=left, dispatched=bool(expected), actual=expected if expected else None)
        self.engine.now = 102
        self.assertEqual(usable("two"), 8)
        self.assertEqual(self.b.run_tests("two", "repo_001", 30).started, False)
        self.assertEqual(self.runs[-1][-1], 8)
        self.assertTrue(all(key in registry for key, _ in queries))
        self.b.cleanup_workspace("one")
        del registry["one"]
        with self.assertRaises(EnvironmentOperationError):
            self.b.run_tests("one", "repo_001", 8)
        self.assertEqual(usable("two"), 8)
        self.engine.mode = "complete"
        self.engine.remove_delay = 1
        self.manager.executions.remaining = lambda key: 0.6
        value = self.b.run_tests("two", "repo_001", 15)
        self.assertIn("回收待确认", value.summary)
        self.assertEqual(value.duration_ms, 600)
        self.engine.remove_delay = 0
        self.manager.executions.remaining = lambda key: 0
        with self.assertRaises(EnvironmentOperationError):
            self.b.cleanup_workspace("two")
        self.manager.executions.remaining = lambda key: registry[key].remaining_seconds()
        self.b.cleanup_workspace("two")
        self.archived("two")
        del registry["two"]
        note(driver_wired=True, queries=queries, remaining_after_unregister=len(registry))

    def test_E07_changed_source(self):
        task = self.create()
        repo = Path(task.workspace.workspace_path)
        (repo / "test_sample.py").write_bytes(SOURCE + b"\n# altered\n")
        r = self.saved(task, ("rejected", "inconclusive"))
        self.assertIn("SOURCE_CHANGED", r.rejection_reason)
        self.assertNotIn("start", self.engine.calls)
        self.slots(task, 0)

    def test_E28_real_tool_with_controlled_engine(self):
        import asyncio
        from agent.context import InvestigationContext
        from agent.tools import ToolExecutor
        from agent.orchestrator import InvestigationResult
        from agent.model import ModelResponse, ModelToolCall
        from tests.fake_exploration import FakeRepositoryExplorationPort
        for mode in ("fail", "disconnect", "timeout", "failabort"):
            task = self.create(mode)
            ctx = InvestigationContext(task)
            tool = ToolExecutor(self.a, task, FakeRepositoryExplorationPort(), ctx, allow_tests=True)
            proposal = InvestigationResult(task.task_id, self.sha, ModelResponse(
                "", (ModelToolCall("run_registered_test", {"test_id": "repo_001"}),)))
            self.engine.mode = mode
            result = asyncio.run(tool.execute(proposal))
            self.slots(task, 1)
            note(controlled_engine=mode, actual_tool=asdict(result), saved=len(task.test_results))
            self.assertEqual(len(ctx.history), 1)
            if mode == "fail":
                self.assertTrue(result.success)
                self.assertEqual(len(task.test_results), 1)
                self.assertEqual(result.data[0]["test_outcome"], "failed")
                self.assertIn("42 != 7", task.test_results[0].summary)
                self.assertNotIn("text", result.data[0])  # Observed #11 gap, not a PR4 acceptance.
            else:
                self.assertEqual(result.error, "environment")
                self.assertFalse(result.data or task.test_results)
            self.b.cleanup_workspace(mode)


    def test_E03_E04_E27_driver_queries_and_old_id(self):
        # The driver supplies read-only times before prepare. This is not an A-owned provider.
        registry = {"one": 98.0, "other": 76.0, "broken": 55.0}
        queries = []
        def ask(task_id, cleanup=False):
            queries.append((task_id, cleanup, task_id in self.manager._manifests, task_id in self.b._tasks))
            left = registry[task_id]
            return left if cleanup else max(0, left - 20)
        self.manager._usable = ask
        self.manager._remaining = self.manager.executions.remaining = lambda key: ask(key, True)
        self.create()
        self.discover = "empty"
        other = self.create("other")
        self.assertFalse(other.catalog)
        r = self.b.run_tests("other", "repo_001", 1)
        self.assertEqual((r.test_id, r.task_id, r.execution_status), ("repo_001", "other", "rejected"))
        self.assertFalse(self.engine.calls)
        self.discover = "failed"
        with self.assertRaises(TaskInitializationError):
            self.create("broken")
        self.archived("broken")
        self.b.cleanup_workspace("other")
        self.b.cleanup_workspace("one")
        for key in list(registry):
            self.assertIn((key, False, False, False), queries)
            self.assertIn((key, False, True, True), queries)
            self.assertIn((key, True, False, False), queries)
            del registry[key]
        self.b.cleanup_workspace("one")
        with self.assertRaises(EnvironmentOperationError):
            self.b.run_tests("one", "repo_001", 5)
        restarted = self.new_manager()
        with patch("environment.sandbox.service.check_images", return_value=IMAGES.copy()):
            fresh = CatalogManager(restarted)
        with self.assertRaises(EnvironmentOperationError):
            fresh.run_tests("one", "repo_001", 5)
        with self.assertRaises(EnvironmentOperationError):
            fresh.prepare_workspace("one", REPO, self.sha)
        note(controlled_provider=True, phase_checks=sorted(set(queries)), old_id_rejected=True)


class CleanupRetries(WorkspaceCase):
    """Controlled task clock and initial contention, real leases, registry and recovery."""

    def test_E27_removal_reuses_task_and_cleanup_deadlines(self):
        from environment.checkout import Checkout

        def populate(checkout):
            checkout.row = checkout.storage.begin_clone(checkout.row, checkout.deadline.remaining())
            (checkout.repo / ".git").mkdir()  # empty mount point, no target or Git invocation
            checkout.actual, checkout.branch = "d" * 40, "fixture"
            checkout.sample()
            return ()

        cases = [
            ("expired", 0.6, 0.61, 0, 1),
            ("available", 0.6, 0.59, 0.01, 2),
            ("fixed", 0.6, 0.6, 0.6, 1),
            ("cap", 120, 20, 100, 1),
            ("shrunk", 5, 0.1, 0, 1),
            ("bad-first", None, 0.1, 1, 1),
            ("exception", 1, 0.1, RuntimeError(), 1),
            ("bool", 1, 0.1, True, 1),
            ("negative", 1, 0.1, -0.1, 1),
            ("infinite", 1, 0.1, float("inf"), 1),
            ("nan", 1, 0.1, float("nan"), 1),
            ("slow-query", 1, 0.1, 0.01, 1),
        ]
        for task, initial, elapsed, latest, expected in cases:
            with self.subTest(task=task):
                now = 0.0
                reads, calls = [], []

                def remaining(key):
                    nonlocal now
                    self.assertEqual(key, task)
                    reads.append(now)
                    if len(reads) == 1:
                        return initial
                    if isinstance(latest, Exception):
                        raise latest
                    if task == "slow-query":
                        now += 0.02
                    return latest

                manager = self.new_manager(clock=lambda: now, remaining_seconds=remaining)
                with patch.object(Checkout, "prepare", populate):
                    path = Path(self.prepare(task, manager=manager).workspace_path)
                original = self.db.get(task)
                lock = manager._live[task].path
                remove = manager.storage.remove

                def busy(row, checkpoint):
                    nonlocal now
                    calls.append(now)
                    if len(calls) == 1:
                        checkpoint(removal_started=1)
                        now += elapsed
                        raise PermissionError
                    remove(row, checkpoint)

                with patch.object(manager.storage, "remove", busy):
                    if expected == 1:
                        with self.assertRaisesRegex(EnvironmentOperationError, "FILESYSTEM_ERROR"):
                            manager.cleanup_workspace(task)
                        row = self.db.get(task)
                        self.assertEqual(row["workspace_status"], "cleanup_failed")
                        self.assertTrue(row["removal_started"] and not row["removed"])
                        for key in ("workspace_id", "repo_identity", "directory_identity", "lock_identity"):
                            self.assertEqual(row[key], original[key])
                        self.assertTrue(lock.exists() and path.exists() and not self.history(task))
                        self.assertNotIn(task, manager._manifests)
                        self.assertNotIn(task, manager._live)
                    else:
                        manager.cleanup_workspace(task)
                self.assertEqual(len(calls), expected)
                self.assertEqual(reads[0], 0)
                if task == "expired":
                    with patch.object(manager.storage, "remove") as retry:
                        with self.assertRaisesRegex(EnvironmentOperationError, "WORKSPACE_TIMEOUT"):
                            manager.cleanup_workspace(task)
                        retry.assert_not_called()
                if expected == 1:
                    self.new_manager()  # independent PR1 startup under a recovered lease
                self.assertFalse(path.parent.exists() or lock.exists())
                self.assertTrue(self.db.archived(task))
                note(task=task, controlled_clock=True, budget_reads=reads, storage_remove=calls,
                     deferred=expected == 1, archived=True, lock_present=lock.exists())
