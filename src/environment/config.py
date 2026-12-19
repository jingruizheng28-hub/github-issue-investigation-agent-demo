"""Local workspace policy. Task deadlines and test quotas belong to Runtime."""

import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from shared.config import DEFAULTS

_LOCAL = Path(__file__).resolve().parents[1] / ".env.workspace.json"
MB = 1024 * 1024


def _data_dir() -> Path:
    if "ISSUE_AGENT_DATA_DIR" in os.environ:
        return Path(os.environ["ISSUE_AGENT_DATA_DIR"])
    try:
        settings = _LOCAL.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Path(os.environ["LOCALAPPDATA"]) / "IssueAgent"
    return Path(json.loads(settings)["data_dir"])


@dataclass(frozen=True)
class WorkspaceConfig:
    data_dir: Path = field(default_factory=_data_dir)
    workspace_timeout_seconds: float = DEFAULTS.workspace.workspace_timeout_seconds
    remote_query_timeout_seconds: float = DEFAULTS.workspace.remote_query_timeout_seconds
    git_clone_timeout_seconds: float = DEFAULTS.workspace.git_clone_timeout_seconds
    git_fetch_timeout_seconds: float = DEFAULTS.workspace.git_fetch_timeout_seconds
    git_checkout_timeout_seconds: float = DEFAULTS.workspace.git_checkout_timeout_seconds
    max_workspace_size_mb: float = DEFAULTS.workspace.max_workspace_size_mb
    max_total_workspace_size_mb: float = DEFAULTS.workspace.max_total_workspace_size_mb
    keep_workspace: bool = False
    trusted_debug_tasks: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        path = Path(self.data_dir)
        if not path.is_absolute() or ".." in path.parts or path == path.parent:
            raise ValueError("data_dir must be an absolute application directory")
        object.__setattr__(self, "data_dir", path)
        if (type(self.keep_workspace) is not bool
                or not isinstance(self.trusted_debug_tasks, (set, frozenset))
                or not all(isinstance(task, str) and task.strip()
                           for task in self.trusted_debug_tasks)):
            raise ValueError("Expected a boolean and an explicit set of trusted task IDs")
        object.__setattr__(self, "trusted_debug_tasks", frozenset(self.trusted_debug_tasks))
        for name, value in vars(self).items():
            if name.endswith(("_seconds", "_mb")):
                if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"Expected a positive finite {name}")
