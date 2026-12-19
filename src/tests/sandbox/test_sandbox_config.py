import json
import os
import tempfile
import tomllib
import unittest
from contextlib import chdir
from dataclasses import FrozenInstanceError, asdict
from pathlib import Path
from unittest.mock import patch

from environment import WorkspaceConfig
from shared import config

from .support import note


class PublicPolicy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_S01_defaults_are_shared_and_repository_cannot_override(self):
        settings = config.DEFAULTS
        (self.root / "config").mkdir()
        (self.root / "config" / "defaults.toml").write_text("[sandbox]\nmax_concurrent=10\n")
        with chdir(self.root):
            self.assertEqual(config._load_defaults(), settings)
            workspace = WorkspaceConfig(self.root)
        for key, value in asdict(settings.workspace).items():
            self.assertEqual(getattr(workspace, key), value)
        self.assertEqual((settings.runtime.task_timeout_seconds,
                          settings.runtime.finalization_reserve_seconds), (120, 20))
        self.assertEqual((settings.sandbox.max_concurrent, settings.sandbox.cpu_cores,
                          settings.sandbox.tmpfs_bytes, settings.sandbox.memory_bytes,
                          settings.sandbox.pids_limit, settings.sandbox.max_output_bytes,
                          settings.sandbox.startup_timeout_seconds,
                          settings.sandbox.cleanup_timeout_seconds),
                         (1, 2, 64 << 20, 1 << 30, 128, 1 << 20, 5, 2))
        self.assertEqual((settings.discovery.discovery_timeout_seconds,
                          settings.execution.test_timeout_seconds,
                          settings.execution.max_test_runs,
                          settings.execution.max_tool_output_chars), (10, 15, 2, 4000))
        with self.assertRaises(FrozenInstanceError):
            settings.sandbox.max_concurrent = 2
        note(policy=asdict(settings), local_override=False)

    def test_S01_missing_bad_type_out_of_range_and_invalid_relations(self):
        raw = tomllib.loads(config._DEFAULTS.read_text(encoding="utf-8"))
        for group, fields in raw.items():
            for field in fields:
                for invalid in (None, False, 1.5, "1", -1, 0, 2**40):
                    candidate = {**raw, group: fields.copy()}
                    if invalid is None:
                        del candidate[group][field]
                    else:
                        candidate[group][field] = invalid
                    with self.subTest(group=group, field=field, invalid=invalid):
                        with self.assertRaisesRegex(ValueError, group + r"\." + field):
                            config._parse(candidate)
        for group, key, value, bad in (
                ("runtime", "finalization_reserve_seconds", 120, "finalization_reserve_seconds"),
                ("sandbox", "max_concurrent", 2, "max_concurrent"),
                ("sandbox", "memory_bytes", 64, "tmpfs_bytes"),
                ("sandbox", "network", 1, "network"),
                ("workspace", "max_total_workspace_size_mb", 1, "max_workspace_size_mb")):
            with self.assertRaisesRegex(ValueError, group + r"\." + bad):
                config._parse({**raw, group: {**raw[group], key: value}})
        note(invalid_fields_tested=sum(len(section) for section in raw.values()),
             invalid_values_per_field=7, relational_and_extra=5)

    def test_S01_data_directory_precedence_and_pr1_validation(self):
        local = self.root / ".env.workspace.json"
        with patch("environment.config._LOCAL", local), patch.dict(
                os.environ, {"LOCALAPPDATA": str(self.root)}, clear=True):
            self.assertEqual(WorkspaceConfig().data_dir, self.root / "IssueAgent")
            local.write_text(json.dumps({"data_dir": str(self.root / "settings")}), encoding="utf-8")
            self.assertEqual(WorkspaceConfig().data_dir, self.root / "settings")
            os.environ["ISSUE_AGENT_DATA_DIR"] = str(self.root / "environment")
            self.assertEqual(WorkspaceConfig().data_dir, self.root / "environment")
            with self.assertRaises(ValueError):
                WorkspaceConfig(workspace_timeout_seconds=0)
            with self.assertRaises(ValueError):
                WorkspaceConfig(Path("relative"))
        note(priority=["ISSUE_AGENT_DATA_DIR", ".env.workspace.json", "LOCALAPPDATA"])
