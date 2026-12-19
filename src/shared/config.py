"""Read the application's immutable policy once, independently of the current directory."""

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

_DEFAULTS = Path(__file__).resolve().parents[1] / "config" / "defaults.toml"


@dataclass(frozen=True)
class Runtime:
    task_timeout_seconds: int
    finalization_reserve_seconds: int


@dataclass(frozen=True)
class Workspace:
    workspace_timeout_seconds: int
    remote_query_timeout_seconds: int
    git_clone_timeout_seconds: int
    git_fetch_timeout_seconds: int
    git_checkout_timeout_seconds: int
    max_workspace_size_mb: int
    max_total_workspace_size_mb: int


@dataclass(frozen=True)
class SandboxLimits:
    max_concurrent: int
    cpu_cores: int
    memory_bytes: int
    tmpfs_bytes: int
    pids_limit: int
    max_output_bytes: int
    startup_timeout_seconds: int
    cleanup_timeout_seconds: int


@dataclass(frozen=True)
class Prescan:
    target_ms: int
    timeout_ms: int
    ast_target_ms: int
    ast_timeout_ms: int
    ast_file_bytes: int
    ast_total_bytes: int


@dataclass(frozen=True)
class Discovery:
    discovery_timeout_seconds: int
    adapter_timeout_seconds: int


@dataclass(frozen=True)
class Execution:
    test_timeout_seconds: int
    max_test_runs: int
    max_tool_output_chars: int


@dataclass(frozen=True)
class AppConfig:
    runtime: Runtime
    workspace: Workspace
    sandbox: SandboxLimits
    prescan: Prescan
    discovery: Discovery
    execution: Execution


# Upper bounds are enforced even if a local edit would relax the agreed policy.
_MAXIMUM = {
    "runtime": dict(task_timeout_seconds=120, finalization_reserve_seconds=120),
    "workspace": dict(workspace_timeout_seconds=20, remote_query_timeout_seconds=3,
                      git_clone_timeout_seconds=15, git_fetch_timeout_seconds=8,
                      git_checkout_timeout_seconds=3, max_workspace_size_mb=1024,
                      max_total_workspace_size_mb=5120),
    "sandbox": dict(max_concurrent=1, cpu_cores=2, memory_bytes=1 << 30,
                    tmpfs_bytes=64 << 20, pids_limit=128, max_output_bytes=1 << 20,
                    startup_timeout_seconds=5, cleanup_timeout_seconds=2),
    "prescan": dict(target_ms=200, timeout_ms=1000, ast_target_ms=100,
                    ast_timeout_ms=500, ast_file_bytes=256 << 10, ast_total_bytes=2 << 20),
    "discovery": dict(discovery_timeout_seconds=10, adapter_timeout_seconds=1),
    "execution": dict(test_timeout_seconds=15, max_test_runs=2, max_tool_output_chars=4000),
}


def _parse(raw: dict) -> AppConfig:
    groups = {}
    for group in fields(AppConfig):
        name = group.name
        values = raw.get(name)
        if not isinstance(values, dict):
            key = fields(group.type)[0].name
            raise ValueError(f"{name}.{key}: required configuration table '{name}' missing or invalid")
        for key, maximum in _MAXIMUM[name].items():
            if key not in values:
                raise ValueError(f"{name}.{key}: missing")
            if type(values[key]) is not int or not 0 < values[key] <= maximum:
                raise ValueError(f"{name}.{key}: expected an integer in [1, {maximum}]")
        for key in values.keys() - _MAXIMUM[name].keys():
            raise ValueError(f"{name}.{key}: unknown field")
        groups[name] = group.type(**values)
    for name in raw.keys() - groups.keys():
        raise ValueError(f"{name}: unknown group")
    config = AppConfig(**groups)
    if config.runtime.finalization_reserve_seconds >= config.runtime.task_timeout_seconds:
        raise ValueError("runtime.finalization_reserve_seconds: must leave usable time")
    if config.workspace.max_workspace_size_mb > config.workspace.max_total_workspace_size_mb:
        raise ValueError("workspace.max_workspace_size_mb: exceeds total limit")
    if config.sandbox.tmpfs_bytes > config.sandbox.memory_bytes:
        raise ValueError("sandbox.tmpfs_bytes: exceeds memory limit")
    scan = config.prescan
    for smaller, larger in (("target_ms", "timeout_ms"), ("ast_target_ms", "ast_timeout_ms"),
                            ("ast_timeout_ms", "timeout_ms"), ("ast_file_bytes", "ast_total_bytes")):
        if getattr(scan, smaller) > getattr(scan, larger):
            raise ValueError(f"prescan.{smaller}: exceeds {larger}")
    if config.discovery.adapter_timeout_seconds > config.discovery.discovery_timeout_seconds:
        raise ValueError("discovery.adapter_timeout_seconds: exceeds discovery limit")
    return config


def _load_defaults() -> AppConfig:
    with _DEFAULTS.open("rb") as source:
        return _parse(tomllib.load(source))


DEFAULTS = _load_defaults()
