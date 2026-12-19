"""B-only progress. A #11 sees RepositoryPage and never receives a capability."""
from collections import OrderedDict
from dataclasses import dataclass, replace
from hashlib import blake2s
import json
import re
import secrets

from agent.exploration import RepositoryPage, Source
from shared.config import DEFAULTS

from ..sandbox.model import Fault
from .reader import VERSION

CACHE_BYTES = 4 << 20
CACHE_PAGES = 32
TTL = 90


@dataclass(frozen=True)
class Batch:
    page: RepositoryPage
    receipt: str
    scanned: int
    total: int
    next_line: int
    more_items: bool
    more_files: bool
    text_clipped: bool
    gaps: tuple[tuple[str, int], ...]
    excluded_binary: int
    reason: str
    no_match: bool


@dataclass(frozen=True)
class Hit:
    source: Source
    clipped: bool = False


@dataclass(frozen=True)
class Cursor:
    scanned: int = 0
    line: int = 1
    pending: tuple[Hit, ...] = ()
    gaps: tuple[tuple[str, int], ...] = ()
    binary: int = 0
    found: bool = False
    # Registered names only. Revalidate the last bounded scan even if it
    # had no hits. The full prefix is derived from the bound order and cursor.
    checked: tuple[str, ...] = ()


@dataclass
class Entry:
    key: bytes
    position: str | None
    cursor: Cursor
    batch: Batch
    expires: float
    size: int
    kept: int | None = None
    following: str | None = None


def _invalid():
    return Fault("INVALID_POSITION", "Invalid or expired position. Restart query.", rejected=True)


def _identifier(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{32}", value)


class Pages:
    """At most one delivery decision for an immutable batch. No model state."""
    def __init__(self, snapshot, clock):
        self.snapshot = snapshot
        self.clock = clock
        self._salt = secrets.token_bytes(32)
        self._entries: OrderedDict[str, Entry] = OrderedDict()
        self._bytes = 0

    def key(self, mode, value, limit):
        scope = [VERSION, self.snapshot.task_id, self.snapshot.workspace_id,
                 self.snapshot.commit_id, mode, value, limit]
        return blake2s(json.dumps(scope).encode(), key=self._salt).digest()

    def _expire(self):
        while self._entries and (next(iter(self._entries.values())).expires <= self.clock()
                                 or len(self._entries) > CACHE_PAGES or self._bytes > CACHE_BYTES):
            self._bytes -= self._entries.popitem(last=False)[1].size

    def lookup(self, key, position):
        if position is not None and not _identifier(position):
            raise _invalid()
        self._expire()
        cursor = None
        for entry in self._entries.values():
            if entry.key != key:
                continue
            if entry.position == position:
                return entry.cursor, entry.batch
            if position and entry.following == position:
                cursor = replace(entry.cursor, pending=entry.cursor.pending[entry.kept:])
        if position and cursor is None:
            raise _invalid()
        return cursor or Cursor(), None

    def preview(self, key, position, cursor, total, limit, reason):
        sources = []
        used = 0
        clipped = False
        for hit in cursor.pending[:limit]:
            cost = len(hit.source.path) + len(hit.source.text)
            if used + cost > DEFAULTS.execution.max_tool_output_chars:
                break
            used += cost
            sources.append(hit.source)
            clipped |= hit.clipped
        if cursor.pending and not sources:
            raise Fault("OUTPUT_LIMIT", "First item cannot fit")
        more_items = len(cursor.pending) > len(sources)
        more_files = cursor.scanned < total
        incomplete = bool(clipped or more_items or more_files or cursor.gaps)
        page = RepositoryPage(self.snapshot.task_id, self.snapshot.commit_id, tuple(sources),
                              truncated=incomplete)
        batch = Batch(page, secrets.token_hex(16), cursor.scanned, total, cursor.line,
                      more_items, more_files, clipped, cursor.gaps, cursor.binary, reason,
                      not cursor.found and not incomplete and reason != "past_eof")
        # Charge paths, text, record overhead and per-page metadata. The count
        # limit independently bounds dictionary/tuple and receipt allocations.
        size = (1024 + sum(512 + 4 * (len(h.source.path) + len(h.source.text))
                           for h in cursor.pending)
                + sum(64 + 4 * len(path) for path in cursor.checked))
        return Entry(key, position, cursor, batch, self.clock() + TTL, size)

    def confirm(self, batch, entry):
        self._expire()
        if entry is None:
            live = self._entries.get(batch.receipt)
            if live is None or live.batch is not batch:
                raise _invalid()
            return
        if entry.position is not None and not any(
                e.key == entry.key and e.following == entry.position for e in self._entries.values()):
            raise _invalid()
        self.publish(entry)
        if batch.receipt not in self._entries:
            raise _invalid()

    def publish(self, entry):
        self._entries[entry.batch.receipt] = entry
        self._bytes += entry.size
        self._expire()

    def next_position(self, receipt, kept):
        self._expire()
        if not _identifier(receipt) or receipt not in self._entries:
            raise _invalid()
        entry = self._entries[receipt]
        n = len(entry.batch.page.items)
        if type(kept) is not int or not 0 <= kept <= n:
            raise _invalid()
        if kept == 0 and n:
            raise Fault("OUTPUT_LIMIT", "First item was not retained", rejected=True)
        if entry.kept is not None:
            if kept != entry.kept:
                raise _invalid()
            return entry.following
        entry.kept = kept
        if kept < len(entry.cursor.pending) or entry.batch.more_files:
            entry.following = secrets.token_hex(16)
        return entry.following
