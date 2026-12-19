"""Task-owned repository exploration with synchronous, fail-closed switching."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import islice
import math
import re
import secrets
import sqlite3
import threading
import time

from agent.exploration import RepositoryPage, ProgressPage, valid_path
from agent.ports import EnvironmentOperationError
from shared.config import DEFAULTS
from shared.contracts import IssueInfo

from ..checkout import VerifiedTree
from ..diagnostics import Failure, event
from ..sandbox.attempt import remaining
from ..sandbox.images import check_images
from ..sandbox.lifecycle import EXPLORE
from ..sandbox.model import Fault
from ..workspace import Manifest, WorkspaceManager
from . import reader, scope
from .channel import ReaderContainer
from .progress import Batch, Cursor, Pages


class ExplorationError(EnvironmentOperationError):
    def __init__(self, code, stage):
        self.code, self.stage = code, stage
        super().__init__(f"{code} [{stage}]")


@contextmanager
def _checked(stage):
    try:
        yield
    except ExplorationError:
        raise
    except Exception as exc:
        code = exc.code if isinstance(exc, Fault) else "INVALID_TASK"
        raise ExplorationError(code, stage) from None


def _reference(receipt):
    # Correlate a batch with its acknowledgement without logging a capability.
    return sha256(receipt.encode("ascii")).hexdigest()[:16]


def _task(task_id, commit_id=None):
    if type(task_id) is not str or not task_id.strip():
        raise ExplorationError("INVALID_TASK", "validate")
    if commit_id is not None and (type(commit_id) is not str
                                  or not re.fullmatch("[a-f0-9]{40}", commit_id)):
        raise ExplorationError("INVALID_COMMIT", "validate")


def _validate(task_id, commit_id, mode, value, limit):
    _task(task_id, commit_id)
    if commit_id is None or type(limit) is not int or not 1 <= limit <= 20:
        raise ExplorationError("INVALID_ARGUMENT", "validate")
    if mode == "search":
        if (type(value) is not str or not 1 <= len(value) <= 160 or not value.strip()
                or "\0" in value or re.search(r"[\ud800-\udfff]", value)):
            raise ExplorationError("INVALID_QUERY", "validate")
        if reader.span_of(value) >= 100:
            raise ExplorationError("SPAN_LIMIT", "validate")
        return
    if mode == "read":
        path, first, last = value
        if (type(first) is not int or type(last) is not int or not 1 <= first <= last <= 1_000_000
                or last - first >= 100):
            raise ExplorationError("INVALID_RANGE", "validate")
    else:
        path = value
        if path is None:
            return
    if not valid_path(path) or not reader.allowed(path, directory=mode == "list"):
        raise ExplorationError("ACCESS_DENIED", "validate")


class _Budget:
    def __init__(self, workspaces, task_id, seconds):
        if (type(seconds) not in (float, int) or seconds <= 0
                or type(seconds) is float and not math.isfinite(seconds)):
            raise ExplorationError("INVALID_TIMEOUT", "validate")
        self.clock = workspaces._clock
        self.started = self.clock()
        limit = min(5, seconds)
        self.end = self.started + limit
        self.wall_end = time.monotonic() + limit
        self.provider = workspaces._usable
        self.total = getattr(workspaces, "_remaining", None)
        self.task_id = task_id
        self.cancel = threading.Event()
        self.stage = "queue"
        self.entered = False
        self.execution_id = None
        self.start_file, self.start_line = 0, 1

    def tighten(self):
        observed = self.clock()
        wall = time.monotonic()
        usable = remaining(self.provider, self.task_id, self.remaining())
        if self.total is not None:
            reserve = DEFAULTS.runtime.finalization_reserve_seconds
            left = remaining(self.total, self.task_id, usable + reserve)
            usable = min(usable, max(0, left - reserve))
        self.end = min(self.end, observed + usable)
        self.wall_end = min(self.wall_end, wall + usable)
        self.check()

    def check(self):
        self.remaining()

    def remaining(self):
        if self.cancel.is_set():
            raise Fault("CANCELLED", "Reader cancelled")
        seconds = min(self.end - self.clock(), self.wall_end - time.monotonic())
        if seconds <= 0:
            raise Fault("TIME_LIMIT", "Reader deadline reached")
        return seconds


@dataclass
class _State:
    snapshot: Manifest
    tree: VerifiedTree
    pages: Pages
    terms: tuple[str, ...] = ()
    paths: tuple[str, ...] | None = None
    container: ReaderContainer | None = None
    image: str | None = None


def _idle(manager):
    if getattr(manager, "_reader_probe_unknown", False) is True:
        raise ExplorationError("PROBE_UNKNOWN", "setup")
    with manager.registry.transaction(timeout=0) as db:
        if db.execute("SELECT 1 FROM sandbox_executions WHERE released_at IS NULL "
                      "OR create_pending=1 LIMIT 1").fetchone():
            raise ExplorationError("SANDBOX_BUSY", "setup")


class _Probes:
    """check_images isolates role errors. Latch an unanswered run across roles."""
    def __init__(self, manager):
        self.manager = manager
        engine = manager.executions.engine
        self.identity, self.image = engine.identity, engine.image
        self._probe = engine.probe

    def probe(self, *args):
        _idle(self.manager)
        self.manager._reader_probe_unknown = True
        result = self._probe(*args)
        if type(result) is not dict or not {
                "package", "scripts", "python", "versions", "import_errors"} <= result.keys():
            raise Fault("PROBE_UNKNOWN", "Missing image probe reply")
        self.manager._reader_probe_unknown = False
        return result


def _verify_prefix(state, paths, count, budget):
    """Rehash all prior coverage through the live reader, including empty pages."""
    if count > reader.FILES * 4:
        raise Fault("COVERAGE_GAP", "Verification file limit")
    group, size, calls = [], 0, 0
    for path in (*paths[:count], None):
        length = state.tree.stamps[path][2] if path is not None else 0
        if length > reader.FILE_BYTES:
            continue  # already disclosed as a file_limit gap
        if group and (path is None or len(group) == reader.FILES or size + length > reader.BATCH_BYTES):
            if calls >= 4:
                raise Fault("COVERAGE_GAP", "Verification byte limit")
            budget.tighten()
            facts = state.container.channel.call(
                budget, mode="verify", line=1,
                files=[(p, state.tree.blobs[p]) for p in group],
                sizes=[state.tree.stamps[p][2] for p in group])
            scope.accept(facts, "verify", group, None, (), Cursor())
            group, size, calls = [], 0, calls + 1
        if path is not None:
            group.append(path)
            size += length


class RepositoryExploration:
    """Install once on a dedicated WorkspaceManager before starting investigations.

    With a CatalogManager, reuse its verified offline probes. Without one,
    verify the same v7 images at initialization, outside any task clock.
    """
    def __init__(self, workspaces: WorkspaceManager):
        self._bind(workspaces, approved=False)

    @classmethod
    def _with_approved_sandbox(cls, workspaces):
        """PR7 only. Construct once inside the guard, never accept caller image maps."""
        instance = cls.__new__(cls)
        sandbox = instance._bind(workspaces, approved=True)
        return sandbox, instance

    def _bind(self, workspaces, *, approved):
        self.workspaces = workspaces
        self._gate = threading.Lock()
        self._control = threading.Lock()
        self._states: dict[str, _State] = {}
        self._closed = set()
        self._running: dict[str, _Budget] = {}
        if not workspaces.registry.supports_exploration:
            raise ExplorationError("REGISTRY_UNSUPPORTED", "setup")
        with workspaces._guard:
            if workspaces.exploration is not None:
                raise ExplorationError("ALREADY_BOUND", "setup")
            catalog = workspaces.catalog
            sandbox = None
            if approved:
                from ..sandbox.service import Sandbox
                _idle(workspaces)
                engine = workspaces.executions.engine
                if (catalog is not None or not getattr(engine, "allowed", None)
                        or getattr(engine, "probed", None) != set()
                        or getattr(engine, "probe_unknown", False) is not False):
                    raise ExplorationError("IMAGE_UNAVAILABLE", "setup")
                sandbox = Sandbox(workspaces)
                general = sandbox.images.get("general")
                available = {img.image_id for img in sandbox.images.values() if img.available}
                if (sandbox.workspaces is not workspaces or engine is not workspaces.executions.engine
                        or not general or not general.available or general.role != "general"
                        or available != engine.allowed or available != engine.probed
                        or getattr(engine, "probe_unknown", False) is not False):
                    raise ExplorationError("IMAGE_UNAVAILABLE", "setup")
                _idle(workspaces)
                self._images = {"general": general}
            elif catalog is not None:
                self._images = dict(catalog.sandbox.images)
            else:
                _idle(workspaces)
                self._images = check_images(_Probes(workspaces))
                _idle(workspaces)
                general = self._images.get("general")
                if not general or not general.available:
                    raise ExplorationError("IMAGE_UNAVAILABLE", "setup")
            workspaces.exploration = self
            return sandbox

    def _state(self, task_id, commit=None):
        if task_id in self._closed:
            raise Fault("TASK_CLOSED", "Reader closed", rejected=True)
        snapshot = self.workspaces.manifest(task_id)
        proof = self.workspaces._verified_trees.get(task_id)
        if (not proof or proof[0] is not snapshot
                or (commit is not None and snapshot.commit_id != commit)):
            raise Fault("INVALID_TASK", "Mismatched checkout", rejected=True)
        state = self._states.get(task_id)
        if state is None:
            state = _State(snapshot, proof[1], Pages(snapshot, self.workspaces._clock))
            self._states[task_id] = state
        if state.snapshot is not snapshot or state.tree is not proof[1]:
            raise Fault("INVALID_TASK", "Checkout registration changed", rejected=True)
        return state

    def _verify(self, state):
        return scope.verify_workspace(self.workspaces, state.snapshot, state.tree,
                                      state.snapshot.commit_id)

    def _image(self, task_id):
        with self.workspaces.registry.transaction(timeout=0) as db:
            pins = db.execute("SELECT DISTINCT image_id FROM sandbox_executions WHERE task_id=?",
                              (task_id,)).fetchall()
        if len(pins) > 1:
            raise Fault("IMAGE_CHANGED", "Conflicting task images")
        if pins:
            image = next((i for i in self._images.values() if i.image_id == pins[0][0]), None)
        else:
            image = self._images.get("general")
        if not image or not image.available:
            raise Fault("IMAGE_UNAVAILABLE", "No verified image")
        return image.image_id

    def authorized(self, row, image_id):
        """Internal capability checked just before the common ledger transaction."""
        task_id = row["task_id"]
        state = self._states.get(task_id)
        return (task_id not in self._closed and task_id in self._running
                and state is not None and state.container is not None
                and state.image == image_id == self._image(task_id)
                and self.workspaces.manifest(task_id) is state.snapshot
                and state.snapshot.workspace_id == row["workspace_id"]
                and state.snapshot.commit_id == row["commit_id"])

    @contextmanager
    def _exclusive(self, task_id, stage, *, end=None):
        maximum = DEFAULTS.sandbox.cleanup_timeout_seconds
        try:
            left = remaining(self.workspaces._remaining, task_id, maximum)
        except Fault:
            left = 0
        if end is not None:
            left = min(left, max(0, end - self.workspaces._clock()))
        if not self._gate.acquire(timeout=left):
            raise ExplorationError("SANDBOX_BUSY", stage)
        try:
            yield
        finally:
            self._gate.release()

    def bind_issue(self, task_id: str, issue: IssueInfo | None) -> None:
        _task(task_id)
        with self._exclusive(task_id, "bind"), _checked("bind"):
            state = self._state(task_id)
            row, _ = self._verify(state)
            repo = getattr(issue, "repository_full_name", None)
            if repo is not None and (type(repo) is not str or
                    "https://github.com/" + repo.casefold() != row["repo_url"].casefold()):
                raise Fault("INVALID_ISSUE", "Issue belongs to another repository")
            terms = reader.clues(getattr(issue, "title", ""), getattr(issue, "body", ""))
            if state.paths is not None and terms != state.terms:
                raise Fault("ALREADY_BOUND", "Ordering already established")
            state.terms = terms

    def next_position(self, task_id: str, commit_id: str, *, receipt: str, kept: int) -> str | None:
        """B-internal acknowledgement of the prefix actually retained downstream."""
        _task(task_id, commit_id)
        if commit_id is None:
            raise ExplorationError("INVALID_COMMIT", "acknowledge")
        with self._exclusive(task_id, "acknowledge"), _checked("acknowledge"):
            state = self._state(task_id, commit_id)
            self._verify(state)
            with self._control:
                position = state.pages.next_position(receipt, kept)
            event(task_id, "reader_acknowledge", batch_ref=_reference(receipt),
                  kept=kept, can_continue=position is not None)
            return position

    def _release(self, state, code=None, stage=None):
        if state is not None and state.container is not None:
            state.container.finish(code=code, stage=stage)
            state.container = None

    def _pending(self, task_id=None):
        with self.workspaces.registry.transaction(timeout=0) as db:
            return db.execute("""
                SELECT 1 FROM sandbox_executions WHERE operation=? AND released_at IS NULL
                AND (? IS NULL OR task_id=?)""", (EXPLORE, task_id, task_id)).fetchone()

    @contextmanager
    def testing(self, task_id, end=None):
        _task(task_id)
        with self._exclusive(task_id, "switch", end=end):
            with _checked("switch"):
                with self._control:
                    if task_id in self._running:
                        raise Fault("SANDBOX_BUSY", "Reader is in use")
                state = self._states.get(task_id)
                if state and state.container and state.container.pending and end is not None:
                    raise Fault("RELEASE_PENDING", "Explicit recovery required")
                self._release(state)
                if self._pending():
                    raise Fault("RELEASE_PENDING", "Reader slot still occupied")
                state = self._state(task_id)
                self._verify(state)
            # Leave errors from the actual test with the original PR4 converter.
            yield

    def before_test(self, task_id: str) -> None:
        with self.testing(task_id):
            pass

    def close_task(self, task_id: str) -> None:
        _task(task_id)
        with self._control:
            self._closed.add(task_id)
            if active := self._running.get(task_id):
                active.cancel.set()
        with self._exclusive(task_id, "close"), _checked("close"):
            state = self._states.get(task_id)
            if state is not None:
                state.terms, state.paths = (), None
                state.pages = Pages(state.snapshot, self.workspaces._clock)
                self._release(state)
            if self._pending(task_id):
                raise Fault("RELEASE_PENDING", "Reader slot still occupied")
            self._states.pop(task_id, None)
            if task_id not in self.workspaces._manifests:
                self._closed.discard(task_id)

    def _scan(self, state, budget, mode, value, limit, position):
        row, repo = self._verify(state)
        if state.paths is None:
            state.paths = scope.candidates(state.snapshot, state.tree, state.terms, budget)
        paths = state.paths
        if mode == "list" and value is not None:
            paths = tuple(p for p in paths if p.startswith(value + "/"))
        elif mode == "read":
            if value[0] not in paths:
                raise Fault("NOT_FOUND", "No such registered file", rejected=True)
            paths = (value[0],)
        pages = state.pages
        key = pages.key(mode, value, limit)
        cursor, replay = pages.lookup(key, position)
        budget.start_file, budget.start_line = cursor.scanned, cursor.line
        if state.container and state.container.pending:
            raise Fault("RELEASE_PENDING", "Explicit recovery required")
        budget.tighten()
        if paths:
            image = self._image(budget.task_id)
            if state.image is not None and state.image != image:
                raise Fault("IMAGE_CHANGED", "Different reader image")
            if state.container is None:
                budget.stage = "mount"
                self.workspaces.storage.check_mount(budget.task_id, repo, budget.remaining)
                self._verify(state)
                state.image = image
                state.container = ReaderContainer(self)
                state.container.start(row, repo, image, budget, lambda: self._verify(state))
            else:
                state.container.verify(row, repo, image, budget)
        budget.stage = "scan"
        reason = "end"
        cached = replay is not None or bool(cursor.pending)
        prior = cursor.scanned + int(cached and cursor.line > 1)
        if cached:
            reason = "cached"
        elif cursor.scanned < len(paths):
            selection = paths[cursor.scanned:cursor.scanned + reader.FILES]
            scope.verify_paths(repo, state.tree, selection, budget)
            request = dict(files=[(p, state.tree.blobs[p]) for p in selection],
                           line=cursor.line, mode=mode)
            sizes = [state.tree.stamps[p][2] for p in selection]
            if (len(sizes) >= 64 and max(sizes) <= reader.FILE_BYTES
                    and sum(sizes) <= reader.BATCH_BYTES and prior):
                request["sizes"] = sizes
            if mode == "search":
                request.update(query=value, terms=state.terms)
            elif mode == "read":
                request.update(first=value[1], last=value[2])
            budget.tighten()
            facts = state.container.channel.call(budget, **request)
            budget.stage = "validate_receipt"
            cursor, reason = scope.accept(facts, mode, selection, value, state.terms, cursor)
            if reason == "end" and cursor.scanned < len(paths):
                reason = "file_slice"
        _verify_prefix(state, paths, prior, budget)
        # Recheck earlier coverage too, including a replay of an empty result.
        # This only reads host file identities. Blob reads stay in Docker.
        covered = cursor.scanned + (cursor.line > 1)
        scope.verify_paths(repo, state.tree, islice(paths, covered), budget)
        budget.stage = "return"
        row, _ = self._verify(state)
        if state.container is not None:
            state.container.check_registration(row, state.image, budget)
        budget.tighten()
        if replay is not None:
            return pages, replay, None
        entry = pages.preview(key, position, cursor, len(paths), limit, reason)
        return pages, entry.batch, entry

    def _work(self, budget, commit_id, mode, value, limit, position):
        task_id = budget.task_id
        budget.tighten()
        while not self._gate.acquire(timeout=min(.015, budget.remaining())):
            budget.tighten()
        try:
            budget.stage = "workspace"
            budget.tighten()
            original = self.workspaces._verified_trees.get(task_id)
            if original and original[0].commit_id != commit_id:
                raise Fault("INVALID_TASK", "Mismatched checkout", rejected=True)
            budget.entered = True
            state = self._state(task_id, commit_id)
            # The trusted runtime may have started earlier. This additional
            # ceiling can only shorten its allowance, never reset the task.
            runtime = DEFAULTS.runtime
            budget.end = min(budget.end, state.tree.preparation_started
                             + runtime.task_timeout_seconds - runtime.finalization_reserve_seconds)
            budget.tighten()
            with self.workspaces.use_workspace(task_id):
                return self._scan(state, budget, mode, value, limit, position)
        finally:
            self._gate.release()

    def _abort(self, budget, commit, code):
        if not budget.entered:
            # The caller may already have exhausted the task allowance while
            # an earlier, successful read left its own verified session idle.
            if code not in ("TIME_LIMIT", "CANCELLED", "BUDGET_UNAVAILABLE"):
                return
            state = self._states.get(budget.task_id)
            if not state or state.container is None or state.snapshot.commit_id != commit:
                return
        with self._exclusive(budget.task_id, "abort"):
            state = self._states.get(budget.task_id)
            if state is None:
                return
            if code != "TIME_LIMIT":
                state.pages = Pages(state.snapshot, self.workspaces._clock)
            if state.container and state.container.execution:
                budget.execution_id = state.container.execution["execution_id"]
            if state.container and state.container.pending:
                raise Fault("RELEASE_PENDING", "Explicit recovery required")
            self._release(state, code, budget.stage)

    async def _request(self, task_id, commit_id, mode, value, limit, timeout, position=None):
        call_id = secrets.token_hex(12)
        start = time.monotonic()
        try:
            budget = _Budget(self.workspaces, task_id, timeout)
            _validate(task_id, commit_id, mode, value, limit)
            with self._control:
                if self._running:
                    raise ExplorationError("SANDBOX_BUSY", "queue")
                self._running[task_id] = budget
        except ExplorationError as exc:
            event(task_id, "reader_failure", Failure(exc.code, "Reader request rejected"),
                  mode=mode, call_id=call_id, failed_stage=exc.stage,
                  elapsed_ms=round((time.monotonic() - start) * 1000))
            raise
        loop = asyncio.get_running_loop()
        code = None
        worker = None
        try:
            # Exactly one admitted read. Its timeout and cleanup must not wait
            # behind unrelated jobs in the caller's default executor.
            worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="b-pr6")
            job = loop.run_in_executor(worker, self._work, budget, commit_id, mode, value, limit, position)
            try:
                pages, batch, entry = await asyncio.shield(job)
                with self._control:
                    budget.tighten()
                    state = self._states.get(task_id)
                    if (task_id in self._closed or state is None or state.pages is not pages
                            or self.workspaces._manifests.get(task_id) is not state.snapshot):
                        raise Fault("INVALID_TASK", "Task revoked before publication")
                    pages.confirm(batch, entry)
                event(task_id, "reader_result", mode=mode, call_id=call_id, commit_id=commit_id,
                      execution_id=budget.execution_id, batch_ref=_reference(batch.receipt),
                      start_file=budget.start_file, start_line=budget.start_line,
                      scanned=batch.scanned, total=batch.total, next_line=batch.next_line,
                      no_match=batch.no_match, binary=batch.excluded_binary,
                      items=len(batch.page.items), more_items=batch.more_items, more_files=batch.more_files,
                      text_clipped=batch.text_clipped, gaps=dict(batch.gaps), reason=batch.reason,
                      replay=entry is None, elapsed_ms=round((budget.clock() - budget.started) * 1000))
                return batch
            except asyncio.CancelledError:
                code = "CANCELLED"
                budget.cancel.set()
                await _drain(job)
            except Exception as exc:
                if isinstance(exc, Fault):
                    code = exc.code
                elif isinstance(exc, TimeoutError):
                    code = "TIME_LIMIT"
                elif isinstance(exc, sqlite3.Error):
                    code = "DATABASE_ERROR"
                elif isinstance(exc, (OSError, Failure)):
                    code = "FILESYSTEM_ERROR"
                else:
                    code = "INVALID_TASK" if budget.stage == "workspace" else "READER_ERROR"
                if code in ("NOT_FOUND", "INVALID_POSITION", "OUTPUT_LIMIT", "ACCESS_DENIED",
                            "COVERAGE_GAP"):
                    # Pure rejections do not discard a previously confirmed page.
                    budget.entered = False
            cleanup = loop.run_in_executor(worker, self._abort, budget, commit_id, code)
            failed = await _drain(cleanup)
            event(task_id, "reader_failure", Failure(code, "Reader request stopped"),
                  call_id=call_id, execution_id=budget.execution_id,
                  mode=mode, failed_stage=budget.stage, release_pending=failed,
                  elapsed_ms=round((budget.clock() - budget.started) * 1000))
            if code == "CANCELLED":
                raise asyncio.CancelledError
            if code == "TIME_LIMIT":
                raise TimeoutError("Reader deadline reached") from None
            raise ExplorationError("RELEASE_PENDING" if failed else code, budget.stage) from None
        finally:
            if worker is not None:
                worker.shutdown(wait=False)
            with self._control:
                self._running.pop(task_id, None)

    async def list_batch(self, task_id: str, commit_id: str, *, path: str | None = None,
                         limit: int = 10, timeout_seconds: float, position: str | None = None) -> Batch:
        return await self._request(task_id, commit_id, "list", path, limit, timeout_seconds, position)

    async def search_batch(self, task_id: str, commit_id: str, *, query: str, limit: int = 10,
                           timeout_seconds: float, position: str | None = None) -> Batch:
        return await self._request(task_id, commit_id, "search", query, limit, timeout_seconds, position)

    async def read_batch(self, task_id: str, commit_id: str, *, path: str, start_line: int,
                         end_line: int, timeout_seconds: float) -> Batch:
        return await self._request(task_id, commit_id, "read", (path, start_line, end_line),
                                   1, timeout_seconds)

    async def list_repository_files(self, task_id: str, commit_id: str, *, path: str | None = None,
                                    limit: int = 10, timeout_seconds: float, position: str | None = None) -> RepositoryPage:
        batch = await self.list_batch(task_id, commit_id, path=path, limit=limit,
                                      timeout_seconds=timeout_seconds, position=position)
        page = batch.page
        return ProgressPage(task_id, commit_id, page.items, page.truncated,
                            batch.receipt, batch.scanned, batch.total)

    def search_code(self, task_id: str, commit_id: str, *, query: str, limit: int = 10,
                    timeout_seconds: float, position: str | None = None):
        if position is not None and (type(position) is not str or not re.fullmatch("[0-9a-f]{32}",position)):
            raise TypeError("Invalid search position")
        return self._search_page(task_id,commit_id,query=query,limit=limit,
                                 timeout_seconds=timeout_seconds,position=position)

    async def _search_page(self, task_id: str, commit_id: str, *, query: str, limit: int = 10,
                          timeout_seconds: float, position: str | None = None) -> RepositoryPage:
        batch = await self.search_batch(task_id, commit_id, query=query, limit=limit,
                                        timeout_seconds=timeout_seconds, position=position)
        page = batch.page
        return ProgressPage(task_id, commit_id, page.items, page.truncated,
                            batch.receipt, batch.scanned, batch.total)

    async def read_file(self, task_id: str, commit_id: str, *, path: str, start_line: int,
                        end_line: int, timeout_seconds: float) -> RepositoryPage:
        return (await self.read_batch(task_id, commit_id, path=path, start_line=start_line,
                                      end_line=end_line, timeout_seconds=timeout_seconds)).page


async def _drain(job):
    """Wait through repeated cancellation. Never orphan a background worker."""
    while not job.done():
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    return job.cancelled() or job.exception() is not None
