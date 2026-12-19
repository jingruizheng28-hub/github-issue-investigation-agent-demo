"""Explicit real Linux Docker acceptance. Only repository-owned trusted fixtures."""
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from environment.sandbox import DISCOVER, RUN_TESTS, ExecutionPlan, check_images
from environment.sandbox.docker import SLOT, DockerEngine, _run, isolation
from environment.sandbox.model import Deadline, Fault
from environment.sandbox.protocol import Transcript

from . import fixtures
from .support import PAGINATION, SOURCES, SandboxCase, WorkspaceManager, git, note


def control_deadline():
    return Deadline(time.monotonic() + 5, time.monotonic)


class DockerChecks(SandboxCase):
    def setUp(self):
        super().setUp()
        self.real_sandbox()

    def released(self, result):
        row = self.execution()
        self.assertEqual(result.data.get("cleanup"), "released", result.data)
        self.assertIsNotNone(row["released_at"])
        self.assertEqual(row["execution_id"], result.data["execution_id"])
        self.assertEqual(row["container_id"], result.data["container_id"])
        self.assertIsNone(self.engine.inspect(row["container_id"],
                                              Deadline(time.monotonic() + 3, time.monotonic)))
        note(released=row, container_absent=True)

    def test_S02_three_offline_probes(self):
        for role, image in self.sandbox.images.items():
            note(probe=asdict(image))
            self.assertTrue(image.available, role)
            self.assertEqual(image.python, "3.12.10")
            self.assertEqual(image.versions["httpx"], "0.28.1")
            self.assertFalse(image.import_errors)
        self.assertEqual(len({i.image_id for i in self.sandbox.images.values()}), 3)

    def test_S02_absent_local_tag_does_not_disable_other_images(self):
        inspect = self.engine.image
        missing = "issue-agent-bpr4/web:absent-" + uuid.uuid4().hex

        def inspect_missing(name, deadline):
            return inspect(missing if name.endswith("/web:py312-v7") else name, deadline)

        with patch.object(self.engine, "image", inspect_missing):
            statuses = check_images(self.engine)
        self.assertEqual(statuses["web"].error_code, "IMAGE_MISSING")
        self.assertTrue(statuses["general"].available and statuses["data"].available)
        note(probe_errors={k: v.error_code for k, v in statuses.items()})

    def test_S04_S05_both_operations_observe_isolation(self):
        repo = self.prepare({"sample.py": fixtures.OBSERVE})
        self.prepare({"other.py": "marker='fixture-canary-631'"}, task="other")
        (repo.parent / "host-canary").write_text("fixture-canary-631")
        before = (repo / "sample.py").read_bytes()
        inspections = []
        verify = self.engine.verify_created

        def observe(execution, path, modules, deadline):
            verify(execution, path, modules, deadline)
            info = self.engine.locate(execution, deadline)
            host = info["HostConfig"]
            selected = {k: host[k] for k in (
                "NetworkMode", "IpcMode", "Privileged", "CapDrop", "SecurityOpt", "PidsLimit",
                "ReadonlyRootfs", "Memory", "MemorySwap", "NanoCpus", "Tmpfs", "LogConfig")}
            selected["mounts"] = [{k: m[k] for k in ("Type", "RW", "Destination")}
                                  for m in info["Mounts"]]
            selected["user"] = info["Config"]["User"]
            inspections.append(selected)
            note(inspect=selected)

        self.enterContext(patch.object(self.engine, "verify_created", observe))
        self.enterContext(patch.dict(os.environ, ISSUE_AGENT_HOST_MARKER="fixture-canary-631"))
        for operation in (DISCOVER, RUN_TESTS):
            result = self.invoke(operation=operation)
            self.assertEqual(result.status, "completed", result.data)
            self.released(result)
            facts = json.loads(result.output["stdout"])
            self.assertTrue(facts["read_source"] and facts["bytecode"])
            self.assertFalse(facts["write_source"] or facts["write_root"])
            self.assertTrue(facts["tmp_fresh"] and facts["tmp_writable"])
            self.assertEqual(facts["tmp_bytes"], 64 << 20)
            self.assertEqual(facts["uid"], 65532)
            self.assertEqual(facts["gid"], 65532)
            self.assertEqual(int(facts["caps"], 16), 0)
            self.assertEqual(facts["no_new_privileges"], "1")
            self.assertEqual(facts["interfaces"], ["lo"])
            self.assertTrue(facts["loopback"])
            self.assertEqual(facts["external_errno"], 101)  # Linux ENETUNREACH
            self.assertEqual(facts["source_entries"], [".git", "sample.py"])
            self.assertFalse(facts["git_entries"] or facts["unexpected_paths"])
            self.assertFalse(facts["marker_visible"])
            self.assertEqual(set(facts["environment"]), {"HOME", "PATH", "LANG",
                             "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "PYTHONDONTWRITEBYTECODE"})
            limits = facts["cgroup"]
            quota, period = map(int, limits["cpu.max"].split())
            self.assertEqual(quota, period * 2)
            self.assertEqual(limits["memory.max"], str(1 << 30))
            self.assertEqual(limits["memory.swap.max"], "0")
            self.assertEqual(limits["pids.max"], "128")
            self.assertEqual(before, (repo / "sample.py").read_bytes())
            self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertEqual(len(inspections), 2)

    def active_worker(self, seconds, *, require_child=False):
        reached = threading.Event()
        consume = Transcript.consume

        def notify(report, line, stamp):
            consume(report, line, stamp)
            if report.facts.get("ran") and (not require_child or b"fixture-active" in report.output.out):
                reached.set()

        self.enterContext(patch.object(Transcript, "consume", notify))
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        future = pool.submit(self.invoke, seconds=seconds)
        self.assertTrue(reached.wait(6))
        return future

    def test_S05_serial_across_tasks(self):
        self.prepare({"sample.py": fixtures.SLOW})
        self.prepare({"sample.py": fixtures.PASS}, "other")
        first = self.active_worker(10)
        second = self.invoke(task="other")
        self.assertFalse(first.done())
        self.assertEqual((second.status, second.started), ("rejected", False))
        self.assertEqual(second.data["error_code"], "SANDBOX_BUSY")
        self.assertIsNone(self.execution("other"))
        self.assertEqual(first.result().status, "completed")
        self.released(first.result())
        self.assertEqual(self.invoke(task="other").status, "completed")

    def test_S07_completed_empty_skipped_dependency_and_incomplete(self):
        self.prepare({"sample.py": fixtures.PASS, "another.py": fixtures.PASS,
                      "empty.py": "import unittest", "skipped.py": fixtures.SKIP,
                      "missing.py": "import issue_agent_missing_dependency_for_fixture",
                      "incomplete.py": "import os; print('OK'); os._exit(0)"})
        ok = self.invoke(plan=ExecutionPlan(("sample", "another"), "combined"))
        self.assertEqual((ok.status, ok.started, ok.exit_code), ("completed", True, 0))
        self.assertEqual((ok.data["passed"], ok.data["ran"]), (2, 2))
        for module, n, reason in (("empty", 0, "NO_TESTS_RUN"), ("skipped", 1, "ALL_SKIPPED")):
            result = self.invoke(module)
            self.assertEqual((result.status, result.started, result.exit_code), ("completed", True, 0))
            self.assertEqual(result.data["reason"], reason)
            self.assertEqual((result.data["ran"], result.data["skipped"], result.data["passed"]),
                             (n, n, 0))
        for operation in (DISCOVER, RUN_TESTS):
            missing = self.invoke("missing", operation=operation)
            self.assertEqual((missing.status, missing.started, missing.exit_code), ("error", True, 2))
            self.assertEqual(missing.data["error_code"], "DEPENDENCY_MISSING")
            self.assertEqual(missing.data["load_issues"][0]["module"], "missing")
            self.assertNotIn("ran", missing.data)
        silent = self.invoke("incomplete")
        self.assertEqual((silent.status, silent.started, silent.exit_code), ("error", True, 0))
        self.assertEqual(silent.data["error_code"], "RESULT_INCOMPLETE")
        self.assertNotIn("ran", silent.data)

    def test_S07_only_container_tmpfs_exhausted(self):
        repo = self.prepare({"sample.py": fixtures.TMP_FULL})
        result = self.invoke()
        self.assertEqual((result.status, result.started, result.exit_code), ("error", True, 2))
        self.assertEqual(result.data["error_code"], "RESOURCE_LIMIT")
        self.assertEqual((result.data["errors"], result.data["failures"]), (1, 0))
        self.assertIn("ENOSPC", result.data["details"][0]["reason"])
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.released(result)

    def test_S08_kill_container_and_child(self):
        self.prepare({"sample.py": fixtures.WAIT})
        future = self.active_worker(5, require_child=True)
        cid = self.execution()["container_id"]
        processes = _run(["top", cid, "-eo", "pid,ppid,comm"],
                         Deadline(time.monotonic() + 2, time.monotonic)).decode().splitlines()
        note(running_processes=processes)
        self.assertGreaterEqual(sum("python" in line for line in processes), 3)
        result = future.result(timeout=8)
        self.assertIn("fixture-active", result.output["stdout"])
        self.assertEqual((result.status, result.started, result.exit_code),
                         ("timed_out", True, None), result.data)
        self.assertEqual(result.data["ran"], 1)
        self.assertFalse(result.data["counts_complete"])
        self.assertEqual(result.data["stage"], "run")
        self.released(result)
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sandbox_executions").fetchone()[0], 1)

    def test_R1_deadline_survives_first_cleanup_query_failure(self):
        path = self.prepare({"sample.py": fixtures.WAIT})
        identity = self.engine.identity
        calls = []

        def fail_once(deadline):
            calls.append(time.monotonic())
            if len(calls) == 2:
                raise Fault("ENGINE_OFFLINE", "first cleanup query offline")
            return identity(deadline)

        start = time.monotonic()
        with patch.object(self.engine, "identity", fail_once), patch.object(
                self.engine, "start", wraps=self.engine.start) as starts:
            future = self.active_worker(5, require_child=True)
            cid = self.execution()["container_id"]
            processes = _run(["top", cid, "-eo", "pid,ppid,comm"], control_deadline())
            self.assertGreaterEqual(processes.count(b"python"), 3)
            note(running_processes=processes.decode().splitlines())
            result = future.result(timeout=8)
            starts.assert_called_once()
        self.assertEqual((result.status, result.started, result.exit_code), ("timed_out", True, None))
        self.assertEqual(result.data["cleanup_warning"], "ENGINE_OFFLINE")
        row = self.execution()
        self.assertEqual(row["execution_id"], result.data["execution_id"])
        self.assertIsNone(row["released_at"])
        for offset in (5, 7.1):
            time.sleep(max(0, start + offset - time.monotonic()))
            state = self.engine.locate(row, control_deadline())["State"]
            note(at_ms=round((time.monotonic() - start) * 1000), starts=starts.call_count,
                 pid=state["Pid"], running=state["Running"], exit=state["ExitCode"],
                 finished=state["FinishedAt"], protected=path.exists())
            self.assertEqual((state["Running"], state["Pid"], state["ExitCode"]), (False, 0, 124))
            self.assertTrue(path.exists())
        self.manager.cleanup_workspace("fixture")
        self.assertIsNone(self.engine.inspect(cid, control_deadline()))
        self.assertFalse(path.exists())
        note(released=self.execution(), container_absent=True)

    def test_S08_actual_start_with_observation_lost(self):
        self.prepare({"sample.py": fixtures.WAIT})
        observed = []

        def lose_response(cid, transcript, startup, end):
            transcript.started = None
            # A real start without attach. Only this fixture observes daemon state;
            # the caller gets no supervisor frames and cannot infer worker startup.
            _run(["start", cid], startup)
            observed.append(self.engine.inspect(cid, startup)["State"]["Running"])
            raise OSError("injected channel loss")

        with patch.object(self.engine, "start", side_effect=lose_response) as start:
            result = self.invoke()
            start.assert_called_once()
        self.assertEqual(observed, [True])
        self.assertEqual((result.status, result.started, result.exit_code), ("error", None, None))
        self.assertEqual(result.data["error_code"], "STARTUP_STATE_UNKNOWN")
        self.assertEqual(result.data["verification"], "inspect_inconclusive")
        self.assertNotIn("ran", result.data)
        self.released(result)
        self.assertIsNone(self.execution()["started"])
        note(start_requests=1, container_was_running=True)

    def test_S09_large_stdout_stderr_cannot_override_report(self):
        self.prepare({"sample.py": fixtures.LOUD})
        result = self.invoke()
        self.assertEqual((result.status, result.started, result.exit_code), ("completed", True, 1))
        self.assertEqual((result.data["ran"], result.data["failures"]), (1, 1))
        self.assertEqual(result.data["details"][0]["reason"], "still an assertion")
        self.assertTrue(result.output["truncated"])
        self.assertIn("OK", result.output["stdout"])
        self.assertIn("critical diagnostic tail", result.output["stderr"])
        self.assertEqual(sum(len(result.output[k].encode()) for k in ("stdout", "stderr")), 1 << 20)
        self.released(result)

    def test_S10_completed_pagination_remove_failure_and_close(self):
        path = self.pagination()
        failure = Fault("CLEANUP_UNCONFIRMED", "injected removal failure")
        with patch.object(self.engine, "remove", side_effect=failure) as remove:
            result = self.invoke(plan=ExecutionPlan(("check_pagination",), "pagination_repro"))
            remove.assert_called_once()
        self.assertEqual((result.status, result.started, result.exit_code), ("completed", True, 1))
        self.assertEqual((result.data["ran"], result.data["failures"]), (2, 2))
        self.assertEqual(result.data["cleanup_warning"], "CLEANUP_UNCONFIRMED")
        pending = self.execution()
        self.assertIsNone(pending["released_at"])
        self.assertEqual(pending["status"], "completed")
        self.assertTrue(path.exists())
        self.assertIsNotNone(self.engine.locate(pending, control_deadline()))
        self.manager.cleanup_workspace("fixture")
        self.manager.cleanup_workspace("fixture")
        self.assertTrue(self.db.archived("fixture"))
        self.assertFalse(path.parent.exists())
        self.assertIsNone(self.engine.locate(pending, control_deadline()))
        released = self.execution()
        self.assertIsNotNone(released["released_at"])
        self.assertEqual((released["status"], released["exit_code"]), ("completed", 1))
        note(before_retry=pending, after_retry=released, history="cleaned")

    def test_S10_create_acknowledgement_lost_recover_by_execution_label(self):
        self.prepare()
        create = self.engine.create
        seen = []

        def drop_reply(*args):
            seen.append(create(*args))
            raise OSError("dropped create response")

        with patch.object(self.engine, "create", drop_reply), patch.object(self.engine, "start") as start:
            result = self.invoke()
            start.assert_not_called()
        self.assertEqual((result.status, result.started, result.exit_code), ("error", False, None))
        self.assertEqual(result.data["stage"], "create")
        self.assertEqual(seen, [result.data["container_id"]])
        self.assertTrue(result.data["container_created"])
        self.released(result)
        note(recovered_via_label=seen[0], start_requests=0)

    def unrelated(self):
        args = isolation()
        name = "bpr2-control-" + uuid.uuid4().hex
        args[args.index(SLOT)] = name
        cid = _run(["run", "--detach", "--rm", *args, self.general, "-I", "-B",
                    "-c", "import time;time.sleep(90)"], control_deadline()).decode()

        def release():
            info = self.engine.inspect(cid, control_deadline())
            if info is not None:
                self.assertEqual(info["Name"], "/" + name)
                self.assertEqual(info["Id"], cid)
                self.engine.remove(cid, control_deadline())
            note(control_removed=cid)

        self.addCleanup(release)
        return cid

    def test_S10_process_crash_protected_before_startup_then_recovered(self):
        active = self.prepare({"sample.py": fixtures.PASS}, task="live")
        control = self.unrelated()
        child = subprocess.run([sys.executable, "-B", "-m", "tests.sandbox.interrupt",
                                str(self.root)], timeout=50)
        self.assertEqual(child.returncode, 73)
        pending = self.execution("interrupted")
        self.assertEqual(pending["phase"], "running")
        self.assertEqual(pending["started"], 1)
        self.assertEqual(pending["verification"], "supervisor.exec")
        self.assertIsNone(pending["released_at"])
        path = Path(self.db.get("interrupted")["workspace_path"])
        self.assertTrue(self.engine.locate(pending, control_deadline())["State"]["Running"])
        note(abrupt_exit=child.returncode, pending=pending, worker_running=True, control=control)
        with patch.object(DockerEngine, "identity", side_effect=Fault("ENGINE_OFFLINE", "offline")):
            offline = WorkspaceManager(self.config)
            offline.startup_check()
        guarded = self.execution("interrupted")
        self.assertTrue((path / "sample.py").exists())
        self.assertFalse(self.db.archived("interrupted"))
        self.assertIsNone(guarded["released_at"])
        self.assertEqual(guarded["cleanup_error"], "ENGINE_OFFLINE")
        self.assertEqual(guarded["started"], 1)
        self.assertEqual(guarded["failure_stage"], "running")
        self.assertTrue(self.engine.locate(pending, control_deadline())["State"]["Running"])
        self.assertEqual(self.invoke(task="live").data["error_code"], "SANDBOX_BUSY")
        note(offline=guarded, workspace_protected=True)
        restarted = WorkspaceManager(self.config)
        restarted.startup_check()
        restarted.cleanup_workspace("interrupted")
        self.assertIsNone(self.engine.locate(pending, control_deadline()))
        self.assertFalse(path.parent.exists())
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT task_id FROM workspace_history").fetchall()[0][0],
                             "interrupted")
            self.assertEqual(db.execute("SELECT count(*) FROM workspace_history").fetchone()[0], 1)
        self.assertTrue(self.engine.inspect(control, control_deadline())["State"]["Running"])
        with self.manager.use_workspace("live") as repo:
            self.assertEqual(repo, active)
            self.assertEqual((repo / "sample.py").read_text(), fixtures.PASS)
        note(recovered=self.execution("interrupted"), history_rows=1, control_running=True,
             original_still_active=True, container_absent=True)

    def test_S06_pagination_two_independent_containers(self):
        repo = self.pagination()
        sha = git(repo, "rev-parse", "HEAD")
        self.assertEqual({p.name for p in repo.iterdir()}, {".git", *SOURCES})
        starts = self.enterContext(patch.object(self.engine, "start", wraps=self.engine.start))
        discover = self.invoke("check_pagination", operation=DISCOVER)
        self.assertEqual((discover.status, discover.started, discover.exit_code),
                         ("completed", True, 0), discover.data)
        self.assertEqual(discover.data["discovered"], 2)
        self.assertNotIn("ran", discover.data)
        self.assertEqual([s.rsplit(".", 1)[-1] for s in discover.data["test_ids"]],
                         ["test_first_page", "test_second_page"])
        self.assertEqual(starts.call_count, 1)
        self.released(discover)
        run = self.invoke(plan=ExecutionPlan(("check_pagination",), "pagination_repro"))
        self.assertEqual((run.status, run.started, run.exit_code), ("completed", True, 1), run.data)
        self.assertEqual((run.data["ran"], run.data["failures"], run.data["errors"]), (2, 2, 0))
        self.assertEqual(run.data["group_id"], "pagination_repro")
        self.assertEqual(len(run.data["details"]), 2)
        for detail in run.data["details"]:
            self.assertIn("HTTP 422", detail["reason"])
            self.assertIn('"missing":"limit"', detail["reason"])
        self.assertIn("page=2&page_size=3", run.data["details"][1]["reason"])
        self.assertNotEqual(run.data["container_id"], discover.data["container_id"])
        self.assertEqual([c.args[0] for c in starts.call_args_list],
                         [discover.data["container_id"], run.data["container_id"]])
        for result in (discover, run):
            self.assertEqual(result.data["commit_id"], sha)
            self.assertEqual(result.data["workspace_id"], repo.parent.name)
            self.assertEqual(result.data["image_id"], self.general)
            self.assertEqual(result.data["start_source"], "supervisor.exec")
        note(discovery_starts=1, group_starts=starts.call_count - 1, sample_head=sha)
        self.released(run)
        self.assertEqual(git(repo, "rev-parse", "HEAD"), sha)
        for name in SOURCES:
            self.assertEqual((repo / name).read_bytes(), (PAGINATION / name).read_bytes())

    def test_R4_redaction_before_both_limits(self):
        marker = "BPR2_FICTITIOUS_VALUE"
        self.prepare({"sample.py": """
import sys, unittest

class Diagnostics(unittest.TestCase):
    def test_short(self):
        print("password=" + "BPR2_FICTITIOUS_VALUE")
        print("api_key=BPR2_FICTITIOUS_VALUE", file=sys.stderr)
        self.fail("secret=BPR2_FICTITIOUS_VALUE")

    def test_long(self):
        for stream in (sys.stdout, sys.stderr):
            stream.write("x" * 16380 + "auth")
            stream.flush()
            stream.write("orization: Bearer " + "a" * 1100000 + "BPR2_FICTITIOUS_VALUE\\n")
            print("key error retained", file=stream)
        self.fail("password=" + "a" * 560 + "BPR2_FICTITIOUS_VALUE")

    def test_boundary(self):
        self.fail("api_key=" + "b" * 488 + "BPR2_FICTITIOUS_VALUE")
"""})
        result = self.sandbox.execute("fixture", RUN_TESTS, self.general,
                                      ExecutionPlan(("sample",), "redaction"), 15)
        self.assertFalse(marker in json.dumps(asdict(result)))
        self.assertEqual((result.status, result.exit_code, result.data["failures"]), ("completed", 1, 3))
        reasons = [detail["reason"] for detail in result.data["details"]]
        self.assertEqual(len(reasons), 3)
        self.assertTrue(all("[redacted]" in text for text in reasons))
        self.assertTrue(result.output["truncated"])
        sizes = {}
        for stream in ("stdout", "stderr"):
            self.assertIn("[redacted]", result.output[stream])
            self.assertIn("key error retained", result.output[stream])
            sizes[stream] = len(result.output[stream].encode())
        self.assertLessEqual(sum(sizes.values()), 1 << 20)
        self.released(result)
        note(details=reasons, marker_visible=False, retained_bytes=sizes, truncated=True,
             key_error_retained=True, timings=result.data["timings_ms"])

    def test_R5_method_subtest_and_module_skips(self):
        skipped = """
import unittest
class Cases(unittest.TestCase):
    def test_subtests(self):
        for n in range(2):
            with self.subTest(n=n):
                self.skipTest("optional")
"""
        self.prepare({
            "sample.py": skipped,
            "mixed.py": skipped + "    def test_ok(self): pass\n",
            "partial.py": skipped + "        with self.subTest(n=2): pass\n",
            "module_skip.py": "import unittest\nraise unittest.SkipTest('optional module')",
            "setup_skip.py": fixtures.PASS + "\ndef setUpModule(): raise unittest.SkipTest('setup')",
            "ok_case.py": fixtures.PASS,
            "missing.py": "import missing_fixture_dependency",
        })
        for module, passed, skipped_count, partial, reason in (
            ("mixed", 1, 1, 0, None), ("sample", 0, 1, 0, "ALL_SKIPPED"),
            ("partial", 0, 0, 1, None), ("module_skip", 0, 0, 0, "ALL_SKIPPED"),
            ("setup_skip", 0, 0, 0, "ALL_SKIPPED"),
        ):
            with self.subTest(module=module):
                result = self.invoke(module)
                self.assertEqual((result.status, result.started, result.exit_code), ("completed", True, 0))
                data = result.data
                self.assertEqual((data["passed"], data["skipped"], data["partial"], data.get("reason")),
                                 (passed, skipped_count, partial, reason))
                self.assertEqual(data["ran"], passed + skipped_count + partial)
                self.assertEqual(data["subtests_skipped"], 2 if data["ran"] else 0)
                self.assertEqual(data["subtests_passed"], partial)
                self.assertEqual(data["fixtures_skipped"], int(module == "setup_skip"))
                self.assertEqual(data["skipped_modules"], ["module_skip"] if module == "module_skip" else [])
        discover = self.invoke("module_skip", operation=DISCOVER)
        self.assertEqual(discover.status, "completed")
        self.assertEqual(discover.data["skipped_modules"], ["module_skip"])
        self.assertEqual(discover.data["load_issues"], [])
        combined = self.invoke(plan=ExecutionPlan(("module_skip", "ok_case"), "mixed_modules"))
        self.assertEqual((combined.status, combined.data["ran"], combined.data["passed"]), ("completed", 1, 1))
        self.assertNotIn("reason", combined.data)
        missing = self.invoke(plan=ExecutionPlan(("module_skip", "missing"), "missing_module"))
        self.assertEqual((missing.status, missing.data["error_code"]), ("error", "DEPENDENCY_MISSING"))

    def test_R3B_real_create_and_remove_replies_lost(self):
        path = self.prepare()
        created, removed, lookups = [], [], []
        locate = DockerEngine.locate

        def trace(engine, row, deadline):
            lookups.append(row["container_id"])
            return locate(engine, row, deadline)

        def lose_replies(args, deadline, **options):
            if args[:3] == ["container", "rm", "--force"]:
                self.assertEqual(created, [args[-1]])
                self.assertEqual(self.execution()["container_id"], args[-1])
                _run(args, deadline, **options)
                removed.append(args[-1])
                raise OSError("dropped removal reply")
            value = _run(args, deadline, **options)
            if args[0] == "create":
                created.append(value.decode("ascii"))
                raise OSError("dropped create reply")
            return value

        with patch("environment.sandbox.docker._run", side_effect=lose_replies), \
                patch.object(DockerEngine, "locate", trace), patch.object(DockerEngine, "start") as start:
            result = self.invoke()
            self.assertEqual((result.status, result.started, result.exit_code), ("error", False, None))
            self.assertEqual(result.data["cleanup_warning"], "CLEANUP_UNCONFIRMED")
            cid, = created
            self.assertEqual(removed, [cid])
            self.assertEqual(result.data["container_id"], cid)
            pending = self.execution()
            self.assertEqual(pending["container_id"], cid)
            self.assertIsNone(pending["released_at"])
            self.assertTrue(pending["create_pending"] and path.exists())
            self.assertIsNone(self.engine.inspect(cid, control_deadline()))
            self.manager.cleanup_workspace("fixture")
            self.assertTrue(self.db.archived("fixture") and not path.exists())
            closed = self.execution()
            self.assertEqual(closed["container_id"], cid)
            self.assertTrue(closed["released_at"])
            self.assertFalse(closed["create_pending"])
            self.assertIsNone(closed["cleanup_error"])
            restarted = WorkspaceManager(self.config)
            restarted.startup_check()
            restarted.cleanup_workspace("fixture")
            self.assertEqual(self.execution(), closed)
            self.assertEqual(lookups, [None, cid])
            self.assertEqual(removed, [cid])
            start.assert_not_called()
        note(created=created, removed=removed, starts=start.call_count, pending=pending,
             closed=closed, lookup_ids=lookups, container_absent=True, queries_after_close=0)
