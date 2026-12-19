"""Opt-in only. Keep out of the default test*.py discovery pattern."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from environment import WorkspaceConfig, WorkspaceManager
from environment.checkout import parse_head
from .support import git, note

URL = "https://github.com/pallets/itsdangerous"
OLD = "096c8d42545d3b68ea21a4f890fb2b2d8979c0bd"
SOURCE = "src/itsdangerous/__init__.py"


@unittest.skipUnless(os.getenv("ISSUE_AGENT_LIVE_GITHUB") == "1", "explicit opt-in required")
class PublicGitHub(unittest.TestCase):
    def verify(self, manager, result, selected, branch):
        repo = Path(result.workspace_path)
        row = manager.registry.get(result.task_id)
        head = git(repo, "rev-parse", "--verify", "HEAD")
        self.assertEqual(head, selected)
        self.assertEqual(row["commit_id"], selected)
        self.assertEqual(row["workspace_path"], str(repo))
        self.assertEqual(row["workspace_status"], "ready")
        self.assertEqual(row["resolved_default_branch"], branch)
        self.assertEqual(result.commit_id, selected)
        self.assertEqual(result.resolved_default_branch, branch)
        self.assertEqual(row["requested_version"], result.requested_version)
        source = (repo / SOURCE).read_bytes()
        self.assertTrue(source)
        blob = hashlib.sha1(b"blob %d\0" % len(source) + source).hexdigest()
        self.assertEqual(blob, git(repo, "rev-parse", f"HEAD:{SOURCE}"))
        note(task=result.task_id, selected=selected, head=head, result=result.commit_id,
             sqlite=row["commit_id"], branch=branch, size_bytes=row["workspace_size_bytes"],
             source=SOURCE, blob=blob)
        return repo

    def test_G01_G02_G03(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        manager = WorkspaceManager(WorkspaceConfig(tmp / "data"))
        heads = []

        def observe(output):
            pair = parse_head(output)
            heads.append(pair)
            note(remote_branch=pair[0], remote_head=pair[1])
            return pair

        self.addCleanup(manager.cleanup_workspace, "G01")
        self.addCleanup(manager.cleanup_workspace, "G02")
        with patch("environment.checkout.parse_head", side_effect=observe):
            first = manager.prepare_workspace("G01", URL, None)
            self.assertEqual(len(heads), 1)
            default, initial = heads[0]
            a = self.verify(manager, first, initial, default)
            self.assertIsNone(first.requested_version)
            self.assertNotEqual(initial, OLD, "select another verified historical commit")
            second = manager.prepare_workspace("G02", URL, OLD)
            self.assertEqual(len(heads), 2)
            self.assertEqual(second.requested_version, OLD)
            b = self.verify(manager, second, OLD, heads[1][0])
        self.assertNotEqual(a.parent, b.parent)
        self.assertEqual(self.verify(manager, first, initial, default), a)
        manager.cleanup_workspace("G01")
        self.assertFalse(a.parent.exists())
        self.assertEqual(self.verify(manager, second, OLD, heads[1][0]), b)
        manager.cleanup_workspace("G02")
        manager.cleanup_workspace("G01")
        manager.cleanup_workspace("G02")
        self.assertFalse(b.parent.exists())
        self.assertEqual(manager.registry.current(), [])
        self.assertFalse(manager._live)
        self.assertFalse(list(manager.storage.root.iterdir()))
        with manager.registry.transaction() as db:
            rows = db.execute("""
                SELECT task_id, commit_id, preparation_status, cleanup_status
                FROM workspace_history ORDER BY task_id
            """).fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ("G01", initial, "succeeded", "cleaned"), ("G02", OLD, "succeeded", "cleaned"),
        ])
        note(G03="passed", history=[dict(row) for row in rows], remaining=0)
