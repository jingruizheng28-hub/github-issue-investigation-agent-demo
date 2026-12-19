"""Read-only Phase 2 contract. The service owns confinement and cancellation."""

import re
from dataclasses import dataclass, field
from typing import Protocol


def valid_path(path: str) -> bool:
    """Conservative portable relative names. Never decode or resolve on the host."""
    if type(path) is not str or not 1 <= len(path) <= 240:
        return False
    for part in path.split("/"):
        if (not re.fullmatch(r"[\w. -]+", part) or part.endswith((" ", "."))
                or part.startswith(" ") or part.lower() == ".git"
                or re.fullmatch(r"(?i:con|nul|prn|aux|com\d|lpt\d)(?:\..*)?", part)):
            return False
    return True


@dataclass(frozen=True)
class Source:
    path: str
    start_line: int | None = None
    end_line: int | None = None
    text: str = ""


@dataclass(frozen=True)
class RepositoryPage:
    task_id: str
    commit_id: str
    items: tuple[Source, ...]
    truncated: bool = False


@dataclass(frozen=True)
class ProgressPage(RepositoryPage):
    receipt: str = field(default="", repr=False)
    scanned: int = 0
    total: int = 0


class RepositoryExplorationPort(Protocol):
    """Verify task and checkout, prevent symlink escapes, enforce timeout and bounds."""

    def next_position(self,task_id:str,commit_id:str,*,receipt:str,kept:int)->str|None: ...

    async def list_repository_files(
        self, task_id: str, commit_id: str, *, path: str | None, limit: int,
        timeout_seconds: float, position: str | None = None,
    ) -> RepositoryPage: ...

    async def search_code(
        self, task_id: str, commit_id: str, *, query: str, limit: int,
        timeout_seconds: float, position: str | None = None,
    ) -> RepositoryPage: ...

    async def read_file(
        self, task_id: str, commit_id: str, *, path: str, start_line: int, end_line: int,
        timeout_seconds: float,
    ) -> RepositoryPage: ...
