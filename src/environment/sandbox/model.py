"""B-internal plans, execution facts and monotonic deadlines. No quota accounting."""
import json
import math
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from sandbox_images.rules import CASES, PARAMETERS, PaginationSpec
from shared.config import DEFAULTS

from ..discovery.scan import priority, source_path
from ..storage import _identity, _plain_file

DISCOVER = "DISCOVER"
RUN_TESTS = "RUN_TESTS"
_LIMITS = {
    DISCOVER: DEFAULTS.discovery.discovery_timeout_seconds,
    RUN_TESTS: DEFAULTS.execution.test_timeout_seconds,
}
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)
_GROUP = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
CONTAINER_ID = re.compile(r"[a-f0-9]{64}")


MAX_PLAN = 2 * 1024 * 1024
MAX_RECORD = 256 * 1024


@dataclass(frozen=True)
class Binding:
    template_id: str
    target_module: str
    target_function: str
    parameter_map: tuple[tuple[str, str], ...]
    pagination: PaginationSpec | None = None
    definition_line: int | None = None


@dataclass(frozen=True)
class ExecutionPlan:
    modules: tuple[str, ...]
    group_id: str | None = None
    execution_type: str = "repository_module"
    binding: Binding | None = None
    relative_path: str | None = None
    import_root: str = "."
    extra_root: str | None = None
    selected_case_ids: tuple[str, ...] = ()
    source_hash: str | None = None
    discovery: bytes | None = None

    @property
    def scoped(self):
        return self.discovery is not None or self.relative_path is not None

    def payload(self):
        if self.discovery is not None:
            return self.discovery
        data = asdict(self)
        del data["discovery"]
        return json.dumps(data, separators=(",", ":")).encode("ascii")


@dataclass(frozen=True)
class SandboxResult:
    status: Literal["completed", "rejected", "timed_out", "error"]
    started: bool | None
    exit_code: int | None
    data: dict
    output: dict
    duration_ms: int


class Fault(Exception):
    """Only controlled messages may cross the diagnostic boundary."""

    def __init__(self, code: str, message: str, *, rejected=False):
        super().__init__(message)
        self.code = code
        self.rejected = rejected


def _valid_binding(binding, ids):
    if (type(binding) is not Binding or type(binding.template_id) is not str
            or binding.template_id not in CASES or type(binding.target_module) is not str
            or len(binding.target_module) > 16384 or not _MODULE.fullmatch(binding.target_module)
            or type(binding.target_function) is not str or len(binding.target_function) > 512
            or not re.fullmatch(r"[A-Za-z]\w*", binding.target_function, re.ASCII)
            or type(binding.definition_line) is not int or not 0 < binding.definition_line < 2 ** 31
            or type(binding.parameter_map) is not tuple):
        return False
    if binding.template_id == "pagination":
        if type(binding.pagination) is not PaginationSpec or not binding.pagination.valid():
            return False
    elif binding.pagination is not None:
        return False
    params = PARAMETERS[binding.template_id]
    pairs = binding.parameter_map
    return (len(pairs) == len(params) and all(
        type(pair) is tuple and len(pair) == 2 and all(type(x) is str for x in pair)
        and pair[0] in params and pair[1] in params[pair[0]] for pair in pairs)
        and len(dict(pairs)) == len(params)
        and ids == tuple(i for i in CASES[binding.template_id] if i in ids))


def _valid_scope(operation, plan):
    if operation == DISCOVER:
        return (type(plan.discovery) is bytes and 0 < len(plan.discovery) <= MAX_PLAN
                and plan == ExecutionPlan((), discovery=plan.discovery))
    ids = plan.selected_case_ids
    if (plan.discovery is not None or type(plan.relative_path) is not str
            or type(plan.import_root) is not str or type(plan.source_hash) is not str
            or not re.fullmatch("[a-f0-9]{64}", plan.source_hash)
            or plan.extra_root not in (None, "src") or type(ids) is not tuple or not ids
            or any(type(i) is not str or len(i) > 512 or not _MODULE.fullmatch(i) for i in ids)
            or sum(map(len, ids)) > MAX_RECORD or not priority(plan.relative_path)):
        return False
    if plan.execution_type == "repository_module":
        if len(plan.modules) != 1 or plan.binding is not None:
            return False
        name, = plan.modules
        if not all(i.startswith(name + ".") for i in ids):
            return False
    elif plan.execution_type == "builtin_template":
        if plan.modules or plan.extra_root is not None or not _valid_binding(plan.binding, ids):
            return False
        name = plan.binding.target_module
    else:
        return False
    prefix = "" if plan.import_root == "." else plan.import_root + "/"
    return (not any(p in ("", ".", "..") or "\\" in p or ":" in p or "\x00" in p
                    for p in plan.relative_path.split("/"))
            and plan.relative_path == prefix + name.replace(".", "/") + ".py"
            and len(plan.payload()) <= MAX_PLAN)


def validate(task_id, operation, image_id, plan, seconds) -> float:
    if type(task_id) is not str or not task_id.strip():
        raise Fault("INVALID_TASK", "Expected a task identifier", rejected=True)
    if type(operation) is not str or operation not in _LIMITS:
        raise Fault("INVALID_OPERATION", "Unknown sandbox operation", rejected=True)
    if type(image_id) is not str or not IMAGE_ID.fullmatch(image_id):
        raise Fault("INVALID_IMAGE", "Expected a registered image ID", rejected=True)
    if (type(plan) is not ExecutionPlan or type(plan.modules) is not tuple
            or type(plan.execution_type) is not str
            or any(type(m) is not str or not _MODULE.fullmatch(m) for m in plan.modules)
            or len(set(plan.modules)) != len(plan.modules)
            or sum(len(m) + 1 for m in plan.modules) > 16384
            or (not _valid_scope(operation, plan) if plan.scoped
                else not plan.modules or plan != ExecutionPlan(plan.modules, plan.group_id))
            or (operation == DISCOVER and plan.group_id is not None)
            or (operation == RUN_TESTS and (type(plan.group_id) is not str
                                            or not _GROUP.fullmatch(plan.group_id)))):
        raise Fault("INVALID_PLAN", "Invalid operation, group scope or binding", rejected=True)
    if (type(seconds) not in (int, float) or seconds <= 0
            or (type(seconds) is float and not math.isfinite(seconds))):
        raise Fault("NO_TIME", "No valid operation time available", rejected=True)
    return min(seconds, _LIMITS[operation])


def check_modules(repo: Path, plan: ExecutionPlan) -> None:
    """A plan identifies Python sources, never an external path or executable."""
    if plan.relative_path is not None:
        source_path(repo, plan.relative_path)
        return
    for name in plan.modules:
        *parents, leaf = name.split(".")
        folder = repo
        for part in parents:
            folder = folder / part
            _identity(folder)
        _plain_file(folder / (leaf + ".py"))


@dataclass(frozen=True)
class Deadline:
    end: float
    clock: Callable[[], float]

    def remaining(self) -> float:
        left = self.end - self.clock()
        if left <= 0:
            raise Fault("TIME_LIMIT", "Stage deadline reached")
        return left

    def check(self) -> None:
        self.remaining()
