"""Opt-in Docker tests. Only sanitized structural observations leave a test."""
import asyncio
import json
import logging
import tempfile
import time
import unittest
from functools import wraps
from pathlib import Path
from unittest.mock import patch

from environment import WorkspaceConfig, WorkspaceManager, CatalogManager
from environment.diagnostics import logger
from environment.exploration import RepositoryExploration
from environment.sandbox import images
from environment.sandbox.docker import DockerEngine, SLOT, _run
from environment.sandbox.model import Deadline, Fault

from .fixture import Snapshot

OBSERVATIONS = []
# Shared by every opt-in class, including direct unittest runs. A different
# result, class, empty slot query or new scratch directory is not a recovery.
_STOP = None


class Interrupted(Exception):
    """Allow unittest to run the owning case's cleanups on Ctrl+C."""


def note(**facts):
    OBSERVATIONS.append(facts)
    return facts


def scenario(method):
    @wraps(method)
    def run(self):
        try:
            asyncio.run(method(self))
        except KeyboardInterrupt:
            self.halt()
            raise Interrupted from None
        except BaseException:
            self.halt()
            raise
    return run


def vacant():
    return _run(["container", "ls", "-aq", "--filter", "name=^/" + SLOT + "$"],
                Deadline(time.monotonic() + 5, time.monotonic)) == b""


def check_images(engine=None):
    """Use the original per-role check. Never probe the next role on failure."""
    engine = engine or DockerEngine()
    engine.identity(Deadline(time.monotonic() + 5, time.monotonic))
    checked = {}
    for role in images.ROLES:
        image = images._check(engine, role, Deadline(time.monotonic() + 30, time.monotonic))
        if not image.available:
            raise Fault(image.error_code or "PROBE_FAILED", "Image probe failed")
        checked[role] = image
    return checked


def evidence(message):
    fact = json.loads(message)
    if fact["stage"].startswith("reader_"):
        note(**fact)


class RealCase(unittest.TestCase):
    use_catalog = True
    _checked = False

    def halt(self):
        global _STOP
        if _STOP is None:
            _STOP = (self.id(), self.stage)

    def run(self, result=None):
        if result is None:
            result = self.defaultTestResult()
        if result.shouldStop:
            return result
        before = len(result.errors), len(result.failures)
        self.stage, self.body_started = "preflight", False
        try:
            return super().run(result)
        except BaseException:
            self.halt()
            raise
        finally:
            # Includes setup, subtest and addCleanup errors under the standard
            # runner, even if failfast is off. Do not stop ordinary regressions
            # on their own non-resource assertions.
            if before != (len(result.errors), len(result.failures)):
                self.halt()
            if _STOP is not None:
                result.stop()

    @classmethod
    def setUpClass(cls):
        # unittest reports class setup errors without calling TestCase.run.
        # Check on the first instance so a failed preflight can stop its result.
        cls._checked = False

    @classmethod
    def _preflight(cls):
        start = time.monotonic()
        free = vacant()
        note(preflight_ms=round((time.monotonic() - start) * 1000), free=free)
        if not free:
            raise RuntimeError("Occupied Docker slot. No intervention.")
        if not cls.use_catalog:
            return
        cls.images = check_images()
        note(images={key: dict(id=v.image_id, available=v.available, python=v.python,
                               error=v.error_code) for key, v in cls.images.items()})
        if set(cls.images) != set(images.ROLES) or not all(img.available for img in cls.images.values()):
            raise RuntimeError("Original image probes did not all pass")

    def setUp(self):
        if _STOP is not None:
            raise RuntimeError("Previous dedicated case stopped. Recovery requires independent verification.")
        if not type(self)._checked:
            self._preflight()
            type(self)._checked = True
        self.stage = "manager"
        self._open_workspace()
        self.stage, self.body_started = "execution", True

    def tearDown(self):
        self.stage = "cleanup"

    def _open_workspace(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pr6-", dir=Path.cwd())).resolve()
        self.deadlines = {}
        self.ws = WorkspaceManager(WorkspaceConfig(data_dir=self.tmp / "data"),
                                   usable_seconds=self.usable, remaining_seconds=self.remaining)
        if self.use_catalog:
            # Reuse only the exact image results probed above, like PR3 and PR4.
            with patch("environment.sandbox.service.check_images", return_value=self.images):
                self.catalog = CatalogManager(self.ws)
        # PureReadChecks has no catalog and probes during reader construction.
        with patch("environment.exploration.service.check_images", check_images):
            self.reader = RepositoryExploration(self.ws)
        self.engine = self.ws.executions.engine
        handler = logging.Handler()
        handler.emit = lambda record: evidence(record.getMessage())
        self.addCleanup(logger.setLevel, logger.level)
        self.addCleanup(logger.removeHandler, handler)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.stage = "cleanup"
        self.release()

    def remaining(self, task):
        return max(0, self.deadlines[task] - time.monotonic())

    def usable(self, task):
        return max(0, self.remaining(task) - 20)

    def prepare(self, files, task="pr6", hints=None):
        sample = Snapshot(files)
        self.deadlines[task] = time.monotonic() + 120
        repo = sample.prepare(self.ws, task)
        self.reader.bind_issue(task, hints)
        note(snapshot=task, commit=sample.sha, tree=sample.tree, files=len(files),
             manifest_sha256=sample.manifest_hash, workspace=self.ws.manifest(task).workspace_id)
        return (task, sample.sha), repo

    def ledger(self):
        with self.ws.registry.transaction(timeout=0) as db:
            return [dict(r) for r in db.execute("SELECT * FROM sandbox_executions ORDER BY rowid")]

    @staticmethod
    def _facts(rows):
        return [{key: r[key] for key in (
            "execution_id", "task_id", "workspace_id", "commit_id", "image_id", "operation",
            "container_id", "phase", "registered_at", "finished_at", "status", "started",
            "create_pending", "failure_stage", "error_code", "cleanup_error", "released_at",
            "verification")} for r in rows]

    def release(self):
        # A normally running reader is closed here. A previously failed
        # release must stay visible even if this final cleanup can recover it.
        before = self.ledger()
        unresolved = [r for r in before if r["create_pending"] or r["cleanup_error"]
                      or (not r["released_at"] and
                          (r["operation"] != "EXPLORE" or r["phase"] != "running"))]
        if unresolved:
            note(unconfirmed_before_cleanup=self._facts(unresolved))
            self.halt()
        for row in self.ws.registry.current():
            self.ws.cleanup_workspace(row["task_id"])
        rows = self.ledger()
        with self.ws.registry.transaction(timeout=0) as db:
            pending = db.execute("SELECT COUNT(*) FROM pending_cleanup").fetchone()[0]
            archived = db.execute("SELECT COUNT(*) FROM workspace_history").fetchone()[0]
        final = note(executions=self._facts(rows), pending=pending, archived=archived)
        self.assertFalse(unresolved, "Previous release unconfirmed")
        self.assertLessEqual({r["execution_id"] for r in before}, {r["execution_id"] for r in rows},
                             "Execution record missing after cleanup")
        self.assertTrue(all(r["released_at"] and not r["create_pending"] and not r["cleanup_error"]
                            for r in rows))
        self.assertFalse(pending)
        self.assertFalse(self.ws.registry.current())
        self.assertFalse(self.ws._live or self.reader._states or self.reader._running)
        self.assertFalse(list(self.ws.storage.root.iterdir()))
        self.assertFalse(list(self.ws.storage.locks.iterdir()))
        free = vacant()
        final["slot_empty"] = free
        self.assertTrue(free)
        # Never remove an unknown tree or a possibly mounted copy.
        self.assertEqual(self.tmp.parent, Path.cwd().resolve())
        self.assertTrue(self.tmp.name.startswith("pr6-"))
        self.ws.storage.verify_roots()
        self.ws.storage.db_path.unlink()
        for path in (self.ws.storage.locks, self.ws.storage.database, self.ws.storage.root,
                     self.ws.config.data_dir, self.tmp):
            path.rmdir()

    def advance(self, identity, batch, kept=None):
        return self.reader.next_position(*identity, receipt=batch.receipt,
                                         kept=len(batch.page.items) if kept is None else kept)
