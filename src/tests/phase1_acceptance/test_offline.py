"""Offline driver self-tests using installed A dependencies.

These tests NEVER use Docker, a public endpoint, model calls or target imports.
Controlled observations are intentionally insufficient for acceptance.
"""
from contextlib import ExitStack
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .samples import FILES, ISSUE, MARK, PAGE, REPO, digest, local_remote, pagination


class DispatchTiming(unittest.TestCase):
    """Exercise the observer and strict judge without a workspace or a sandbox."""

    def setUp(self):
        from . import observe
        from .test_evidence import boundary_task

        self.obs = observe.Observer()
        self.task = boundary_task()
        self.r = self.task["requests"][0]
        self.r.update(calls=0)
        for field in ("dispatch", "reserved", "b_return", "b", "returned"):
            del self.r[field]
        tid = self.task["task_id"]
        self.obs.records[tid] = self.task
        self.obs.current = self.r
        self.obs.plans[tid, PAGE] = object()
        self.obs.verify_checkout = lambda task_id: None
        self.clock = iter((6.015, 6.031, 6.5)).__next__
        self.obs.ws = SimpleNamespace(_clock=self.clock)
        self.enterContext(patch.object(observe, "monotonic", side_effect=(6., 6.8)))
        self.enterContext(patch.object(observe, "result_view", side_effect=lambda result: vars(result)))

    def dispatch(self, seconds, run):
        tid = self.task["task_id"]
        left = 21 if seconds == 1 else 100
        self.r["before"]["remaining"] = left
        self.r["after"]["remaining"] = left - .9
        budget = SimpleNamespace(consumed_test_runs=0, reserved_test_slots=1, available_test_slots=1,
                                 remaining_seconds=iter((left, left - .015)).__next__)
        self.obs.sessions[tid] = SimpleNamespace(budget=budget, test_results=[],
                                                 status=SimpleNamespace(value="running_test"))
        self.obs.live[tid] = budget
        self.obs.catalog = SimpleNamespace(run_tests=run)
        try:
            result = self.obs.run_tests(tid, PAGE, seconds)
            self.r["returned"] = vars(result)
        finally:
            self.assertIs(self.obs.ws._clock, self.clock)

    def catalog_run(self, tid, group, seconds):
        clock = self.obs.ws._clock
        entered = clock()
        at = clock()
        self.assertEqual((entered, at, clock()), (6.015, 6.031, 6.5))
        cutoff = min(entered + seconds, 7. if seconds == 1 else 100.)
        self.r["operations"][0].update(at=at, cutoff=cutoff, limit=cutoff - at)
        return SimpleNamespace(task_id=tid, test_id=group, commit_id=self.task["commit_id"],
                               started=True, tests_run=2, exit_code=0, execution_status="completed",
                               test_outcome="passed", lengths=[10, 0, 0], marker_leak=False)

    def test_tick_before_entry_and_no_new_time_inside_catalog(self):
        from .judge import judge

        self.dispatch(15, self.catalog_run)
        r = self.r
        self.assertEqual((r["pre_dispatch"], r["dispatch"], r["b_return"]), (6., 6.015, 6.8))
        self.assertEqual((r["pre_dispatch_remaining"], r["reserved"]["remaining"]), (100, 99.985))
        op = r["operations"][0]
        self.assertEqual(judge("F17", "fixed", [self.task], {})["verdict"], "passed")
        for cutoff in (r["dispatch"] + 15 + .001, op["at"] + 15):
            op.update(limit=15, cutoff=cutoff)
            result = judge("F17", "fixed", [self.task], {})
            self.assertEqual(result["verdict"], "failed")
            self.assertIn("沙箱重新领时", result["reason"])

    def test_entry_remaining_still_caps_one_second(self):
        from .judge import judge

        self.dispatch(1, self.catalog_run)
        op = self.r["operations"][0]
        self.assertEqual(judge("F15", "remaining_21", [self.task], {})["verdict"], "passed")
        op.update(cutoff=7.001, limit=7.001 - op["at"])
        self.assertEqual(judge("F15", "remaining_21", [self.task], {})["verdict"], "failed")
        op.update(cutoff=self.r["dispatch"] + 5, limit=5)
        self.assertEqual(judge("F15", "remaining_21", [self.task], {})["verdict"], "failed")

    def test_nested_read_is_not_entry_and_exception_restores_clock(self):
        def nested():
            return self.obs.ws._clock()

        def interrupted(*args):
            self.assertEqual(nested(), 6.015)
            self.assertEqual(self.obs.ws._clock(), 6.031)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.dispatch(15, interrupted)
        self.assertNotIn("dispatch", self.r)


class OfflineBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        if importlib.util.find_spec("httpx") is None:
            raise unittest.SkipTest("A requires the actual httpx package")
        from agent import TaskRuntime
        from environment import WorkspaceConfig, WorkspaceManager
        from environment.catalog import CatalogManager
        from environment.sandbox import docker
        from . import observe, contract
        cls.contract, cls.obs = contract, observe
        cls.runtime = TaskRuntime

        def forbidden(*args, **kwargs):
            raise AssertionError("offline only")

        stack.enter_context(patch.object(docker, "_run", forbidden))
        stack.enter_context(patch.object(docker, "_process", forbidden))
        stack.enter_context(patch("socket.create_connection", forbidden))
        cls.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        cls.remote = stack.enter_context(local_remote(cls.root))
        cls.ws = WorkspaceManager(WorkspaceConfig(cls.root / "owned"))
        cls.sandbox = SimpleNamespace(workspaces=cls.ws, images={}, execute=forbidden)
        cls.catalog = CatalogManager(cls.ws, cls.sandbox)

    def test_private_version_trees(self):
        r = self.remote
        for kind in ("broken", "fixed", "wrong"):
            tree = r.git("ls-tree", "--name-only", r.versions[kind])
            self.assertEqual(sorted(FILES), tree.splitlines())
            self.assertEqual(r.hashes[r.versions[kind]], {k: digest(v) for k, v in pagination(kind).items()})
        self.assertEqual(len({pagination(k)[FILES[0]] for k in ("broken", "fixed", "wrong")}), 1)
        self.assertNotEqual(r.move("fixed"), r.move("broken"))

    def test_A_real_rejection_and_null_probes(self):
        from .__main__ import negative_link
        self.assertEqual(negative_link()["verdict"], "passed")
        _, rows = self.contract.probe("E22")
        self.assertEqual({r["input"] for r in rows if not r["ok"]},
                         {"no_process_exit", "completed_no_exit", "completed_reason"})
        self.assertTrue(all(r["previous_intact"] and r["reserved"] == 0 for r in rows))
        _, rows = self.contract.probe("E23")
        rows.extend(self.contract.probe("E25")[1])
        by_name = {r["input"]: r for r in rows}
        self.assertIsNone(by_name["unknown_start"]["started"])
        self.assertIsNone(by_name["unknown_count"]["tests_run"])
        self.assertTrue(by_name["zero_confirmed"]["ok"])
        self.assertTrue(by_name["not_started"]["ok"])
        for key in ("unknown_start", "unknown_count", "prior_failure_known", "prior_failure_unknown"):
            self.assertFalse(by_name[key]["accepted"])
            self.assertEqual(by_name[key]["saved"], 1)
        for row in rows:
            self.assertEqual(row["calls"], 2)
            self.assertEqual(row["consumed"], 1 + int(row["started"] is not False))
            self.assertEqual(row["reserved"], 0)
        _, clocks = self.contract.probe("E27")
        self.assertEqual([r["timeout"] for r in clocks], [8, 8, 1, 0, 0, 0, 0])
        self.assertTrue(all(r["ok"] for r in clocks))

    def test_A_tool_only_if_present(self):
        if not importlib.util.find_spec("jsonschema"):
            self.skipTest("jsonschema missing. No simulated tool")
        _, rows = self.contract.probe("E28")
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(r["serialized_chars"] <= 4000 for r in rows))
        self.assertEqual(sum(r["has_row"] for r in rows), 4)
        self.assertTrue(all(not r["text"] and not r["raw_exposed"] and r["source_unchanged"] for r in rows))
        self.assertTrue(all(r["report"] and not r["report_with_text"] for r in rows if r["has_row"]))
        self.assertTrue(all(r["consumed"] == r["calls"] == 1 and not r["reserved"] for r in rows))
        self.assertGreater(next(r for r in rows if r["input"]=="escaped")["hypothetical_chars"], 4000)

    def test_A_timeout_contract(self):
        summary, rows = self.contract.probe("E26")
        self.assertEqual(summary["verdict"], "unverified")
        self.assertEqual([r["accepted"] for r in rows], [False, False, True])
        self.assertTrue(all(r["consumed_delta"] == 1 and r["reserved"] == 0 for r in rows))

    def test_bridge_and_sticky_stop(self):
        obs = self.obs.Observer()
        _, a, _ = self.contract.setup()
        _, b, _ = self.contract.setup()
        obs.session(a)
        obs.session(b)
        self.assertNotEqual(a.task_id, b.task_id)
        self.assertGreater(obs.query(a.task_id, "remaining_seconds"), 100)
        self.assertLessEqual(obs.query(b.task_id, "usable_seconds"), 100)
        with self.assertRaises(KeyError):
            obs.query("unknown", "usable_seconds")
        with self.assertRaises(self.obs.Halt):
            obs.stop("unsafe", a.task_id)
        with self.assertRaises(self.obs.Halt):
            obs.guard()
        obs.close(a.task_id)
        self.assertTrue(obs.records[a.task_id]["cleanup"][0]["protected"])

    def test_projection_excludes_untrusted_values(self):
        _, _, source = self.contract.setup()
        source.value.test_id = source.value.summary = source.value.stderr = MARK + "|#\n[link](file:///private)"
        view = self.obs.result_view(source.value)
        self.assertTrue(view["marker_leak"])
        self.assertNotIn(MARK, str(view))
        self.assertNotIn("private", str(view))
        self.assertIsNone(self.obs.result_view(None))

    def test_case_provenance_and_cutoff(self):
        from .samples import METHODS
        plan = SimpleNamespace(payload=lambda: b"plan", selected_case_ids=METHODS)
        preview = {"details": [{"category": "failures", "reason": MARK}]}
        project = self.obs.project_cases
        self.assertFalse(project(preview, plan, 1, 2)["case_evidence"])
        item = dict(test=METHODS[0], category="failures", assertion_at=1.2, terminal_at=1.3,
                    reason="13 != 17 " + MARK)
        data = dict(preview, plan_digest=digest(b"plan"), case_results={0:item},
                    start_source="supervisor.exec", ran_case_ids=[METHODS[0]])
        answer = project(data, plan, 1, 2)
        self.assertNotIn(MARK, str(answer))
        self.assertTrue(answer["failures_detail"][0]["difference"])
        for changes in (dict(plan_digest=digest(b"other")), dict(start_source="log"), dict(ran_case_ids=[]),
                        dict(scope_mismatch=True), dict(runner_error="SCOPE_CHANGED"), dict(case_results={1:item}),
                        *(dict(case_results={0:dict(item, **bad)}) for bad in (
                            dict(test=METHODS[1]), dict(assertion_at=0.9), dict(terminal_at=2),
                            dict(terminal_at=1.1), dict(assertion_at=True), dict(category="errors")))):
            with self.subTest(fields=list(changes)), self.assertRaises(self.obs.Halt):
                project(dict(data, **changes), plan, 1, 2)

    def test_real_port_and_import_fingerprints(self):
        from inspect import signature
        from agent.ports import EnvironmentPort
        from environment.catalog import CatalogManager
        from environment.sandbox.service import Sandbox
        from . import __main__ as cli
        meta = cli.fingerprint(self.root / "absent", None)
        self.assertIsNone(cli.dependencies(meta))
        for n, path in meta["imports"].items():
            self.assertEqual(meta["import_sha256"][n], digest((cli.ROOT/path).read_bytes()))
        self.assertEqual(meta["pr4_entry"], meta["pr4_declared"])
        for key in ("prepare_workspace", "build_test_catalog", "run_tests", "cleanup_workspace"):
            args = tuple(signature(getattr(EnvironmentPort, key)).parameters)
            self.assertEqual(args, tuple(signature(getattr(self.obs.Observer, key)).parameters))
            if key != "run_tests" or meta["pr4_entry"]:
                self.assertEqual(args, tuple(signature(getattr(CatalogManager, key)).parameters))
        self.assertEqual(tuple(signature(Sandbox.execute).parameters),
                         ("self", "task_id", "operation", "image_id", "execution_plan", "timeout_seconds"))

    def test_real_checkout_static_scan_and_A_rollback(self):
        from agent import TaskInitializationError
        from environment.discovery.scan import prescan, sample_evidence
        from shared import IssueInfo
        obs = self.obs.Observer()
        obs.attach(self.catalog)
        obs.repo_url, obs.issue_url = REPO, ISSUE
        obs.expected_hashes = self.remote.hashes
        issue = IssueInfo(REPO[19:], 1, "Catalog", "Request", ISSUE)
        issues = SimpleNamespace(fetch_issue=lambda url, timeout: issue)
        scanned = []

        def controlled_failure(task_id, current):
            manifest = self.ws.manifest(task_id)
            with self.ws.use_workspace(task_id) as repo:
                # Trusted B reader and AST only. Never load a target module.
                scan = prescan(repo, manifest, current)
                scanned.append((scan.status, sample_evidence(scan.structures)))
            raise RuntimeError("controlled initialization failure")

        with obs.observe(self.remote, issues), patch.object(self.catalog, "build_test_catalog", controlled_failure):
            for label in ("broken", "fixed", "wrong"):
                with self.assertRaises(TaskInitializationError) as error:
                    self.runtime(obs, issues).create_task(REPO, ISSUE, self.remote.versions[label])
                rec = obs.records[error.exception.task_id]
                self.assertEqual(error.exception.stage, "build_test_catalog")
                self.assertEqual(rec["actual_head"], self.remote.versions[label])
                self.assertEqual(rec["hashes"], self.remote.hashes[rec["actual_head"]])
                self.assertTrue(rec["cleanup"][0]["ok"])
                self.assertNotIn(rec["task_id"], obs.live)
                self.assertEqual(scanned[-1][0], "completed")
                self.assertIsNotNone(scanned[-1][1])
        self.assertFalse(self.ws.registry.current())
        self.assertIsNone(obs.block)

    def test_interrupt_and_observer_unwind(self):
        from shared import IssueInfo
        obs = self.obs.Observer()
        obs.attach(self.catalog)
        obs.repo_url, obs.issue_url = REPO, ISSUE
        issues = SimpleNamespace(fetch_issue=lambda url, timeout: IssueInfo(REPO[19:], 1, "a", "", ISSUE))
        old = sys.getprofile()
        with self.assertRaises(KeyboardInterrupt):
            with obs.observe(self.remote, issues), patch.object(
                    self.catalog, "build_test_catalog", side_effect=KeyboardInterrupt):
                try:
                    self.runtime(obs, issues).create_task(REPO, ISSUE)
                finally:
                    for tid in list(obs.live):
                        obs.close(tid)
                        obs.close(tid)
        self.assertIs(sys.getprofile(), old)
        self.assertFalse(self.ws.registry.current())
        self.assertTrue(all(c["ok"] for c in next(iter(obs.records.values()))["cleanup"]))

    def test_real_A_dispatch_observation(self):
        obs = self.obs.Observer()
        obs.attach(self.catalog)
        rt, t, source = self.contract.setup()
        obs.session(t)
        issues = SimpleNamespace(fetch_issue=None)
        with obs.observe(self.remote, issues):
            rt.run_registered_test(t, PAGE)
            rt.run_registered_test(t, PAGE)
            rt.run_registered_test(t, PAGE)
        rows = obs.records[t.task_id]["requests"]
        self.assertEqual([r["saved_index"] for r in rows], [0, 1, 2])
        self.assertEqual([r["after"]["consumed"] for r in rows], [1, 2, 2])
        self.assertEqual(rows[-1]["returned"]["reason"], "No test slot available")
        self.assertEqual(source.calls, 2)

    def test_isolation_rejects_extra_mount_and_privilege(self):
        host = dict(NanoCpus=2_000_000_000, Memory=2**30, MemorySwap=2**30, PidsLimit=128,
                    Privileged=False, CapAdd=[], CapDrop=["ALL"], SecurityOpt=["no-new-privileges"],
                    NetworkMode="none", IpcMode="none", ReadonlyRootfs=True,
                    Tmpfs={"/tmp": "rw,noexec,nosuid,nodev,size=67108864,mode=1777"})
        info = dict(HostConfig=host, Config=dict(User="65532:65532", Env=["PATH=unused"]),
                    Mounts=[dict(Destination="/workspace", RW=False, Type="bind", Source=str(self.root)),
                            dict(Destination="/workspace/.git", RW=False, Type="tmpfs")])
        self.assertTrue(self.obs.isolation(info, self.root)["ok"])
        for key, value in (("Privileged", True), ("NetworkMode", "default"), ("MemorySwap", -1),
                           ("PidsLimit", 129), ("ReadonlyRootfs", False)):
            with patch.dict(host, {key: value}):
                self.assertFalse(self.obs.isolation(info, self.root)["ok"])
        info["Mounts"].append(dict(Destination="/socket"))
        self.assertFalse(self.obs.isolation(info, self.root)["ok"])

    def test_driver_ordinary_failure_continues_but_safety_is_sticky(self):
        from . import driver
        from .__main__ import run
        from .report import Journal, verify
        from .test_judge import task

        for mode in ("ordinary", "unsafe", "interrupt"):
            called = []
            book = Journal(self.root, "local", ["F08", "F09", "F10"], {}, {})

            def controlled(instance, job):
                instance.batch_start = len(instance.records)
                instance.extra = {}
                called.append(job.name)
                if job.name == "fixed":
                    if mode == "interrupt":
                        raise KeyboardInterrupt
                    if mode == "unsafe":
                        instance.stop("受控归属冲突")
                t = task(job.name, job.name)
                if job.name == "fixed":
                    t["requests"][0]["saved_index"] = None
                instance.records[t["task_id"]] = t

            with patch.object(driver.Driver, "start_job", controlled):
                completed = run(book, True, False, None)
            book.finish(completed)
            data = verify(book.folder / "results.json")
            self.assertEqual(called[:2], ["broken", "fixed"])
            self.assertEqual(data["phase1"][7]["verdict"], "passed")
            self.assertEqual(data["phase1"][8]["verdict"], "unverified" if mode == "interrupt" else "failed")
            self.assertEqual("wrong" in called, mode == "ordinary")
            self.assertEqual(completed, mode == "ordinary")

    def test_driver_missing_pr4_cannot_reach_slot(self):
        from . import driver
        with ExitStack() as stack:
            instance = driver.Driver(SimpleNamespace(data={"fixture": {}}), stack)
            instance.pr4 = False
            with patch.object(driver, "check_slot", side_effect=AssertionError):
                with self.assertRaises(driver.Gap):
                    instance.start_job(SimpleNamespace(name="fixed", public=False, ids=("F09",)))

    def test_execution_identity_and_missing_release(self):
        from environment.sandbox.model import SandboxResult
        for bad in ("task_id", "group_id", "commit_id", "cleanup", "image_id", "absence"):
            obs = self.obs.Observer()
            rec = dict(task_id="a"*32, commit_id="b"*40, workspace_id="c"*32)
            op = dict(operation="RUN_TESTS", group_id=PAGE, image_id="sha256:"+"e"*64,
                      task_id=rec["task_id"], inspected_id="d"*64, absent_id="d"*64)
            data = {**rec, **op, "execution_id": "f"*32, "container_id": "d"*64, "cleanup": "released"}
            if bad == "absence":
                op.pop("absent_id")
            else:
                data[bad] = "other"
            message = "终止或执行位释放" if bad in ("cleanup", "absence") else "回执身份不符"
            with self.assertRaisesRegex(self.obs.Halt, message):
                obs.capture(op, rec, SandboxResult("completed", True, 0, data, {}, 17))
            self.assertIsNotNone(obs.block)

    def test_suite_method_names_and_public_client_boundary(self):
        from .driver import Driver, JOINT, RealFixture, real_environment_suite
        from .plan import FIELDS
        from tests.real_environment import RealFixture as ActualFixture
        self.assertIs(RealFixture, ActualFixture)
        self.assertEqual(tuple(RealFixture.__dataclass_fields__), FIELDS)
        suite = real_environment_suite(None, None, None)
        self.assertEqual({t._testMethodName for t in suite}, set(JOINT.values()))
        with ExitStack() as stack:
            observer = Driver(SimpleNamespace(data={"fixture": {}}), stack)
            observer.response(SimpleNamespace(status_code=200, read=lambda: b"",
                              json=lambda: {"number": 3, "title": MARK, "body": None, "html_url": ISSUE}))
            self.assertNotIn(MARK, str(observer.api))
            self.assertEqual(observer.api[1], 3)
