import json
import logging
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent.ports import EnvironmentOperationError
from tests.fakes import REPO

from environment import WorkspaceConfig, WorkspaceManager
from environment.checkout import Checkout, _environment
from environment.diagnostics import logger

PAGINATION = Path(__file__).resolve().parents[2] / "cases" / "pagination" / "repo"
FILES = ("catalog_client.py", "catalog_service.py", "check_pagination.py")


def note(**facts):
    """Expose assertion evidence to a local review runner without printing Git output."""
    logging.getLogger("tests.workspaces").info(json.dumps(facts))


class Clock:
    def __init__(self):
        self.seconds = 0
        self.waits = []

    def __call__(self):
        return self.seconds

    def sleep(self, duration):
        self.waits.append(duration)
        self.seconds += duration


def git(repo: Path, *args: str) -> str:
    if args[0]=='commit':
        from tests.local_objects import snapshot
        return snapshot(repo,lambda *a:git(repo,*a),args[-1])
    result = subprocess.run(
        ["git", "-c", "user.name=Workspace Fixture", "-c", "user.email=local@example.test",
         "-c", "core.autocrlf=false", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=repo, env=_environment(repo.parent, "file"), stdin=subprocess.DEVNULL,
        capture_output=True, check=True, timeout=10,
    )
    return result.stdout.decode().strip()


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.guard = self.tmp / "untouched.txt"
        self.guard.write_bytes(b"outside")
        self.addCleanup(self.check_guard)
        self.source = self.tmp / "source"
        self.source.mkdir()
        self.config = WorkspaceConfig(self.tmp / "data")
        self.events = []
        handler = logging.Handler()
        handler.emit = lambda record: self.events.append(json.loads(record.getMessage()))
        self.addCleanup(logger.setLevel, logger.level)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.enterContext(patch.object(Checkout, "_origin", side_effect=self.origin))
        self.manager = self.new_manager()
        self.db = self.manager.registry
        self.root = self.manager.storage.root

    def check_guard(self):
        self.assertEqual(self.guard.read_bytes(), b"outside")

    def origin(self, url):
        self.assertEqual(url, REPO)
        return self.source.as_uri(), "file"

    def new_manager(self, config=None, **options):
        manager = WorkspaceManager(config or self.config, **options)
        self.addCleanup(self.close_leases, manager)
        return manager

    @staticmethod
    def close_leases(manager):
        for lease in manager._live.values():
            lease.close()
        manager._live.clear()

    def init(self):
        git(self.source, "init", "--template=", "-b", "develop")

    def commit(self, label):
        (self.source / "version.txt").write_text(label, encoding="utf-8")
        git(self.source, "add", "version.txt")
        git(self.source, "commit", "-m", label)
        return git(self.source, "rev-parse", "HEAD")

    def versions(self):
        self.init()
        first, second = self.commit("V1"), self.commit("V2")
        note(V1=first, V2=second)
        return first, second

    def pagination(self):
        self.init()
        sources = {name: (PAGINATION / name).read_bytes() for name in FILES}
        for name in FILES:
            shutil.copyfile(PAGINATION / name, self.source / name)
        git(self.source, "add", *FILES)
        git(self.source, "commit", "-m", "pagination")
        return sources, git(self.source, "rev-parse", "HEAD")

    def prepare(self, task="task", version=None, manager=None):
        return (manager or self.manager).prepare_workspace(task, REPO, version)

    def history(self, task="task"):
        with self.db.transaction() as conn:
            return conn.execute("SELECT * FROM workspace_history WHERE task_id=?", (task,)).fetchone()

    def archived(self, task="task", status="succeeded"):
        self.assertIsNone(self.db.get(task))
        row = self.history(task)
        self.assertIsNotNone(row)
        self.assertEqual(row["preparation_status"], status)
        self.assertEqual(row["cleanup_status"], "cleaned")
        note(archived=task, preparation=status, duration_ms=row["duration_ms"],
             size_bytes=row["workspace_size_bytes"], error=row["error_message"])
        return row

    def verified(self, result, sha, content=None):
        path = Path(result.workspace_path)
        self.assertTrue(path.is_absolute())
        row = self.db.get(result.task_id)
        self.assertEqual(row["workspace_status"], "ready")
        self.assertEqual(row["workspace_path"], str(path))
        self.assertEqual(row["commit_id"], sha)
        self.assertEqual(result.commit_id, sha)
        head = git(path, "rev-parse", "--verify", "HEAD")
        self.assertEqual(head, sha)
        self.assertEqual((path / ".git" / "HEAD").read_text().strip(), sha)
        self.assertEqual(result.resolved_default_branch, "develop")
        self.assertEqual(row["resolved_default_branch"], "develop")
        self.assertEqual(row["requested_version"], result.requested_version)
        if content:
            self.assertEqual((path / "version.txt").read_text(), content)
        note(task=result.task_id, head=head, sqlite=row["commit_id"], result=result.commit_id,
             branch=result.resolved_default_branch, content=content, directory=path.parent.name)
        return path

    def stages(self, task="task"):
        return [e["stage"] for e in self.events if e["task_id"] == task]

    @contextmanager
    def fails(self, code):
        with self.assertRaisesRegex(EnvironmentOperationError, code) as caught:
            yield
        self.assertIsNotNone(caught.exception.__cause__)
        note(expected_error=code, observed=str(caught.exception))

    def retained_manager(self, *tasks):
        return self.new_manager(replace(self.config, keep_workspace=True,
                                        trusted_debug_tasks=frozenset(tasks)))
