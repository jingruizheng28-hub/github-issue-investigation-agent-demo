"""Only controlled messages and measurements cross the logging boundary."""

import errno
import json
import logging
import re
import sqlite3
from datetime import UTC, datetime

logger = logging.getLogger("environment.workspace")
logger.addHandler(logging.NullHandler())


class Failure(Exception):
    def __init__(self, code: str, reason: str, *, exit_code: int | None = None):
        super().__init__(reason)
        self.code = code
        self.exit_code = exit_code

    def summary(self, stage: str) -> str:
        exit_info = "" if self.exit_code is None else f" exit={self.exit_code}"
        return f"{self.code} [{stage}]{exit_info} {self}"


def describe(exc: Exception) -> Failure:
    if isinstance(exc, Failure):
        return exc
    if isinstance(exc, sqlite3.Error):
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            return Failure("RESOURCE_ERROR", "database disk full")
        return Failure("DATABASE_ERROR", getattr(exc, "sqlite_errorname", "SQLite error"))
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112:
            return Failure("RESOURCE_ERROR", "no space left on device")
        if isinstance(exc, PermissionError):
            return Failure("FILESYSTEM_ERROR", "access denied or file in use")
        if isinstance(exc, FileNotFoundError):
            return Failure("FILESYSTEM_ERROR", "required file or directory missing")
        return Failure("FILESYSTEM_ERROR", f"OS error {exc.errno}")
    return Failure("GIT_ERROR", "unknown operation failure")


def event(task_id: str, stage: str, failure: Failure | None = None, **facts) -> None:
    if (not isinstance(task_id, str) or not re.fullmatch(r"[\w.-]{1,128}", task_id)
            or re.search(r"(?i)gh[pousr]_|github_pat_|token|password", task_id)):
        task_id = "[redacted]"
    data = dict(time=datetime.now(UTC).isoformat(), task_id=task_id, stage=stage, **facts)
    if failure:
        data.update(code=failure.code, reason=str(failure), exit_code=failure.exit_code)
    logger.log(logging.WARNING if failure else logging.INFO, json.dumps(data))
