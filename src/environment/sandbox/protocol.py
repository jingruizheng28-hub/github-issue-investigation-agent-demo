"""Bounded decoding of the trusted supervisor protocol, never of ordinary test logs."""
import base64
import hashlib
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sandbox_images.redaction import FIELD_NAME, PATH_START, PEM_BEGIN, line
from shared.config import DEFAULTS
from shared.display import Fields, diagnostic

from .cases import ExecutionScope

from .model import DISCOVER, MAX_RECORD, Fault

if TYPE_CHECKING:
    from ..discovery.events import Events

_COUNTS = ("ran", "passed", "failures", "errors", "skipped",
           "expected_failures", "unexpected_successes")
_EXTRA_COUNTS = ("subtests_passed", "subtests_skipped", "partial", "fixtures_skipped")
_ERRORS = ("DEPENDENCY_MISSING", "RUNNER_ERROR", "RESOURCE_LIMIT", "SCOPE_CHANGED")
MAX_FRAME = 32768


# Only scrubbed bytes enter the rolling output buffers. Hold a short suffix
# per channel for split field names, and drop a matched value through newline.
_FIELD = rb"(?i:" + FIELD_NAME.encode() + rb""")["']?[ \t]*"""
_PRIVATE = re.compile(
    _FIELD + rb"[:=]|://[^/\s]*@|(?i:bearer\s|basic\s|gh[pousr]_|github_pat_|sk-[a-z0-9]{8}|"
    rb"(?<!\w)sk-[\w-]|AKIA[A-Z0-9]{16}|eyJ[\w-]{8}|[a-z]:\\|" + PATH_START.encode() + rb")"
)
_PEM = re.compile(PEM_BEGIN.encode(), re.I)
_UNFINISHED = re.compile(_FIELD + rb"$|://[^/\s]*$")


class Output:
    def __init__(self, limit=DEFAULTS.sandbox.max_output_bytes):
        self.limit = limit
        self.out = bytearray()
        self.err = bytearray()
        self.truncated = False
        self.pending = {tag: bytearray() for tag in (b"O", b"E", b"o", b"e")}
        self.fields = {tag: Fields() for tag in self.pending}
        self.overflow = set()
        self.pem_end = {}
        self.pem_tail = dict.fromkeys(self.pending, b"")
        self.received = 0

    def append(self, channel: bytes, block: bytes):
        self.received += len(block)
        if self.received > self.limit:
            self.truncated = True
        self._lines(channel, self._keys(channel, block))

    def _keys(self, channel, block):
        # Scan before field suppression: an assignment may itself open a PEM.
        # Only a possible split delimiter (at most 96 bytes) crosses frames.
        data = self.pem_tail[channel] + block
        clean = bytearray()
        pos = 0
        while True:
            end = self.pem_end.get(channel)
            match = (end or _PEM).search(data, pos)
            if not match:
                # A delimiter cannot span LF. Complete lines still go through
                # field suppression, and an open PEM remains hidden.
                tail = max(pos, len(data) - 96)
                split = data.find(b"-", max(tail, data.rfind(b"\n", tail) + 1))
                if split < 0:
                    split = len(data)
                self.pem_tail[channel] = data[split:]
                if not end:
                    clean.extend(data[pos:split])
                return clean
            if end:
                del self.pem_end[channel]
            else:
                clean.extend(data[pos:match.start()])
                clean.extend(b"[redacted]")
                self.pem_end[channel] = re.compile(b"-----END " + re.escape(match[1]) + b"-----", re.I)
            pos = match.end()

    def _lines(self, channel, block, *, final=False):
        # Do not release partial field names, even across UTF-8 frame splits.
        # Keep at most one output window and one frame of lookbehind per tag.
        buf = self.pending[channel]
        fields = self.fields[channel]
        parts = block.split(b"\n")
        for i, part in enumerate(parts):
            buf.extend(part)
            cap = DEFAULTS.sandbox.max_output_bytes
            if len(buf) > cap + MAX_FRAME:
                # Only plain identifier runs may lose a prefix. Preserve enough
                # overlap for a key split across the rolling window.
                drop = len(buf) - cap
                if not buf[:drop+96].isalnum() or _PRIVATE.search(buf, 0, drop+96):
                    self.overflow.add(channel)
                    fields.mask(bytes(buf[:drop+96]).decode("utf8", "replace"))
                del buf[:drop]
            complete = i < len(parts)-1
            if not complete and not final:
                continue
            raw = bytes(buf)
            buf.clear()
            masked = fields.mask(raw.decode("utf8", "replace"))
            if channel in self.overflow:
                self.overflow.discard(channel)
                masked = True
            if masked:
                raw = b"[redacted]" if len(raw) >= 10 else b"**"[:len(raw)]
            else:
                match = _PRIVATE.search(raw)
                if match:
                    width = len(raw) - match.start()
                    raw = raw[:match.start()] + (b"[redacted]" if width >= 10 else b"**"[:width])
            self._retain(channel, raw + (b"\n" if complete else b""))

    def _retain(self, channel, block):
        target = self.err if channel.upper() == b"E" else self.out
        target.extend(block)
        excess = len(self.out) + len(self.err) - self.limit
        if excess > 0:
            self.truncated = True
            # Prefer the end of stderr; reserve a quarter for stdout if present.
            drop = min(excess, max(0, len(self.out) - self.limit // 4))
            del self.out[:drop]
            del self.err[:excess - drop]

    def value(self):
        for channel in self.pending:
            tail = b"" if channel in self.pem_end else self.pem_tail[channel]
            self._lines(channel, tail, final=True)
            self.pem_tail[channel] = b""
        # A partial code point at the tail boundary must not expand the byte budget.
        def decode(raw):
            text = raw.decode("utf-8", "replace")
            encoded = text.encode("utf-8")
            if len(encoded) > len(raw):
                self.truncated = True
                return encoded[-len(raw):].decode("utf-8", "ignore")
            return text
        return dict(stdout=decode(self.out), stderr=decode(self.err), truncated=self.truncated)


@dataclass
class Transcript:
    """The supervisor confirms spawn/exit. unittest alone supplies test facts."""

    operation: str
    started: bool | None = None
    on_start: Callable[[], None] | None = None
    started_at: float | None = None
    final_at: float | None = None
    exited_at: float | None = None
    deadline: float | None = None
    exit_code: int | None = None
    output: Output = field(default_factory=Output)
    facts: dict = field(default_factory=dict)
    pending: bytearray = field(default_factory=bytearray)
    reports: int = 0
    final: bool = False
    exited: bool = False
    error: str | None = None

    payload: bytes | None = None
    events: "Events | None" = None
    scope: ExecutionScope | None = None

    def arguments(self, plan, owner):
        if not plan.scoped:
            return plan.modules
        header = json.dumps(dict(version=4, owner=owner, operation=self.operation)).encode("ascii")
        self.payload = header[:-1] + b',"plan":' + plan.payload() + b"}"
        if self.operation == DISCOVER:
            from ..discovery.events import Events
            self.events = Events(plan.discovery, owner)
        else:
            self.scope = ExecutionScope(plan, self.facts)
            self.facts["plan_digest"] = hashlib.sha256(plan.payload()).hexdigest()
        return ("--plan-v4", hashlib.sha256(self.payload).hexdigest())

    def consume(self, line: bytes, timestamp: float):
        if self.deadline is not None and timestamp >= self.deadline:
            raise Fault("TIME_LIMIT", "Late supervisor frame")
        if not line.endswith(b"\n") or self.exited or not math.isfinite(timestamp):
            raise ValueError
        tag = line[:1]
        block = base64.b64decode(line[1:-1], validate=True)
        if tag in (b"B", b"N") and self.started is None and not block:
            self.started = tag == b"B"
            if self.started:
                self.started_at = timestamp
                self.facts["start_source"] = "supervisor.exec"
                if self.on_start is not None:
                    self.on_start()
            return
        if self.started is not True:
            raise ValueError
        if tag in (b"O", b"E") or (self.events and tag in (b"o", b"e")):
            if self.events:
                branch = "repository" if tag.isupper() else "adapter"
                counts = self.facts.setdefault("log_bytes", dict(repository=0, adapter=0))
                counts[branch] += len(block)
            self.output.append(tag, block)
        elif tag == b"F":
            self.pending.extend(block)
            while (end := self.pending.find(b"\n")) >= 0:
                if self.events:
                    if end > MAX_RECORD:
                        raise ValueError
                    self.events.consume(json.loads(self.pending[:end]))
                    self.final = self.events.final
                else:
                    if end > 65536:
                        raise ValueError
                    self._report(json.loads(self.pending[:end]), timestamp)
                if self.final:
                    self.final_at = timestamp
                del self.pending[:end + 1]
            if len(self.pending) > (MAX_RECORD if self.events else 65536):
                raise ValueError
        elif tag == b"X":
            if not re.fullmatch(rb"0|-?[1-9][0-9]{0,2}", block):
                raise ValueError
            code = int(block)
            if not -127 <= code <= 255:
                raise ValueError
            self.exited = True
            self.exited_at = timestamp
            if code < 0:
                self.facts["signal"] = -code
            else:
                self.exit_code = code
        else:
            raise ValueError

    def _report(self, item, timestamp):
        if self.final or type(item) is not dict:
            raise ValueError
        self.reports += 1
        if self.scope and self.reports > 12 * len(self.scope.selected) + 128:
            raise ValueError
        kind = item["kind"]
        self.facts["source"] = "unittest"
        if kind in ("start_test", "setup_blocked", "fixture_end", "assertion", "terminal"):
            if self.scope is None or "discovered" not in self.facts:
                raise ValueError
            if "reason" in item:
                reason = item["reason"]
                if type(reason) is not str or len(reason) > 512:
                    raise ValueError
                item = dict(item, reason=diagnostic(reason))
            # Scope sees only safe text. Charge the original wire length so
            # shortening a marker cannot grant a later event extra capacity.
            before = self.scope.text_size
            self.scope.event(item, timestamp)
            if "reason" in item and kind != "start_test":
                used = before + len(reason)
                self.scope.text_size = min(MAX_RECORD, used)
                if used > MAX_RECORD:
                    self.facts["diagnostics_truncated"] = True
        elif kind in ("case", "detail"):
            key, limit = ("test_ids", 100) if kind == "case" else ("details", 16)
            entries = self.facts.setdefault(key, [])
            if len(entries) >= limit or len(item["test"]) > 512:
                raise ValueError
            if kind == "case":
                if self.scope:
                    pos = len(entries)
                    if ("discovered" in self.facts or pos >= len(self.scope.selected)
                            or item["test"] != self.scope.prefix + self.scope.selected[pos]):
                        self.scope.mismatch = True
                entries.append(line(item["test"]))
            else:
                if any(type(item[k]) is not str or len(item[k]) > 512
                       for k in ("test", "category", "reason")):
                    raise ValueError
                entries.append({k: line(diagnostic(item[k])) if k == "reason" else line(item[k]) for k in ("test", "category", "reason")})
        elif kind == "loaded":
            if "discovered" in self.facts or type(item["discovered"]) is not int or item["discovered"] < 0:
                raise ValueError
            if self.scope and item["discovered"] != len(self.scope.selected) and not item["load_issues"]:
                self.scope.mismatch = True
            if self.scope and (item.get("skipped_modules") or type(item["load_issues"]) is not list
                               or type(item["ids_truncated"]) is not bool):
                raise ValueError
            self.facts["skipped_modules"] = item.get("skipped_modules", [])
            for key in ("discovered", "load_issues", "ids_truncated"):
                self.facts[key] = item[key]
        elif kind in ("progress", "done"):
            if self.scope and "discovered" not in self.facts and not item.get("error"):
                raise ValueError
            if kind == "done":
                self.error = item["error"]
                if self.error is not None and self.error not in _ERRORS:
                    raise ValueError
                if self.scope:
                    if type(item.get("clipped", False)) is not bool:
                        raise ValueError
                    if item.get("clipped"):
                        self.facts["diagnostics_truncated"] = True
                    self.facts["runner_error"] = self.error
                self.final = True
            if kind == "progress" or "ran" in item:
                if self.operation == DISCOVER or any(
                    type(item[k]) is not int or item[k] < 0 for k in _COUNTS
                ):
                    raise ValueError
                self.facts.update({k: item[k] for k in _COUNTS})
                for key in _EXTRA_COUNTS:
                    value = item.get(key, 0)
                    if type(value) is not int or value < 0:
                        raise ValueError
                    self.facts[key] = value
                self.facts["counts_complete"] = self.final
                if self.final and self.scope:
                    self.facts["final_ran"] = item["ran"]
        else:
            raise ValueError

    def verify(self):
        if self.started is False:
            raise Fault("START_FAILED", "Supervisor could not start the worker")
        if self.facts.get("signal") == 9:
            raise Fault("WORKER_KILLED", "Worker terminated by SIGKILL")
        if self.events and self.events.aborted:
            raise Fault("ISOLATION_UNCONFIRMED", "Unable to prove termination of the job process tree")
        if (not self.final or self.pending or not self.exited or self.exit_code is None
                or self.started_at is None or self.final_at is None or self.exited_at is None
                or not self.started_at <= self.final_at <= self.exited_at):
            raise Fault("RESULT_INCOMPLETE", "No reliable final unittest report and exit")
        if self.deadline is not None and self.exited_at >= self.deadline:
            raise Fault("TIME_LIMIT", "Worker completion arrived after deadline")
        if self.events:
            if self.events.invalid or not self.events.final or self.exit_code:
                raise Fault("RESULT_INCOMPLETE", "Supervisor did not end normally")
            return
        if self.error:
            raise Fault(self.error, "Runner reported a load, dependency or execution problem")
        if "discovered" not in self.facts or self.facts["load_issues"]:
            raise Fault("RESULT_INCOMPLETE", "Missing or inconsistent discovery facts")
        expected = 0
        if self.operation != DISCOVER:
            if not self.facts.get("counts_complete"):
                raise Fault("RESULT_INCOMPLETE", "Final test counts unavailable")
            if self.scope is not None:
                self.scope.finish()
            expected = int(any(self.facts[k] for k in ("failures", "errors", "unexpected_successes")))
            ran = self.facts["ran"]
            skipped = self.facts["skipped"]
            if skipped > ran or self.facts["passed"] + skipped + self.facts["partial"] > ran:
                raise Fault("RESULT_INCONSISTENT", "Inconsistent method counts")
            if not expected and ran == skipped and (
                skipped or self.facts["skipped_modules"] or self.facts["fixtures_skipped"]
            ):
                self.facts["reason"] = "ALL_SKIPPED"
            elif not ran:
                self.facts["reason"] = "NO_TESTS_RUN"
        if self.exit_code != expected:
            raise Fault("RESULT_INCONSISTENT", "Worker exit and runner facts disagree")
