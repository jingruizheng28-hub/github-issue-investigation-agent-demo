"""Exercise the actual create/finish/recovery path with no executable client."""
import asyncio
from contextlib import contextmanager, nullcontext
import errno
import sqlite3
import subprocess
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from environment.diagnostics import Failure
from environment.exploration.channel import ReaderContainer
from environment.exploration.service import _Budget
from environment.registry import Registry, _SCHEMA
from environment.sandbox import docker
from environment.sandbox.lifecycle import Executions
from environment.sandbox.model import DISCOVER, RUN_TESTS, Fault

from .support import note


IMAGE = "sha256:" + "b" * 64


class _Memory(Registry):
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        self.supports_exploration = True
        self.row = self.db.execute("""
            INSERT INTO workspaces (task_id, repo_url, workspace_id, workspace_path,
                lock_identity, directory_identity, repo_identity, commit_id,
                resolved_default_branch, workspace_status, created_at, updated_at, preparation_status)
            VALUES ('t','unused','w','synthetic','L','D','R',?,'main','ready','a','a','succeeded')
            RETURNING *""", ("a" * 40,)).fetchone()
        self.db.commit()

    @contextmanager
    def transaction(self, **kwargs):
        with self.db:
            yield self.db


class _Engine(docker.DockerEngine):
    def identity(self, deadline):
        return "1" * 40

    def image(self, name, deadline):
        return {"Id": name}

    def locate(self, execution, deadline):
        return None


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.binary = self.enterContext(patch.object(docker, "_binary", return_value="stub"))
        self.spawn = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError))
        self.enterContext(patch.object(docker.tempfile, "TemporaryDirectory",
                                       side_effect=lambda: nullcontext("unused")))

    def fresh(self):
        store = _Memory()
        self.addCleanup(store.db.close)
        self.row = store.row
        self.ledger = Executions(store, time.monotonic, None)
        self.engine = self.ledger.engine = _Engine()
        ws = SimpleNamespace(executions=self.ledger, registry=store, _clock=time.monotonic,
                             _usable=None, _remaining=None)
        ws.exploration = SimpleNamespace(workspaces=ws, authorized=lambda *_: True)
        self.container = ReaderContainer(ws.exploration)
        self.budget = _Budget(ws, "t", 5)
        self.spawn.reset_mock()
        self.binary.reset_mock(return_value=True, side_effect=True)
        self.binary.return_value = "stub"

    def start(self, repo="unused"):
        self.container.start(self.row, repo, IMAGE, self.budget, lambda: None)

    def client(self, *, reply=None, error=None):
        proc = MagicMock()
        self.spawn.side_effect = None
        self.spawn.return_value = proc
        proc.communicate.side_effect = error
        proc.communicate.return_value = reply
        proc.returncode = int(bool(reply and reply[1]))
        return proc

    def check_close(self, name, cause, *, held):
        store = self.ledger.registry
        try:
            self.container.finish(code=cause, stage="create")
            close = "released"
        except Fault as exc:
            close = exc.code
        recovered = []
        for _ in range(2):
            try:
                self.ledger.recover(self.row, startup=True)
            except Failure:
                pass
            saved, = store.db.execute("SELECT * FROM sandbox_executions")
            recovered.append(saved["cleanup_error"])
        note(mode=name, cause=cause, mock_popen=self.spawn.call_count, close=close,
             recover=recovered, held=not bool(saved["released_at"]), proof=saved["verification"])
        self.assertEqual(close, "RELEASE_PENDING" if held else "released")
        self.assertEqual(recovered, ["CREATE_UNCONFIRMED" if held else None] * 2)
        self.assertEqual(saved["create_pending"], int(held))
        self.assertEqual(saved["started"], 0)
        self.assertEqual(saved["error_code"], cause)
        self.assertEqual(store.pending_execution(self.row) is not None, held)
        with self.subTest(reuse=name):
            fresh = _Budget(self.container.owner.workspaces, "t", 5)
            if held:
                with self.assertRaises(Fault) as blocked:
                    self.ledger.register_reader(self.row, IMAGE, "1" * 40, fresh, self.container.owner)
                self.assertEqual(blocked.exception.code, "SANDBOX_BUSY")
                for op in (DISCOVER, RUN_TESTS):
                    with self.assertRaises(Fault) as blocked:
                        self.ledger.register(self.row, op, IMAGE, None, "1" * 40, fresh)
                    self.assertEqual(blocked.exception.code, "SANDBOX_BUSY")
            else:
                row = self.ledger.register_reader(self.row, IMAGE, "1" * 40, fresh, self.container.owner)
                self.assertNotEqual(row["execution_id"], saved["execution_id"])

    def test_R6_11_proven_local_failures(self):
        for mode, cause, calls in (("missing_binary", "ENGINE_OFFLINE", 0),
                                   ("before_dispatch", "TIME_LIMIT", 0),
                                   ("local_oserror", "ENGINE_OFFLINE", 1),
                                   ("mount", "INVALID_MOUNT", 0),
                                   ("occupied", "SANDBOX_BUSY", 1)):
            with self.subTest(mode=mode):
                self.fresh()
                self.spawn.side_effect = FileNotFoundError()
                if mode == "missing_binary":
                    self.binary.return_value = None
                elif mode == "before_dispatch":
                    def expire():
                        self.budget.end = 0
                        return "stub"
                    self.binary.side_effect = expire
                elif mode == "occupied":
                    self.client(reply=(b"", b"name already in use"))
                with self.assertRaises(Fault) as failure:
                    self.start("invalid,mount" if mode == "mount" else "unused")
                self.assertEqual(failure.exception.code, cause)
                self.assertEqual(self.spawn.call_count, calls)
                if mode in ("missing_binary", "before_dispatch", "local_oserror"):
                    self.assertTrue(self.container.execution["verification"].startswith("reader.not_sent."))
                self.check_close(mode, cause, held=False)

    def test_R6_11_before_and_after_client_deadline(self):
        self.fresh()
        cutoff = Fault("TIME_LIMIT", "after registration")
        with patch.object(self.budget, "tighten", side_effect=[None, cutoff]):
            with self.assertRaises(Fault) as early:
                self.start()
        self.assertIs(early.exception, cutoff)
        self.binary.assert_not_called()
        self.spawn.assert_not_called()
        self.assertEqual(self.container.execution["verification"], "reader.not_sent.before_create")
        self.check_close("before_create", "TIME_LIMIT", held=False)

        self.fresh()
        client = self.client()
        client.__enter__.side_effect = lambda: setattr(self.budget, "end", 0)
        with self.assertRaises(Fault) as late:
            self.start()
        self.assertEqual(late.exception.code, "TIME_LIMIT")
        self.spawn.assert_called_once()
        client.communicate.assert_not_called()
        self.check_close("after_spawn_before_communicate", "TIME_LIMIT", held=True)

    def test_R6_11_ambiguous_launch_does_not_grant_release(self):
        for error in (TimeoutError(), InterruptedError(), BrokenPipeError(), ChildProcessError(),
                      ProcessLookupError(), OSError(), OSError(errno.EBADF, "close"), OSError(errno.EIO, "unknown I/O state")):
            with self.subTest(kind=type(error).__name__):
                self.fresh()
                self.spawn.side_effect = error
                with self.assertRaises(Fault) as failed:
                    self.start()
                self.spawn.assert_called_once()
                self.check_close(type(error).__name__, failed.exception.code, held=True)

        for error in (FileNotFoundError(), PermissionError(), OSError(errno.ENOEXEC, "bad format")):
            with self.subTest(local=type(error).__name__):
                self.fresh()
                self.spawn.side_effect = error
                with self.assertRaises(Fault) as failed:
                    self.start()
                self.spawn.assert_called_once()
                self.check_close("local_" + type(error).__name__, failed.exception.code, held=False)

    def test_R6_11_proof_is_one_attempt_and_engine_only(self):
        self.fresh()
        self.binary.return_value = None
        with self.assertRaises(Fault) as failed:
            self.start()
        self.assertEqual(self.container.execution["create_pending"], 0)
        with patch.object(self.engine, "identity", return_value="3" * 40):
            with self.assertRaises(Fault) as refused:
                self.container.finish(code=failed.exception.code, stage="create")
            self.assertEqual(refused.exception.code, "RELEASE_PENDING")
            self.assertEqual(self.ledger.registry.pending_execution(self.row)["cleanup_error"],
                             "ENGINE_CHANGED")
        self.ledger.recover(self.row, startup=True)
        self.assertIsNone(self.ledger.registry.pending_execution(self.row))
        # A saved exception from the previous call cannot clear the new row.
        self.container = ReaderContainer(self.container.owner)
        with patch.object(self.engine, "create", side_effect=failed.exception):
            with self.assertRaises(Fault):
                self.start()
        row = self.ledger.registry.pending_execution(self.row)
        self.assertEqual(row["create_pending"], 1)
        with self.assertRaises(Fault):
            self.container.finish(code=failed.exception.code, stage="create")
        self.assertEqual(self.ledger.registry.pending_execution(self.row)["cleanup_error"],
                         "CREATE_UNCONFIRMED")
        note(changed_engine="protected", original_engine="released", stale_proof="protected")

    def test_R6_11_launched_client_without_confirmation(self):
        for mode, reply, error in (
            ("timeout", None, subprocess.TimeoutExpired("stub", 1)),
            ("cancelled", None, asyncio.CancelledError()),
            ("pipe", None, OSError("lost pipe")),
            ("offline", (b"", b"cannot connect"), None),
            ("bad_id", (b"unknown", b""), None),
        ):
            with self.subTest(mode=mode):
                self.fresh()
                client = self.client(reply=reply, error=error)
                with self.assertRaises((Fault, OSError, asyncio.CancelledError)) as failure:
                    self.start()
                client.communicate.assert_called_once()
                self.check_close(mode, getattr(failure.exception, "code", "UNKNOWN"), held=True)

    def test_R6_11_unknown_engine_phase_stays_pending(self):
        for exc in (Fault("ENGINE_OFFLINE", "unknown"), Fault("TIME_LIMIT", "unknown"),
                    Fault("CREATE_UNKNOWN", "unknown"), Fault("SANDBOX_BUSY", "unknown"),
                    Fault("INVALID_MOUNT", "unknown"), Fault("READER_MISMATCH", "unknown"), OSError(), TimeoutError(), RuntimeError()):
            mode = getattr(exc, "code", type(exc).__name__)
            with self.subTest(phase=mode):
                self.fresh()
                with patch.object(self.engine, "create", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        self.start()
                self.spawn.assert_not_called()
                self.check_close("engine_" + mode, mode, held=True)

    def test_R6_11_crash_and_old_row_require_ownership(self):
        self.fresh()
        self.client(error=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.start()
        # No finish. Rebuild only the manager, on the same synthetic database.
        store = self.ledger.registry
        recovered = Executions(store, time.monotonic, None)
        recovered.engine = self.engine
        for _ in range(2):
            with self.assertRaises(Failure):
                recovered.recover(self.row, startup=True)
        pending = store.pending_execution(self.row)
        self.assertEqual((pending["create_pending"], pending["error_code"],
                          pending["cleanup_error"]), (1, "INTERRUPTED", "CREATE_UNCONFIRMED"))
        self.assertFalse(pending["released_at"])
        with patch.object(self.engine, "identity", return_value="2" * 40), \
                patch.object(self.engine, "locate", side_effect=AssertionError) as locate:
            with self.assertRaises(Failure):
                recovered.recover(self.row, startup=True)
            locate.assert_not_called()
        self.assertEqual(store.pending_execution(self.row)["cleanup_error"], "ENGINE_CHANGED")
        note(crash=True, empty_recoveries=2, changed_engine="blocked", released=False)

    def test_R6_10_legacy_create_keeps_fault_semantics(self):
        self.fresh()
        self.binary.return_value = None
        for operation in (DISCOVER, RUN_TESTS):
            row = dict(operation=operation, execution_id="d" * 32, workspace_id="w", image_id=IMAGE)
            with self.assertRaises(Fault) as failure:
                self.engine.create(row, "unused", ("sample",), self.budget)
            self.assertIs(type(failure.exception), Fault)
            self.assertEqual(failure.exception.code, "ENGINE_OFFLINE")
        self.spawn.assert_not_called()

    def test_R6_11_preparation(self):
        for stage in ("command", "read", "binary", "settings"):
            with self.subTest(stage=stage):
                self.fresh()
                error = Fault("READER_MISMATCH", "changed") if stage == "command" else OSError()
                target = {"command": "_command", "read": "_command", "binary": "_binary",
                          "settings": "tempfile.TemporaryDirectory"}[stage]
                with patch("environment.sandbox.docker." + target, side_effect=error):
                    with self.assertRaises(type(error)) as raised:
                        self.start()
                self.assertIs(raised.exception, error)
                self.spawn.assert_not_called()
                self.check_close(stage, getattr(error, "code", "FILESYSTEM_ERROR"), held=False)

    def test_R6_11_second_digest(self):
        from environment.exploration import reader
        from pathlib import Path
        source = Path(reader.__file__).read_text(encoding="utf-8")
        for second in (source + "# changed", OSError()):
            self.fresh()
            with patch.object(Path, "read_text", side_effect=[source, second]) as reads:
                with self.assertRaises((Fault, OSError)) as failure:
                    self.start()
            self.assertEqual(reads.call_count, 2)
            self.binary.assert_not_called()
            self.spawn.assert_not_called()
            code = getattr(failure.exception, "code", "FILESYSTEM_ERROR")
            self.assertEqual(code, "READER_MISMATCH" if isinstance(second, str) else "FILESYSTEM_ERROR")
            self.check_close("second_read", code, held=False)
