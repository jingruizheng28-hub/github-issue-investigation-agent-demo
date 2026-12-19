"""Explicit tool policy and host-bound dispatch. No provider types or local file I/O."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from enum import Enum
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from shared import TaskStatus

from .context import InvestigationContext, ToolHistory, project_source, test_row, digest, encode, sanitize
from .exploration import ProgressPage, RepositoryExplorationPort, RepositoryPage, Source, valid_path
from .model import ModelToolCall, ToolDefinition
from .runtime import TaskRuntime
from .session import TaskSession

if TYPE_CHECKING:
    from .orchestrator import InvestigationResult


class Permission(Enum):
    READ_ONLY = "read_only"
    BUDGETED_EXECUTION = "budgeted_execution"


@dataclass(frozen=True)
class ToolResult:
    tool: str
    invocation_id: str
    commit_id: str
    data: tuple[dict, ...]
    summary: str
    evidence_ids: tuple[str, ...]
    truncated: bool
    error: str | None = None

    @property
    def success(self):
        return self.error is None


@dataclass(frozen=True)
class Tool:
    definition: ToolDefinition
    permission: Permission
    timeout: int
    handler: Callable[[dict, float], Awaitable[tuple[list[dict], bool]]]


class ToolRegistry:
    """Host registrations only. Schemas are flat closed objects with scalar arguments."""

    def __init__(self):
        self._tools = {}

    def register(self, tool: Tool):
        if not isinstance(tool, Tool) or not isinstance(tool.definition, ToolDefinition):
            raise ValueError("Invalid tool definition")
        definition = tool.definition
        schema = definition.input_schema
        if (not isinstance(definition.name, str) or not re.fullmatch("[a-z_]{1,64}", definition.name)
                or definition.name in self._tools or not isinstance(definition.description, str)
                or not definition.description.strip() or type(tool.timeout) is not int
                or not 1 <= tool.timeout <= 15 or not isinstance(tool.permission, Permission)
                or not callable(tool.handler) or not isinstance(schema, dict)
                or schema.get("type") != "object" or schema.get("additionalProperties") is not False
                or not isinstance(schema.get("properties"), dict)):
            raise ValueError("Invalid or duplicate tool")
        try:
            Draft202012Validator.check_schema(schema)
            encode(schema)
        except (SchemaError, TypeError) as exc:
            raise ValueError("Invalid tool schema") from exc
        props = schema["properties"]
        if (not set(schema.get("required", [])) <= props.keys()
                or set(props) & {"task_id", "workspace_path", "commit_id", "timeout_seconds"}
                or any(not isinstance(v, dict) or v.get("type") not in ("integer", "string")
                       for v in props.values())):
            raise ValueError("Unsupported tool parameters")
        self._tools[definition.name] = Tool(deepcopy(definition), tool.permission,
                                            tool.timeout, tool.handler)

    def definitions(self, permissions: frozenset[Permission]) -> tuple[ToolDefinition, ...]:
        return tuple(deepcopy(tool.definition) for tool in self._tools.values()
                     if tool.permission in permissions)

    def __contains__(self, name):
        return name in self._tools

    def validate(self, call: ModelToolCall, permissions: frozenset[Permission], limit: int):
        if not isinstance(call, ModelToolCall) or type(call.name) is not str:
            raise ValueError
        tool = self._tools.get(call.name)
        if not tool:
            raise LookupError
        if tool.permission not in permissions:
            raise PermissionError
        args = call.arguments
        if (type(args) is not dict or len(args) > len(tool.definition.input_schema["properties"])
                or any(type(k) is not str or type(v) not in (str, int) for k, v in args.items())
                or (call.call_id is not None and type(call.call_id) is not str)
                or len(encode([call.name, args, call.call_id]).encode()) > limit
                or not Draft202012Validator(tool.definition.input_schema).is_valid(args)
                or any(type(v) is str and (not v.strip() or "\0" in v) for v in args.values())
                or ("test_id" in args and not _public_id(args["test_id"]))
                or ("path" in args and (not valid_path(args["path"])
                                        or sanitize(args["path"]) != args["path"]))):
            raise ValueError
        if call.name == "read_file" and not 0 <= args["end_line"] - args["start_line"] < 100:
            raise ValueError
        return tool, args.copy()


def _public_id(value):
    return (type(value) is str and 1 <= len(value) <= 128 and value.isprintable()
            and sanitize(value) == value)


def _catalogue(owner):
    registry = ToolRegistry()
    path = {"type": "string", "minLength": 1, "maxLength": 240}
    limit = {"type": "integer", "minimum": 1, "maximum": 20}
    continuation = {"type":"string","pattern":"^[0-9a-f]{16}-[1-9][0-9]*$",
                    "description":"Prior invocation ID marked next. Repeat the same arguments."}
    line = {"type": "integer", "minimum": 1, "maximum": 1_000_000}

    def add(name, description, properties, required, handler, permission=Permission.READ_ONLY):
        definition = ToolDefinition(name, description, {
            "type": "object", "properties": properties, "required": required,
            "additionalProperties": False,
        })
        registry.register(Tool(definition, permission, 15 if permission is Permission.BUDGETED_EXECUTION
                               else 5, handler))

    add("list_repository_files", "List files under an optional relative directory.",
        {"path": path, "limit": limit, "position": continuation}, [], owner._list)
    add("search_code", "Find literal text in repository files.",
        {"query": {"type": "string", "minLength": 1, "maxLength": 160}, "limit": limit, "position": continuation},
        ["query"], owner._search)
    add("read_file", "Read up to 100 lines inclusive from a relative file.",
        {"path": path, "start_line": line, "end_line": line},
        ["path", "start_line", "end_line"], owner._read)
    add("get_repository_metadata", "Show repository identity and pinned revision.",
        {}, [], owner._metadata)
    add("get_test_catalog", "List public test IDs and descriptions.", {}, [], owner._catalog)
    add("run_registered_test", "Request a registered test group through Runtime.",
        {"test_id": {"type": "string", "minLength": 1, "maxLength": 128}},
        ["test_id"], owner._test, Permission.BUDGETED_EXECUTION)
    return registry


class ToolExecutor:
    """One trusted session per executor. Dispatch only a host-attributed proposal."""

    def __init__(self, runtime: TaskRuntime, task: TaskSession, repository: RepositoryExplorationPort,
                 context: InvestigationContext, *, allow_tests=False, input_bytes=2048,
                 output_chars=4000):
        if not context.matches(task) or input_bytes < 1 or output_chars < 512:
            raise ValueError("Invalid tool binding or limits")
        self._runtime, self._task, self._repo = runtime, task, repository
        self.context = context
        self._identity = (task.task_id, task.workspace.commit_id)
        self._permissions = frozenset(Permission) if allow_tests is True else frozenset(
            [Permission.READ_ONLY])
        self._registry = _catalogue(self)
        self._input = input_bytes
        self._output = min(4000, output_chars, task.budget.config.max_tool_output_chars)
        self._positions = {}
        self._lock = asyncio.Lock()

    def definitions(self):
        return self._registry.definitions(self._permissions)

    def bound_to(self, task):
        return task is self._task and self.context.matches(task) and (
            task.task_id, task.workspace.commit_id) == self._identity

    async def execute(self, proposal: "InvestigationResult") -> ToolResult:
        """Use the orchestrator's task and commit envelope, never model-supplied identity."""
        async with self._lock:
            task = self._task
            self._page = None
            progress = None
            start = self._runtime.clock()
            name, arguments = "unknown", {}
            usable = seconds = test_index = None
            rows, fingerprints, truncated, error = (), (), False, None
            if not self.bound_to(task) or (proposal.task_id, proposal.commit_id) != self._identity:
                error = "authorization"
            elif task.status is not TaskStatus.READY:
                error = "lifecycle"
            elif task.budget.usable_seconds() <= 0:
                if task.budget.is_expired():
                    task.status = TaskStatus.TIMED_OUT
                error = "deadline"
            else:
                try:
                    call, = proposal.response.tool_calls
                    if isinstance(call, ModelToolCall) and type(call.name) is str and (
                            call.name in self._registry):
                        name = call.name
                    tool, args = self._registry.validate(call, self._permissions, self._input)
                except PermissionError:
                    error = "authorization"
                except LookupError:
                    error = "unknown_tool"
                except (ValueError, TypeError, AttributeError):
                    error = "validation"
                else:
                    arguments = {k: ("[withheld]" if k in ("query","position") else v) for k, v in args.items()}
                    try:
                        usable = task.budget.usable_seconds()
                        seconds = min(tool.timeout, usable)
                        if seconds <= 0:
                            raise TimeoutError
                        cutoff = self._runtime.clock() + seconds
                        before = len(task.test_results)
                        async with asyncio.timeout(seconds):
                            items, truncated = await tool.handler(args, seconds)
                        if name == "run_registered_test":
                            if len(task.test_results) != before + 1:
                                raise ValueError("Missing Runtime result")
                            test_index = before
                        if not self.bound_to(task):
                            raise ValueError
                        if name != "run_registered_test" and self._runtime.clock() >= cutoff:
                            raise TimeoutError
                        fingerprints = tuple(map(digest, items))
                        rows, clipped = self._bound(items, name)
                        truncated |= clipped
                        if self._page is not None:
                            page = self._page
                            if self._runtime.clock()>=cutoff:raise TimeoutError
                            pos = self._repo.next_position(*self._identity,receipt=page.receipt,kept=len(rows))
                            if self._runtime.clock()>=cutoff:raise TimeoutError
                            progress = f"{len(rows)} rows {page.scanned}/{page.total}"
                            if pos is not None:
                                if type(pos) is not str or not re.fullmatch("[0-9a-f]{32}",pos):
                                    raise ValueError
                                self._positions[self.context.next_id] = (self._scope(name,args),pos)
                                progress += " next="+self.context.next_id
                            else:
                                progress += " end" if not truncated else " incomplete"
                    except OverflowError:
                        error, truncated = "output_limit", True
                    except TimeoutError:
                        error = "timeout"
                    except asyncio.CancelledError:
                        error = "cancelled"
                    except Exception:
                        error = "environment"
            if error: rows = ()
            invocation = self.context.next_id
            ids = tuple(f"{invocation}.{i}" for i in range(len(rows)))
            summary = error or progress or f"{name} returned {len(rows)} item(s)"
            if rows and name == "run_registered_test":
                summary = f"{rows[0]['execution_status']} / {rows[0]['test_outcome']}"
            elapsed = int(1000 * (self._runtime.clock() - start))
            self.context._record(ToolHistory(
                *self._identity, invocation, name, encode(arguments), error or "ok", summary,
                elapsed, truncated, ids, tuple(map(encode, rows)),
                fingerprints[:len(rows)], test_index, usable, seconds,
            ))
            if error == "cancelled":
                raise asyncio.CancelledError
            return ToolResult(name, invocation, self._identity[1], rows, summary, ids, truncated, error)

    def _bound(self, items, name):
        """Keep whole provenance and IDs. Only clip text, never a path or line number."""
        rows = []
        for item in items:
            def fits():
                ids = [f"{self.context.next_id}.{i}" for i in range(len(rows) + 1)]
                result = ToolResult(name, self.context.next_id, self._identity[1],
                                    tuple(rows + [item]), "x" * (56 if self._page else 48), tuple(ids), False)
                return len(encode(asdict(result))) <= self._output

            if not fits():
                for key in (() if name == "run_registered_test" else ("text", "description")):
                    if key in item:
                        while item[key] and not fits():
                            item[key] = item[key][:len(item[key]) // 2]
                if self._page and "text" in item and not item["text"]:
                    if not rows:raise OverflowError
                    return tuple(rows),True
                if fits():
                    rows.append(item)
                elif not rows:
                    raise OverflowError
                return tuple(rows), True
            rows.append(item)
        return tuple(rows), False

    def _sources(self, page, args, kind):
        if (not isinstance(page, RepositoryPage) or (page.task_id, page.commit_id) != self._identity
                or type(page.truncated) is not bool or type(page.items) is not tuple
                or len(page.items) > args.get("limit", 10)):
            raise ValueError
        if isinstance(page,ProgressPage):
            if not (type(page.receipt) is str and re.fullmatch("[0-9a-f]{32}",page.receipt)
                    and type(page.scanned) is type(page.total) is int and 0<=page.scanned<=page.total<=1000000):
                raise ValueError
            self._page = page
        rows = []
        for source in page.items:
            if (not isinstance(source, Source) or not valid_path(source.path)
                    or sanitize(source.path) != source.path):
                raise ValueError
            row = {"source_type": kind, "path": source.path}
            if kind == "listing":
                if "path" in args and not source.path.startswith(args["path"] + "/"):
                    raise ValueError
            else:
                first, last = source.start_line, source.end_line
                if (type(first) is not int or type(last) is not int or not 1 <= first <= last
                        or last - first >= 100 or not isinstance(source.text, str)):
                    raise ValueError
                if kind == "file" and (source.path != args["path"] or first < args["start_line"]
                                       or last > args["end_line"]):
                    raise ValueError
                row.update(start_line=first, end_line=last, text=project_source(source.text))
            rows.append(row)
        return rows, page.truncated

    @staticmethod
    def _scope(name,args):
        return digest([name,args.get("path"),args.get("query"),args.get("limit",10)])

    def _position(self,args):
        if "position" not in args:
            return {}
        scope,pos=self._positions[args["position"]]
        name="search_code" if "query" in args else "list_repository_files"
        if scope!=self._scope(name,args):
            raise ValueError("Invalid continuation")
        return {"position":pos}

    async def _list(self, args, seconds):
        page = await self._repo.list_repository_files(
            *self._identity, path=args.get("path"), limit=args.get("limit", 10),
            timeout_seconds=seconds, **self._position(args))
        return self._sources(page, args, "listing")

    async def _search(self, args, seconds):
        page = await self._repo.search_code(
            *self._identity, query=args["query"], limit=args.get("limit", 10),
            timeout_seconds=seconds, **self._position(args))
        return self._sources(page, args, "match")

    async def _read(self, args, seconds):
        page = await self._repo.read_file(*self._identity, **args, timeout_seconds=seconds)
        return self._sources(page, args, "file")

    async def _metadata(self, args, seconds):
        return [{"source_type": "metadata", "repository": self.context.repository,
                 "commit": self.context.commit_id,
                 "default_branch": sanitize(self._task.workspace.resolved_default_branch)}], False

    async def _catalog(self, args, seconds):
        rows = [{"source_type": "catalog", "test_id": entry.test_id,
                 "description": sanitize(entry.description)}
                for entry in self._task.catalog[:50] if _public_id(entry.test_id)]
        return rows, len(rows) != len(self._task.catalog)

    async def _test(self, args, seconds):
        # Synchronous Phase 1 dispatch owns admission, effective timeout and settlement.
        result = self._runtime.run_registered_test(self._task, args["test_id"])
        row, clipped = test_row(result)
        return [row], clipped
