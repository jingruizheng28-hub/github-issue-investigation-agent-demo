"""Observe PR6 through A's three asynchronous signatures. No file or search fallback."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
import json

from agent.exploration import RepositoryPage, Source
from shared import TaskStatus

from .safety import public, require, safe_path


@contextmanager
def reader_events(task_id, call):
    """Observe only this manager's live PR6 diagnostic event, never a log file."""
    logger = logging.getLogger("environment.workspace")
    prior, effective = logger.level, logger.getEffectiveLevel()
    events = []

    def capture(record):
        if record.name == logger.name and record.funcName == "event":
            try:
                item = json.loads(record.msg)
                if item["task_id"] == task_id and item["stage"] in ("reader_result", "reader_failure"):
                    events.append({k: item[k] for k in (
                        "task_id", "stage", "mode", "call_id", "commit_id", "execution_id",
                        "batch_ref", "scanned", "total", "items", "more_items", "more_files",
                        "text_clipped", "gaps", "failed_stage", "release_pending", "replay",
                        "start_file", "start_line", "next_line", "reason") if k in item})
            except (ValueError, KeyError, TypeError):
                pass
        return record.levelno >= effective

    logger.addFilter(capture)
    try:
        if effective > logging.INFO:
            logger.setLevel(logging.INFO)
        yield
    finally:
        logger.setLevel(prior)
        logger.removeFilter(capture)
        call["reader"] = events[0] if len(events) == 1 else None


class ObservedExploration:
    def __init__(self, port):
        self.port = port
        self.calls = []

    def next_position(self, task_id, commit_id, *, receipt, kept):
        self.port.check(task_id, commit_id)
        call = self.calls[-1]
        require(call["page"].receipt == receipt and call["status"] == "returned", "page_binding")
        pos = self.port.exploration.next_position(task_id, commit_id, receipt=receipt, kept=kept)
        call.update(kept=kept, more_pages=pos is not None,
                    scanned=call["page"].scanned,total=call["page"].total)
        return pos

    async def list_repository_files(self, task_id, commit_id, *, path, limit, timeout_seconds, position=None):
        return await self._call("list_repository_files", task_id, commit_id, timeout_seconds,
                                path=path, limit=limit, **({"position":position} if position else {}))

    async def search_code(self, task_id, commit_id, *, query, limit, timeout_seconds, position=None):
        return await self._call("search_code", task_id, commit_id, timeout_seconds,
                                query=query, limit=limit, **({"position":position} if position else {}))

    async def read_file(self, task_id, commit_id, *, path, start_line, end_line, timeout_seconds):
        return await self._call("read_file", task_id, commit_id, timeout_seconds,
                                path=path, start_line=start_line, end_line=end_line)

    async def _call(self, name, task_id, commit_id, seconds, **args):
        p = self.port
        p.check(task_id, commit_id)
        require(p.task is not None and p.task.status is TaskStatus.READY
                and commit_id == p.control.commit_id and p.bound_issue
                and type(seconds) in (float, int) and 0 < seconds <= 5, "read_denied")
        path, limit = args.get("path"), args.get("limit", 10)
        require(type(limit) is int and 1 <= limit <= 20 and (path is None or safe_path(path)),
                "invalid_read")
        if name == "read_file":
            first, last = args["start_line"], args["end_line"]
            require(path is not None and type(first) is type(last) is int
                    and 1 <= first <= last <= 1_000_000 and last - first < 100, "invalid_range")
        if name == "search_code":
            query = args["query"]
            require(type(query) is str and 1 <= len(query) <= 160 and query.strip()
                    and "\x00" not in query, "invalid_query")
            public(query)
        clock = p.link.clock
        start = clock()
        seconds = min(seconds, p.link.usable_seconds(task_id))
        if seconds <= 0:
            raise TimeoutError
        call = dict(tool=name, request_index=p.task.budget.model_calls, entered_ms=p.link.elapsed_ms(),
                    timeout_seconds=seconds, status="interrupted",
                    arguments={k: v if k not in ("query","position") else "[withheld]" for k, v in args.items()},
                    count=None, truncated=None, page=None)
        self.calls.append(call)
        try:
            with reader_events(task_id, call):
                async with asyncio.timeout(seconds):
                    page = await getattr(p.exploration, name)(task_id, commit_id, **args,
                                                         timeout_seconds=seconds)
            p.check(task_id, commit_id)
            self._validate(page, task_id, commit_id, name, args, limit)
            if clock() >= start + seconds:
                raise TimeoutError
            call.update(status="returned", count=len(page.items), truncated=page.truncated, page=page)
            return page
        except TimeoutError:
            call["status"] = "timeout"
            raise
        except asyncio.CancelledError:
            call["status"] = "cancelled"
            raise
        except Exception:
            call["status"] = "environment"
            raise
        finally:
            call["duration_ms"] = int((clock() - start) * 1000)

    @staticmethod
    def _validate(page, task_id, commit_id, name, args, limit):
        require(isinstance(page, RepositoryPage) and page.task_id == task_id
                and page.commit_id == commit_id and type(page.truncated) is bool
                and type(page.items) is tuple and len(page.items) <= limit, "foreign_page")
        for item in page.items:
            require(isinstance(item, Source) and safe_path(item.path), "invalid_source")
            if name == "list_repository_files":
                require(not args["path"] or item.path.startswith(args["path"] + "/"), "wrong_directory")
                require(item.start_line is item.end_line is None and not item.text, "unexpected_listing_content")
                continue
            require(type(item.start_line) is type(item.end_line) is int
                    and 1 <= item.start_line <= item.end_line < item.start_line + 100
                    and isinstance(item.text, str), "invalid_source_range")
            if name == "read_file":
                require(item.path == args["path"] and args["start_line"] <= item.start_line
                        and item.end_line <= args["end_line"], "wrong_file_range")
            public(item.text)
