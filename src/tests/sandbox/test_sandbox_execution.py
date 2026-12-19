"""Controlled Docker boundary. Actual task leases, Git checkouts, SQLite and PR1 cleanup."""
import base64
import json
import math
import os
import sqlite3
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from environment.registry import Registry
from environment.sandbox import DISCOVER, RUN_TESTS, ExecutionPlan, Sandbox
from environment.sandbox.docker import DockerEngine, EXECUTION, SLOT, WORKSPACE
from environment.sandbox.images import Image, ROLES, check_images
from environment.sandbox.model import Fault
from environment.sandbox.protocol import Output

from .support import EnvironmentOperationError, SandboxCase, WorkspaceManager, note

IMAGES = {r: Image(r, "sha256:" + str(n) * 64) for n, r in enumerate(ROLES, 1)}


class ControlledEngine:
    """Simulate the daemon and monotonic elapsed time, including lost acknowledgements."""

    def __init__(self):
        self.now = 0.0
        self.calls = []
        self.created = None
        self.create_delay = self.start_delay = self.run_delay = self.remove_delay = 0
        self.mode = "complete"
        self.limits = []
        self.offline = False
        self.missing = False
        self.refuse_remove = False
        self.engine_id = "mock-engine"

    def wait(self, delay, limit):
        self.now += min(delay, limit.remaining())
        limit.check()

    def identity(self, deadline):
        deadline.check()
        if self.offline:
            raise Fault("ENGINE_OFFLINE", "Local engine unavailable")
        return self.engine_id

    def image(self, name, deadline):
        if self.missing:
            raise Fault("IMAGE_MISSING", "Prebuilt image unavailable")
        return {"Id": name}

    def create(self, execution, repo, modules, deadline):
        self.calls.append("create")
        self.wait(self.create_delay, deadline)
        self.created = {"Id": "c" * 64, "State": {"Status": "created"}}
        return self.created["Id"]

    def verify_created(self, execution, repo, modules, deadline):
        self.calls.append("verify")
        deadline.check()

    def locate(self, execution, deadline):
        self.calls.append("inspect")
        deadline.check()
        return self.created

    def start(self, cid, report, startup, end):
        self.calls.append("start")
        report.started = None
        self.wait(self.start_delay, startup)
        if self.mode == "refused":
            report.consume(b"N\n", self.now)
            return
        if self.mode in ("disconnect", "denied"):
            if self.mode == "denied":
                self.created["State"].update(Error="not started", StartedAt="0001-01-01T00:00:00Z")
            raise OSError("TOKEN=never-persist-this-value")
        report.consume(b"B\n", self.now)
        self.limits.append(end.remaining())
        self.wait(self.run_delay, end)
        events = [dict(kind="loaded", discovered=1, load_issues=[], ids_truncated=False)]
        final = dict(kind="done", error=None)
        if report.operation == RUN_TESTS:
            final.update(ran=1, passed=1, failures=0, errors=0, skipped=0,
                         expected_failures=0, unexpected_successes=0)
        payload = "".join(json.dumps(e) + "\n" for e in [*events, final])
        report.consume(b"F" + base64.b64encode(payload.encode()) + b"\n", self.now)
        report.consume(b"XMA==\n", self.now)

    def remove(self, verified_id, deadline):
        self.calls.append("remove")
        self.wait(self.remove_delay, deadline)
        if self.refuse_remove:
            raise Fault("CLEANUP_UNCONFIRMED", "simulated")
        self.created = None


class ControlledChecks(SandboxCase):
    def setUp(self):
        super().setUp()
        self.engine = ControlledEngine()
        self.ledger = self.manager.executions
        self.ledger.engine = self.engine
        self.ledger.clock = lambda: self.engine.now
        with patch("environment.sandbox.service.check_images", return_value=IMAGES):
            self.sandbox = Sandbox(self.manager)
        self.general = IMAGES["general"].image_id
        self.addCleanup(self.restore_engine)

    def restore_engine(self):
        self.ledger.remaining = None
        self.engine.remove_delay = 0
        self.engine.refuse_remove = self.engine.offline = False
        self.engine.engine_id = "mock-engine"

    def test_S02_independent_missing_image_dependency_and_engine(self):
        def probe(engine, role, deadline):
            if role == "web":
                raise Fault("IMAGE_MISSING", "missing")
            return IMAGES[role]

        with patch("environment.sandbox.images._check", side_effect=probe):
            partial = check_images(self.engine)
        self.assertTrue(partial["general"].available and partial["data"].available)
        self.assertEqual(partial["web"].error_code, "IMAGE_MISSING")
        self.engine.offline = True
        offline = check_images(self.engine)
        self.assertTrue(all(i.error_code == "ENGINE_OFFLINE" for i in offline.values()))
        self.engine.offline = False
        self.prepare()
        broken = Image("general", self.general, error_code="DEPENDENCY_MISSING")
        with patch.dict(self.sandbox.images, general=broken):
            result = self.invoke()
        self.assertEqual((result.status, result.started, result.data["error_code"]),
                         ("error", False, "DEPENDENCY_MISSING"))
        self.assertFalse(self.engine.calls)
        note(partial={r: i.error_code for r, i in partial.items()},
             offline={r: i.error_code for r, i in offline.items()})

    def test_S03_invalid_operation_plan_and_time_do_not_create(self):
        self.prepare()
        for kwargs in (
            {"operation": "SHELL"}, {"operation": []}, {"plan": ["python", "-c", "print(1)"]},
            {"plan": ExecutionPlan(("sample",), "x;Other")},
            {"plan": ExecutionPlan(("sample",), "group"), "operation": DISCOVER},
            {"plan": ExecutionPlan(("sample",))}, {"plan": ExecutionPlan((), "group")},
            {"plan": ExecutionPlan(("sample", "sample"), "group")},
            {"module": "../escape"}, {"module": "folder\\outside"}, {"module": "/tmp/file"},
            {"module": "--help"}, {"module": "missing"}, {"module": "sample\nprint()"},
            {"image_id": "latest"}, {"image_id": "sha256:" + "f" * 64},
            {"seconds": 0}, {"seconds": -1}, {"seconds": math.nan}, {"seconds": math.inf},
            {"seconds": True}, {"task": "not-registered"},
        ):
            with self.subTest(case=kwargs):
                result = self.invoke(**kwargs)
                self.assertEqual((result.status, result.started, result.exit_code),
                                 ("rejected", False, None))
                self.assertNotIn("ran", result.data)
        self.assertFalse(self.engine.calls)
        self.assertIsNone(self.execution())

    def test_S03_reject_reparse_point_module(self):
        repo = self.prepare()
        (self.root / "external.py").write_text("raise AssertionError('host must not run')")
        link = repo / "outside"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.root), str(link))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(self.root, target_is_directory=True)
            self.addCleanup(link.unlink)
        result = self.invoke("outside.external")
        self.assertEqual(result.data["error_code"], "INVALID_PLAN")
        normal = self.invoke("sample")
        self.assertEqual(normal.data["error_code"], "INVALID_MOUNT")
        self.assertFalse(self.engine.calls)

    def test_S03_mount_cannot_expose_foreign_repo_or_hard_link(self):
        repo = self.prepare()
        other = self.prepare(task="other")
        source = other / "sample.py"
        original = source.read_bytes()
        shortcut = repo / "unrelated.txt"
        shortcut.hardlink_to(source)
        try:
            self.assertEqual(self.invoke().data["error_code"], "INVALID_MOUNT")
        finally:
            shortcut.unlink()
        misplaced = repo / "misplaced"
        other.rename(misplaced)
        try:
            result = self.invoke()
            self.assertEqual((result.status, result.started), ("rejected", False))
            self.assertEqual(result.data["error_code"], "INVALID_MOUNT")
            self.assertEqual((misplaced / "sample.py").read_bytes(), original)
            self.assertFalse(self.engine.calls)
        finally:
            misplaced.rename(other)
        self.assertEqual(source.read_bytes(), original)
        note(foreign_owner_preserved=True, engine_calls=self.engine.calls)

    def test_S03_offline_or_deleted_image_no_host_fallback(self):
        self.prepare({"sample.py": "raise AssertionError('must never be imported')"})
        for flag, code in (("offline", "ENGINE_OFFLINE"), ("missing", "IMAGE_MISSING")):
            with patch.object(self.engine, flag, True):
                result = self.invoke()
            self.assertEqual((result.status, result.started, result.exit_code), ("error", False, None))
            self.assertEqual(result.data["error_code"], code)
        self.assertFalse(self.engine.calls)

    def test_S03_directory_changed_between_create_and_start(self):
        repo = self.prepare()
        original = repo.parent / "saved"

        def swap(*args):
            repo.rename(original)
            repo.mkdir()
            (repo / ".git").mkdir()

        try:
            with patch.object(self.engine, "verify_created", swap):
                result = self.invoke()
            self.assertEqual((result.status, result.started), ("error", False))
            self.assertEqual(result.data["error_code"], "INVALID_MOUNT")
            self.assertNotIn("start", self.engine.calls)
            self.assertEqual(result.data["cleanup"], "released")
        finally:
            if original.exists():
                (repo / ".git").rmdir()
                repo.rmdir()
                original.rename(repo)

    def test_S03_image_pin_survives_new_sandbox(self):
        self.prepare()
        self.assertEqual(self.invoke(operation=DISCOVER).status, "completed")
        with patch("environment.sandbox.service.check_images", return_value=IMAGES):
            self.sandbox = Sandbox(self.manager)
        denied = self.invoke(image_id=IMAGES["data"].image_id)
        self.assertEqual((denied.status, denied.started), ("rejected", False))
        self.assertEqual(denied.data["error_code"], "IMAGE_CHANGED")
        self.assertEqual(self.engine.calls.count("start"), 1)

    def test_S08_start_negative_evidence_and_disconnect_unknown(self):
        self.prepare()
        for mode, expected in (("refused", False), ("denied", False), ("disconnect", None)):
            self.engine.calls.clear()
            self.engine.mode = mode
            result = self.invoke()
            self.assertEqual(result.status, "error")
            self.assertIs(result.started, expected)
            self.assertIsNone(result.exit_code)
            self.assertEqual(result.data["stage"], "start")
            self.assertEqual(self.engine.calls.count("start"), 1)
            self.assertEqual(result.data["cleanup"], "released")
            self.assertNotIn("never-persist", str(result) + str(self.execution()))
            if expected is None:
                self.assertEqual(result.data["error_code"], "STARTUP_STATE_UNKNOWN")
                self.assertEqual(self.execution()["verification"], "inspect_inconclusive")
                self.assertIsNone(self.execution()["started"])
            note(mode=mode, calls=self.engine.calls)

    def test_S08_deadline_spans_create_start_and_run(self):
        self.prepare()
        self.engine.create_delay = 1.5
        self.engine.start_delay = 0.5
        self.engine.run_delay = 50
        self.engine.remove_delay = 0.25
        for op, supplied, maximum in ((RUN_TESTS, 5, 5), (RUN_TESTS, 100, 15), (DISCOVER, 100, 10)):
            result = self.invoke(operation=op, seconds=supplied)
            self.assertEqual((result.status, result.started, result.exit_code),
                             ("timed_out", True, None))
            self.assertEqual(result.duration_ms, maximum * 1000 + 250)
            self.assertEqual(self.engine.limits[-1], maximum - 2)
            self.assertEqual(result.data["timings_ms"]["run"], (maximum - 2) * 1000)
            self.assertEqual(result.data["timings_ms"]["cleanup"], 250)
        self.assertEqual(self.engine.calls.count("start"), 3)
        note(worker_remaining=self.engine.limits)

    def test_S08_start_budget_is_combined_and_may_be_shorter_than_five(self):
        self.prepare()
        self.engine.create_delay = 6
        for supplied, cap in ((10, 5), (1.25, 1.25)):
            result = self.invoke(seconds=supplied)
            self.assertEqual((result.status, result.started, result.exit_code), ("error", False, None))
            self.assertEqual(result.duration_ms, 1000 * cap)
            self.assertEqual(result.data["stage"], "create")
            self.assertEqual(result.data["cleanup_warning"], "CREATE_UNCONFIRMED")
            self.ledger.recover(self.db.get("fixture"), startup=False)
        self.assertNotIn("start", self.engine.calls)
        self.engine.create_delay = 4
        self.engine.start_delay = 2
        result = self.invoke()
        self.assertEqual((result.status, result.started, result.exit_code), ("error", None, None))
        self.assertEqual(result.duration_ms, 5000)
        self.assertEqual(result.data["error_code"], "STARTUP_STATE_UNKNOWN")
        self.assertEqual(self.engine.calls.count("start"), 1)

    def test_S08_cleanup_uses_actual_remaining_and_preserves_result(self):
        self.prepare()
        self.engine.remove_delay = 5
        for available, cap in ((12, 2), (0.5, 0.5), (0, 0)):
            self.ledger.remaining = lambda task: available
            result = self.invoke()
            self.assertEqual(result.duration_ms, cap * 1000)
            self.assertEqual((result.status, result.started, result.exit_code), ("completed", True, 0))
            self.assertEqual(result.data["cleanup_warning"], "TIME_LIMIT")
            self.assertIsNone(self.execution()["released_at"])
            self.ledger.remaining = None
            self.engine.remove_delay = 0
            self.ledger.recover(self.db.get("fixture"), startup=False)
            self.engine.remove_delay = 5

    def test_S09_multibyte_boundary_stays_bounded(self):
        for limit in range(1, 32):
            output = Output(limit)
            output.append(b"O", "长输出".encode() * 50)
            output.append(b"E", b"bad utf-8 \xff" + "尾部".encode())
            saved = output.value()
            self.assertTrue(saved["truncated"])
            self.assertLessEqual(sum(len(saved[k].encode()) for k in ("stdout", "stderr")), limit)
        note(multibyte_limits=[1, 31])

    def test_S10_unknown_and_unconfirmed_keep_distinct_diagnostics(self):
        path = self.prepare()
        self.engine.mode = "disconnect"
        self.engine.refuse_remove = True
        result = self.invoke()
        self.assertIsNone(result.started)
        self.assertEqual(result.data["error_code"], "STARTUP_STATE_UNKNOWN")
        self.assertEqual(result.data["cleanup_warning"], "CLEANUP_UNCONFIRMED")
        self.assertEqual(self.invoke().data["error_code"], "SANDBOX_BUSY")
        self.assertEqual(self.engine.calls.count("start"), 1)
        self.engine.refuse_remove = False
        self.engine.engine_id = "different-daemon"
        with self.assertRaisesRegex(Exception, "ENGINE_CHANGED"):
            self.manager.cleanup_workspace("fixture")
        self.assertTrue(path.is_dir())
        self.assertFalse(self.db.archived("fixture"))
        self.assertIsNone(self.execution()["released_at"])
        self.engine.engine_id = "mock-engine"
        self.manager.cleanup_workspace("fixture")
        self.assertTrue(self.db.archived("fixture"))
        self.assertIsNone(self.execution()["started"])
        note(record=self.execution())

    def test_S10_late_creation_after_initial_empty_lookup(self):
        path = self.prepare()
        self.engine.create_delay = 6
        result = self.invoke()
        self.assertEqual((result.status, result.started), ("error", False))
        self.assertIsNone(self.execution()["released_at"])
        self.assertTrue(path.is_dir())
        self.assertNotIn("start", self.engine.calls)
        self.engine.created = {"Id": "c" * 64, "State": {"Status": "created"}}
        self.manager.cleanup_workspace("fixture")
        self.assertEqual(self.engine.calls.count("remove"), 1)
        self.assertIsNotNone(self.execution()["released_at"])
        self.assertTrue(self.db.archived("fixture"))
        note(late_container_removed=True)

    def test_S10_mismatched_identity_never_removed(self):
        self.prepare()
        self.engine.refuse_remove = True
        result = self.invoke()
        self.assertEqual(result.status, "completed")
        row = self.execution()
        engine = DockerEngine()
        self.ledger.engine = engine
        info = {"Id": row["container_id"], "Name": "/" + SLOT, "Image": row["image_id"],
                "Config": {"Labels": {EXECUTION: row["execution_id"], WORKSPACE: "foreign"}}}
        try:
            with patch.object(engine, "identity", return_value=row["engine_id"]), patch.object(
                    engine, "inspect", return_value=info), patch.object(engine, "remove") as remove:
                with self.assertRaisesRegex(Exception, "OWNERSHIP_UNKNOWN"):
                    self.manager.cleanup_workspace("fixture")
                remove.assert_not_called()
                self.assertIsNone(self.execution()["released_at"])
                self.assertFalse(self.db.archived("fixture"))
                note(removals=remove.call_count, cleanup_error=self.execution()["cleanup_error"])
        finally:
            self.ledger.engine = self.engine

    def locked_result(self, mode, persistent=False):
        self.engine.mode = mode
        original = self.ledger.update
        conflicts = []
        with ExitStack() as locks:
            def contend(row, **fields):
                if fields.get("phase") != "finished" or conflicts:
                    return original(row, **fields)
                locks.enter_context(self.db.transaction(write=True))
                try:
                    return original(row, **fields)
                except sqlite3.OperationalError as exc:
                    conflicts.append(exc.sqlite_errorname)
                    raise
                finally:
                    if not persistent:
                        locks.close()

            with patch.object(self.ledger, "update", side_effect=contend):
                result = self.invoke()
            self.assertEqual(conflicts, ["SQLITE_BUSY"])
            self.assertIn("record_warning", result.data)
            self.assertEqual(result.data["cleanup"], "pending" if persistent else "released")
            self.assertEqual(self.engine.calls.count("remove"), 1)
            self.assertIsNone(self.engine.created)
            self.assertEqual(self.execution()["released_at"] is None, persistent)
            note(write_conflicts=conflicts, persistent=persistent, before_close=self.execution())
        return result

    def check_result_after_close(self, result):
        self.manager.cleanup_workspace("fixture")
        restarted = WorkspaceManager(self.config)
        self.assertTrue(restarted.registry.archived("fixture"))
        row = self.execution()
        self.assertEqual(row["execution_id"], result.data["execution_id"])
        self.assertEqual(row["phase"], "finished")
        self.assertTrue(row["finished_at"] and row["released_at"])
        self.assertEqual((row["status"], row["started"], row["exit_code"]),
                         (result.status, result.started, result.exit_code))
        self.assertEqual(row["error_code"], result.data.get("error_code"))
        self.assertEqual(row["failure_stage"], result.data.get("stage"))
        self.assertEqual(self.engine.calls.count("start"), 1)
        self.assertEqual(self.engine.calls.count("remove"), 1)
        note(after_restart=row, calls=self.engine.calls)

    def test_R2_completion_write_conflict(self):
        self.prepare()
        result = self.locked_result("complete")
        self.assertEqual((result.status, result.exit_code), ("completed", 0))
        self.check_result_after_close(result)

    def test_R2_unknown_write_conflict(self):
        self.prepare()
        result = self.locked_result("disconnect")
        self.assertIsNone(result.started)
        self.assertEqual(result.data["error_code"], "STARTUP_STATE_UNKNOWN")
        self.check_result_after_close(result)

    def test_R2_persistent_lock_through_release(self):
        self.prepare()
        result = self.locked_result("disconnect", persistent=True)
        self.assertIsNone(result.started)
        self.assertEqual(result.data["error_code"], "STARTUP_STATE_UNKNOWN")
        self.check_result_after_close(result)

    def test_R2_completion_lock_through_release(self):
        self.prepare()
        result = self.locked_result("complete", persistent=True)
        self.assertEqual((result.status, result.exit_code), ("completed", 0))
        self.check_result_after_close(result)

    def test_R2_interruption_with_write_lock(self):
        self.prepare()
        result = self.locked_result("disconnect", persistent=True)
        # Lose the manager's deferred write, retaining only durable start intent.
        self.manager._live.pop("fixture").close()
        with patch("environment.sandbox.lifecycle.DockerEngine", return_value=self.engine):
            WorkspaceManager(self.config)
        self.assertTrue(self.db.archived("fixture"))
        self.assertEqual(self.execution()["verification"], "recovery_only")
        self.check_result_after_close(result)

    def test_R3_explicit_create_rejection(self):
        self.prepare()
        with patch.object(self.engine, "create", side_effect=Fault(
                "SANDBOX_BUSY", "slot occupied", rejected=True)):
            result = self.invoke()
        self.assertEqual((result.status, result.started), ("rejected", False))
        self.manager.cleanup_workspace("fixture")
        self.assertFalse(self.execution()["create_pending"])
        self.assertIsNotNone(self.execution()["released_at"])
        self.assertEqual(self.engine.calls, ["inspect"])
        note(row=self.execution(), calls=self.engine.calls)

    def late_watch(self, *, after_restart):
        path = self.prepare()
        self.engine.create_delay = 6
        result = self.invoke()
        execution = result.data["execution_id"]
        self.assertIs(result.started, False)
        self.assertEqual(result.data["cleanup_warning"], "CREATE_UNCONFIRMED")
        self.manager.cleanup_workspace("fixture")
        self.assertFalse(path.exists())
        row = self.execution()
        self.assertTrue(row["create_pending"] and row["released_at"])
        self.assertTrue(self.db.archived("fixture"))
        self.assertEqual(self.engine.calls, ["create", "inspect", "inspect"])
        note(after_close=row, calls=self.engine.calls)
        cid = "c" * 64
        info = {"Id": cid, "Image": row["image_id"], "Name": "/" + SLOT,
                "Config": {"Labels": {EXECUTION: execution, WORKSPACE: row["workspace_id"]}}}
        engine = DockerEngine()
        lookups = []
        visible = False

        def query(args, deadline):
            self.assertEqual(args[-1], f"label={EXECUTION}={execution}")
            lookups.append(dict(filter=args[-1], found=visible))
            return cid.encode() if visible else b""

        with patch("environment.sandbox.lifecycle.DockerEngine", return_value=engine), \
                patch.object(engine, "identity", return_value=row["engine_id"]), \
                patch("environment.sandbox.docker._run", side_effect=query), \
                patch.object(engine, "inspect", return_value=info), \
                patch.object(engine, "remove") as remove:
            if after_restart:
                restarted = WorkspaceManager(self.config)
                self.assertTrue(self.execution()["create_pending"])
                visible = True
                restarted.cleanup_workspace("fixture")
            else:
                visible = True
                restarted = WorkspaceManager(self.config)
            restarted.startup_check()
            restarted.cleanup_workspace("fixture")
            remove.assert_called_once()
            self.assertEqual(remove.call_args.args[0], cid)
        self.assertEqual(len(lookups), 2 if after_restart else 1)
        self.assertFalse(self.execution()["create_pending"])
        self.assertEqual(self.execution()["container_id"], cid)
        self.assertNotIn("start", self.engine.calls)
        note(lookups=lookups, identity=info, removed=remove.call_count,
             after_recovery=self.execution(), starts=0)

    def test_R3_arrival_after_close(self):
        self.late_watch(after_restart=False)

    def test_R3_arrival_after_restart(self):
        self.late_watch(after_restart=True)

    def test_R3_lost_late_removal_ack(self):
        self.prepare()
        self.engine.create_delay = 6
        self.invoke()
        self.manager.cleanup_workspace("fixture")
        cid = "c" * 64
        self.engine.created = {"Id": cid, "State": {"Status": "created"}}
        remove = self.engine.remove

        def lost_reply(verified, deadline):
            remove(verified, deadline)
            raise OSError("lost removal response")

        with patch.object(self.engine, "remove", side_effect=lost_reply):
            self.manager.cleanup_workspace("fixture")
        pending = self.execution()
        self.assertEqual(pending["container_id"], cid)
        self.assertTrue(pending["create_pending"])
        self.manager.startup_check()
        self.assertFalse(self.execution()["create_pending"])
        self.assertEqual(self.engine.calls.count("remove"), 1)
        self.assertNotIn("start", self.engine.calls)
        note(before=pending, after=self.execution(), calls=self.engine.calls)

    def test_R3_foreign_slot_and_next_task(self):
        self.prepare()
        self.engine.create_delay = 6
        result = self.invoke()
        self.manager.cleanup_workspace("fixture")
        row = self.execution()
        engine = DockerEngine()
        foreign = {"Id": "d" * 64, "Name": "/" + SLOT, "Image": row["image_id"],
                   "Config": {"Labels": {EXECUTION: row["execution_id"], WORKSPACE: "other"}}}
        with patch("environment.sandbox.lifecycle.DockerEngine", return_value=engine), \
                patch.object(engine, "identity", return_value=row["engine_id"]), \
                patch("environment.sandbox.docker._run", return_value=foreign["Id"].encode()) as query, \
                patch.object(engine, "inspect", return_value=foreign), \
                patch.object(engine, "remove") as remove:
            WorkspaceManager(self.config)
            remove.assert_not_called()
            self.assertEqual(query.call_args.args[0][-1], f"label={EXECUTION}={row['execution_id']}")
        self.assertTrue(self.execution()["create_pending"])
        self.assertEqual(self.execution()["cleanup_error"], "OWNERSHIP_UNKNOWN")
        self.assertIs(result.started, False)
        note(foreign=foreign, removed=0, watch=self.execution(), query=query.call_args.args[0])
        self.engine.create_delay = 0
        self.prepare(task="next")
        self.assertEqual(self.invoke(task="next").status, "completed")
        self.assertEqual(self.engine.calls.count("start"), 1)

    def test_R4_split_stream_fields_and_byte_boundary(self):
        marker = b"fixture-private"
        for prefix in (b"password=", b'"Api_Key" :', b"Authorization: Bearer ",
                       b"TOKEN" + b" " * 48 + b"=", b"https://user:"):
            for split in range(len(prefix) + 1):
                output = Output(128)
                for channel in (b"O", b"E"):
                    output.append(channel, b"x" * 300 + prefix[:split])
                    output.append(channel, prefix[split:] + b"a" * 160)
                    output.append(channel, marker + b"@site.test/\nkey error\n")
                saved = output.value()
                self.assertTrue(saved["truncated"])
                for stream in ("stdout", "stderr"):
                    self.assertNotIn(marker.decode(), saved[stream])
                    self.assertIn("key error", saved[stream])
                self.assertLessEqual(sum(len(saved[k].encode()) for k in ("stdout", "stderr")), 128)
        note(split_positions="all", streams=2, limit=128, marker_visible=False)

    def archived_watch(self):
        self.prepare()
        self.engine.create_delay = 6
        self.assertIs(self.invoke().started, False)
        self.manager.cleanup_workspace("fixture")
        self.assertTrue(self.db.archived("fixture") and self.execution()["create_pending"])
        self.engine.calls.clear()

    def busy_watch(self, *, visible, after_remove=False):
        self.archived_watch()
        abandoned = self.prepare(task="abandoned")
        self.manager._live.pop("abandoned").close()
        active = self.prepare(task="active")
        cid = "c" * 64
        if visible:
            self.engine.created = {"Id": cid, "State": {"Status": "created"}}
        transaction = Registry.transaction
        conflicts = []

        @contextmanager
        def once(registry, *, write=False, timeout=1.0):
            step = "remove" if after_remove else "inspect"
            if write and timeout == 0 and step in self.engine.calls and not conflicts:
                # The second connection holds a real SQLite lock for this write only.
                with transaction(self.db, write=True):
                    try:
                        with transaction(registry, write=True, timeout=0) as db:
                            yield db
                    except sqlite3.OperationalError as exc:
                        conflicts.append(exc.sqlite_errorname)
                        raise
            else:
                with transaction(registry, write=write, timeout=timeout) as db:
                    yield db

        with patch("environment.sandbox.lifecycle.DockerEngine", return_value=self.engine), \
                patch.object(Registry, "transaction", once), \
                self.assertLogs("environment.workspace", level="WARNING") as logs:
            restarted = WorkspaceManager(self.config)
        warnings = [json.loads(entry.getMessage()) for entry in logs.records]
        deferred = [e for e in warnings if e["stage"] == "sandbox_late_deferred"]
        pending = self.execution()
        self.assertEqual(conflicts, ["SQLITE_BUSY"])
        self.assertEqual([e["code"] for e in deferred], conflicts)
        self.assertEqual(deferred[0]["execution_id"], pending["execution_id"])
        self.assertTrue(pending["create_pending"])
        self.assertEqual(pending["container_id"], cid if after_remove else None)
        self.assertEqual(self.engine.calls.count("remove"), int(after_remove))
        self.assertTrue(self.db.archived("abandoned") and not abandoned.exists())
        with self.manager.use_workspace("active") as live:
            self.assertEqual(live, active)
        note(warning=deferred[0], pending=pending, calls=self.engine.calls,
             abandoned_archived=True, active_usable=True)
        if not visible:
            restarted.startup_check()
            self.assertTrue(self.execution()["create_pending"])
            self.engine.created = {"Id": cid, "State": {"Status": "created"}}
        restarted.startup_check()
        recovered = self.execution()
        self.assertEqual(recovered["container_id"], cid)
        self.assertFalse(recovered["create_pending"])
        self.assertIsNone(recovered["cleanup_error"])
        calls = self.engine.calls.copy()
        restarted.startup_check()
        restarted.cleanup_workspace("fixture")
        self.assertEqual(self.engine.calls, calls)
        self.assertEqual(calls.count("remove"), 1)
        self.assertNotIn("start", calls)
        note(recovered=recovered, calls=calls, repeated_queries=0)

    def test_R3A_busy_empty_lookup(self):
        self.busy_watch(visible=False)

    def test_R3A_busy_before_removal(self):
        self.busy_watch(visible=True)

    def test_R3A_busy_after_removal(self):
        self.busy_watch(visible=True, after_remove=True)

    def test_R3A_non_busy_database_failure_is_not_suppressed(self):
        self.archived_watch()
        self.engine.created = {"Id": "c" * 64}
        with self.db.transaction(write=True) as db:
            db.execute("""
                CREATE TRIGGER block_watch BEFORE UPDATE ON sandbox_executions
                WHEN OLD.create_pending=1
                BEGIN SELECT RAISE(ABORT, 'controlled constraint failure'); END
            """)
        with patch("environment.sandbox.lifecycle.DockerEngine", return_value=self.engine), \
                self.assertRaisesRegex(EnvironmentOperationError, "DATABASE_ERROR") as caught:
            WorkspaceManager(self.config)
        self.assertIsInstance(caught.exception.__cause__, sqlite3.IntegrityError)
        self.assertTrue(self.execution()["create_pending"])
        self.assertNotIn("remove", self.engine.calls)
        note(error=caught.exception.__cause__.sqlite_errorname, removed=0)

    def lost_create_and_remove(self, *, at_close):
        path = self.prepare()
        cid = "c" * 64
        remove = self.engine.remove
        ids = []
        locate = self.engine.locate

        def lookup(row, deadline):
            ids.append(row["container_id"])
            return locate(row, deadline)

        def lose_create(*args):
            if not at_close:
                self.engine.created = {"Id": cid}
            raise OSError("lost create reply")

        def lose_remove(verified, deadline):
            self.assertEqual(self.execution()["container_id"], verified)
            remove(verified, deadline)
            raise OSError("lost removal reply")

        with patch.object(self.engine, "create", lose_create), \
                patch.object(self.engine, "locate", lookup), \
                patch.object(self.engine, "remove", lose_remove), \
                patch("environment.sandbox.lifecycle.DockerEngine", return_value=self.engine):
            result = self.invoke()
            self.assertIs(result.started, False)
            if at_close:
                self.engine.created = {"Id": cid}
                with self.assertRaisesRegex(EnvironmentOperationError, "CLEANUP_UNCONFIRMED"):
                    self.manager.cleanup_workspace("fixture")
            pending = self.execution()
            self.assertEqual(pending["container_id"], cid)
            self.assertIsNone(pending["released_at"])
            self.assertTrue(pending["create_pending"] and path.exists())
            self.assertEqual(pending["cleanup_error"], "CLEANUP_UNCONFIRMED")
            self.manager.cleanup_workspace("fixture")
            restarted = WorkspaceManager(self.config)
            restarted.startup_check()
            restarted.cleanup_workspace("fixture")
        final = self.execution()
        self.assertEqual(ids, [None, None, cid] if at_close else [None, cid])
        self.assertEqual(self.engine.calls.count("remove"), 1)
        self.assertNotIn("start", self.engine.calls)
        self.assertTrue(self.db.archived("fixture") and not path.exists())
        self.assertEqual(final["container_id"], cid)
        self.assertFalse(final["create_pending"])
        self.assertIsNone(final["cleanup_error"])
        note(pending=pending, recovered=final, lookup_ids=ids, calls=self.engine.calls)

    def test_R3B_lost_replies_at_release(self):
        self.lost_create_and_remove(at_close=False)

    def test_R3B_lost_replies_at_close(self):
        self.lost_create_and_remove(at_close=True)

    def test_R3B_busy_before_release_preserves_guard(self):
        path = self.prepare()
        create, locate = self.engine.create, self.engine.locate
        with ExitStack() as locks:
            def lose_create(*args):
                create(*args)
                raise OSError("lost create reply")

            def contend(*args):
                info = locate(*args)
                locks.enter_context(self.db.transaction(write=True, timeout=0))
                return info

            with patch.object(self.engine, "create", lose_create), \
                    patch.object(self.engine, "locate", contend):
                result = self.invoke()
        self.assertIs(result.started, False)
        self.assertEqual(result.data["cleanup_warning"], "CLEANUP_UNCONFIRMED")
        pending = self.execution()
        self.assertTrue(path.exists() and pending["create_pending"])
        self.assertIsNone(pending["released_at"])
        self.assertIsNone(pending["container_id"])
        self.assertNotIn("remove", self.engine.calls)
        self.assertEqual(self.invoke().data["error_code"], "SANDBOX_BUSY")
        self.manager.cleanup_workspace("fixture")
        final = self.execution()
        self.assertEqual(final["container_id"], result.data["container_id"])
        self.assertFalse(final["create_pending"])
        self.assertEqual(self.engine.calls.count("remove"), 1)
        self.assertNotIn("start", self.engine.calls)
        note(pending=pending, recovered=final, calls=self.engine.calls, removals_before_unlock=0)
