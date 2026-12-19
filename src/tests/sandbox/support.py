"""Trusted local fixtures. Nothing from a checkout is imported on the host."""
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from environment.checkout import Checkout, _environment
from environment.config import WorkspaceConfig
from environment.sandbox import RUN_TESTS, ExecutionPlan, Sandbox
# Keep the manager's lifecycle module available to fault injection after patch.dict restores imports.
from environment.sandbox import lifecycle  # noqa: F401

URL = "https://github.com/issue-agent-examples/sandbox"
PAGINATION = Path(__file__).resolve().parents[2] / "cases" / "pagination" / "repo"
SOURCES = ("catalog_client.py", "catalog_service.py", "check_pagination.py")


def workspace_manager():
    # B-PR1 is intentionally checked out without A-PR3. Stand in only for
    # these imports, with one exact fixture URL; use the real PR1 implementation.
    try:
        from environment.workspace import EnvironmentOperationError, WorkspaceManager
    except ModuleNotFoundError as exc:
        if exc.name not in ("agent", "agent.github", "agent.ports", "shared.contracts"):
            raise

        def parse(url):
            if url != URL:
                raise ValueError
            return url.removeprefix("https://github.com/")

        def validate(version):
            if version is not None:
                raise ValueError

        with patch.dict(sys.modules, {
            "agent": SimpleNamespace(),
            "agent.github": SimpleNamespace(parse_repo_url=parse, validate_version=validate),
            "agent.ports": SimpleNamespace(EnvironmentOperationError=RuntimeError),
            "shared.contracts": SimpleNamespace(WorkspaceResult=SimpleNamespace),
        }):
            from environment.workspace import EnvironmentOperationError, WorkspaceManager
    return WorkspaceManager, EnvironmentOperationError


WorkspaceManager, EnvironmentOperationError = workspace_manager()


def note(**facts):
    logging.getLogger("tests.sandbox").info(json.dumps(facts, ensure_ascii=True))


def record(result):
    evidence = asdict(result)
    for stream in ("stdout", "stderr"):
        text = evidence["output"][stream]
        if len(text) > 4096:
            evidence["output"][stream] = dict(retained_bytes=len(text.encode()), tail=text[-96:])
    note(result=evidence)


def git(path, *args):
    if args[0]=='commit':
        from tests.local_objects import snapshot
        return snapshot(path,lambda *a:git(path,*a),args[-1])
    env = _environment(path.parent, "file")
    env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = "2026-12-16T00:00:00+00:00"
    return subprocess.run(
        ["git", "-c", "user.name=Sandbox Fixture", "-c", "user.email=local@example.test",
         "-c", "core.autocrlf=false", "-c", f"core.hooksPath={os.devnull}", *args],
        env=env, cwd=path, capture_output=True, check=True, timeout=10,
    ).stdout.decode().strip()


def prepare(manager, source, task, files):
    source.mkdir()
    git(source, "init", "--template=", "-b", "develop")
    for name, content in files.items():
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content if type(content) is bytes else content.encode())
    git(source, "add", "--", ".")
    git(source, "commit", "-m", "trusted local sandbox fixture")
    with patch.object(Checkout, "_origin", return_value=(source.as_uri(), "file")):
        result = manager.prepare_workspace(task, URL, None)
    repo = Path(result.workspace_path)
    sha = git(source, "rev-parse", "HEAD")
    if sha != result.commit_id or sha != git(repo, "rev-parse", "HEAD"):
        raise AssertionError("Fixture commit mismatch")
    return result


class SandboxCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = WorkspaceConfig(self.root / "application")
        self.manager = WorkspaceManager(self.config)
        self.db = self.manager.registry
        self.addCleanup(self.close_tasks)

    def close_tasks(self):
        for row in self.db.current():
            self.manager.cleanup_workspace(row["task_id"])
        with self.db.transaction() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sandbox_executions WHERE released_at IS NULL"
            ).fetchone())

    def prepare(self, files=None, task="fixture"):
        if files is None:
            files = {"sample.py": "import unittest\n"}
        result = prepare(self.manager, self.root / task, task, files)
        self.assertEqual(self.db.get(task)["commit_id"], result.commit_id)
        return Path(result.workspace_path)

    def pagination(self):
        return self.prepare({name: (PAGINATION / name).read_bytes() for name in SOURCES})

    def execution(self, task="fixture"):
        with self.db.transaction() as db:
            row = db.execute(
                "SELECT * FROM sandbox_executions WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                (task,),
            ).fetchone()
            return dict(row) if row else None

    def invoke(self, module="sample", *, task="fixture", seconds=15, operation=RUN_TESTS,
               image_id=None, plan=None):
        if plan is None:
            plan = ExecutionPlan((module,), "trusted_group" if operation == RUN_TESTS else None)
        result = self.sandbox.execute(task, operation, image_id or self.general, plan, seconds)
        record(result)
        self.assertEqual(set(vars(result)), {"status", "started", "data", "output",
                                             "exit_code", "duration_ms"})
        self.assertGreaterEqual(result.duration_ms, 0)
        return result

    def real_sandbox(self):
        self.sandbox = Sandbox(self.manager)
        self.engine = self.manager.executions.engine
        image = self.sandbox.images["general"]
        self.assertTrue(image.available, image.error_code)
        self.general = image.image_id
