"""Offline regressions, explicitly scoped to avoid Git mutations and external calls.

Fixed* classes reuse the existing test methods and assertions. Only the fixture
transport/setup is replaced. No original test source or user workspace is changed.
"""
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from tests.fakes import REPO
from tests.sandbox import test_discovery_contract, test_discovery_scan
from tests.sandbox import test_runtime_results, test_sandbox_execution, test_round2
from tests.workspaces import test_workspace_ownership, test_workspace_pending
from tests.workspaces import test_workspace_recovery, test_workspace_units

from .fixture import Snapshot
from .support import note


class _Local:
    def prepare(self, files=None, task="fixture"):
        if files is None:
            files = {"sample.py": "import unittest\n"}
        return Snapshot(files).prepare(self.manager, task)


class FixedSandbox(_Local, test_sandbox_execution.ControlledChecks):
    pass


class FixedManifest(_Local, test_discovery_scan.ManifestChecks):
    pass


class FixedHandoff(_Local, test_discovery_contract.HandoffChecks):
    pass


class _Versions:
    def versions(self):
        self.a1 = Snapshot({"version.txt": "V1"})
        self.a2 = Snapshot({"version.txt": "V2"})
        return self.a1.sha, self.a2.sha

    def prepare(self, task="task", version=None, manager=None):
        if not hasattr(self, "a1"):
            self.versions()
        sample = self.a1 if version == self.a1.sha else self.a2
        with sample.transport(REPO):
            return (manager or self.manager).prepare_workspace(task, REPO, version)


class FixedLocks(_Versions, test_workspace_pending.PendingLocks):
    pass


class FixedOwnership(_Versions, test_workspace_ownership.Ownership):
    pass


class FixedUnits(_Versions, test_workspace_units.Units):
    pass


class FixedRecovery(_Versions, test_workspace_recovery.Recovery):
    pass


class ReaderWindowsCleanup(test_round2.ReaderTests):
    """Allow Windows to release a killed child's last file handle after assertions."""
    def enterContext(self, cm):
        if os.name != "nt" or not isinstance(cm, tempfile.TemporaryDirectory):
            return super().enterContext(cm)
        root = Path(cm.name).resolve(strict=True)
        if root.parent != Path(tempfile.tempdir).resolve(strict=True):
            raise RuntimeError("Unowned temporary directory")
        self.addCleanup(self._dispose, cm, root)
        return cm.__enter__()

    @staticmethod
    def _dispose(cm, root):
        # Retry only the owned test directory cleanup. Do not change reader
        # budgets, rerun test bodies, suppress an assertion, or relax ACLs.
        for attempt in range(6):
            path = Path(cm.name)
            if path.is_symlink() or path.is_junction() or path.resolve() != root:
                raise RuntimeError("Temporary path changed")
            try:
                cm.cleanup()
                return
            except PermissionError as exc:
                if attempt == 5 or exc.winerror not in (5, 32, 33):
                    raise
                note(after_assertions="PR3 fixture busy", winerror=exc.winerror, retry=attempt + 1)
                time.sleep(.05)


class FixedRuntime(test_runtime_results.RuntimeChecks):
    def setUp(self):
        # The original setUp calls init, add, commit on a new Git repository.
        # Substitute only those three fixture operations.
        with patch.object(test_runtime_results, "git") as git:
            super().setUp()
            git.assert_called_once_with(self.source, "add", "test_sample.py")

    def init(self):
        pass

    def commit(self, label):
        sample = Snapshot({"test_sample.py": test_runtime_results.SOURCE, "version.txt": label})
        self.enterContext(sample.transport(REPO))
        return sample.sha


# The two omitted Ownership cases exercise real Git clone/discard behavior.
TARGETS = [
    "tests.workspaces.test_workspace_units.Units.test_U01_invalid_inputs_and_local_config",
    "tests.workspaces.test_workspace_units.Units.test_U06_default_branch_requires_both_head_facts",
    "tests.workspaces.test_workspace_recovery.Recovery.test_F10_orphan_is_diagnosed_only",
    *[__name__ + ".FixedUnits." + name for name in dir(FixedUnits)
      if name.startswith(("test_U02_", "test_U03_", "test_U05_", "test_U09_", "test_U10_"))],
    *[__name__ + ".FixedRecovery." + name for name in dir(FixedRecovery)
      if name.startswith(("test_F07_", "test_F08_"))],
    __name__ + ".FixedLocks",
    *[__name__ + ".FixedOwnership." + name for name in dir(FixedOwnership)
      if name.startswith("test_R1_") and name not in {
          "test_R1_discard_uses_the_same_preflight", "test_R1_preparing_repo_is_protected"}],
    __name__ + ".FixedSandbox",
    __name__ + ".FixedManifest",
    __name__ + ".FixedHandoff",
    __name__ + ".FixedRuntime",
    "tests.sandbox.test_sandbox_config",
    "tests.sandbox.test_discovery_contract.EventChecks",
    "tests.sandbox.test_discovery_scan.ScanChecks",
    "tests.sandbox.test_round2.ReceiptTests",
    "tests.sandbox.test_round2.EvidenceTests",
    __name__ + ".ReaderWindowsCleanup",
    "tests.sandbox.test_round3",
    "tests.sandbox.test_round4",
    "tests.sandbox.test_results",
    "tests.sandbox.test_runtime_results.CleanupRetries",
    "tests.sandbox.test_legacy_runtime",
    "tests.test_execution",
    "tests.test_budget",
    "tests.test_shared_contracts",
    "tests.test_runtime",
    "tests.test_tools",
    "tests.test_integration_fake",
    "tests.test_agent_loop",
    "tests.test_report",
    "tests.phase1_acceptance.test_evidence",
    "tests.phase1_acceptance.test_judge",
    "tests.phase1_acceptance.test_report",
]
