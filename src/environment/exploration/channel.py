"""A fixed Docker command and one bounded, task-local attachment, never docker exec."""
import hashlib
import json
import queue
import secrets
import threading
from contextlib import ExitStack
from pathlib import Path

from shared.config import DEFAULTS

from ..registry import now
from ..sandbox.docker import _process, _ReaderNotDispatched
from ..sandbox.model import Fault
from . import reader

# SHA-256 over UTF-8 source with universal newlines, independent of checkout EOL.
READER_SHA256 = "50f32535d54d4e9f8f578660f188306c5578605989d0466e0cdd2fe742e1b590"


def reader_command():
    source = Path(reader.__file__).read_text(encoding="utf-8")
    if hashlib.sha256(source.encode()).hexdigest() != READER_SHA256:
        raise Fault("READER_MISMATCH", "Trusted reader changed")
    # No input strings, paths, modules, or startup hooks from the target.
    return ["-I", "-B", "-S", "-u", "-c", source]


class Attachment:
    def __init__(self):
        self.stack = ExitStack()
        self.queue = queue.Queue(maxsize=2)
        self.process = self.listener = self.writer = None

    def start(self, cid, budget):
        self.process = self.stack.enter_context(
            _process(["start", "--attach", "--interactive", cid], budget))
        self.listener = threading.Thread(target=self._listen, daemon=True)
        self.listener.start()
        if self._receive(budget) != {"ready": reader.VERSION}:
            raise Fault("READER_START", "Reader handshake failed")

    def _listen(self):
        try:
            while True:
                data = self.process.stdout.readline(reader.FRAME)
                self.queue.put_nowait(data)
                if not data.endswith(b"\n"):
                    return
        except (OSError, ValueError, queue.Full):
            return

    def _send(self, data):
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except (OSError, ValueError):
            return

    def _receive(self, budget):
        while True:
            try:
                data = self.queue.get(timeout=min(.015, budget.remaining()))
            except queue.Empty:
                if self.process.poll() is not None or not self.listener.is_alive():
                    raise Fault("READER_LOST", "Static reader unavailable")
                continue
            budget.check()
            if len(data) > DEFAULTS.sandbox.max_output_bytes or not data.endswith(b"\n"):
                raise Fault("READER_LOST", "Truncated channel")
            message = json.loads(data)
            if type(message) is not dict:
                raise Fault("READER_PROTOCOL", "Invalid reader frame")
            if message.get("error") == "INTEGRITY":
                raise Fault("INTEGRITY", "Unverified checkout entry")
            return message

    def call(self, budget, **request):
        nonce = secrets.token_hex(16)
        seconds = min(5, budget.remaining())
        frame = json.dumps(dict(request, nonce=nonce, seconds=seconds), ensure_ascii=False,
                           separators=(",", ":"), allow_nan=False).encode() + b"\n"
        if len(frame) >= min(reader.FRAME, DEFAULTS.sandbox.max_output_bytes):
            raise Fault("INPUT_LIMIT", "Reader request too large")
        budget.check()
        self.writer = threading.Thread(target=self._send, args=(frame,), daemon=True)
        self.writer.start()
        response = self._receive(budget)
        if response.get("nonce") != nonce or set(response) != {"nonce", "result"}:
            raise Fault("READER_PROTOCOL", "Unbound reader frame")
        return response["result"]

    def close(self):
        try:
            if self.process is not None and self.process.poll() is None:
                self.process.kill()  # Local attachment only. Engine removal is verified below.
        finally:
            self.stack.close()
            for thread in (self.listener, self.writer):
                if thread and thread.is_alive():
                    thread.join(timeout=.025)


class ReaderContainer:
    """All transitions use the same ledger and engine as the registered tests."""
    def __init__(self, owner):
        self.owner = owner
        self.ledger = owner.workspaces.executions
        self.engine = self.ledger.engine
        self.channel = Attachment()
        self.execution = None
        self.pending = False

    def start(self, row, repo, image, budget, recheck):
        budget.stage = "image"
        reader_command()
        engine_id = self.engine.identity(budget)
        if self.engine.image(image, budget)["Id"] != image:
            raise Fault("IMAGE_CHANGED", "Pinned image unavailable")
        budget.tighten()
        budget.stage = "register"
        self.execution = self.ledger.register_reader(row, image, engine_id, budget, self.owner)
        budget.execution_id = self.execution["execution_id"]
        budget.stage = "create"
        try:
            budget.tighten()
        except Fault:
            # The create call has not been entered.
            self.execution = self.ledger.update(self.execution, create_pending=False,
                                                verification="reader.not_sent.before_create")
            raise
        try:
            cid = self.engine.create(self.execution, repo, (), budget)
        except (Fault, OSError) as exc:
            origin, stage = getattr(exc, "_reader_preparation", (None, None))
            if origin is self.execution:
                self.execution = self.ledger.update(self.execution, create_pending=False,
                                                    verification="reader.not_sent." + stage)
            elif isinstance(exc, _ReaderNotDispatched) and exc.execution is self.execution:
                self.execution = self.ledger.update(self.execution, create_pending=False,
                                                    verification="reader.not_sent." + exc.reason)
            elif getattr(exc, "_reader_conflict", None) is self.execution:
                self.execution = self.ledger.update(self.execution, create_pending=False)
            raise
        self.execution = self.ledger.update(self.execution, container_id=cid, phase="created",
                                            create_pending=False)
        self.engine.verify_created(self.execution, repo, (), budget)
        recheck()
        budget.tighten()
        budget.stage = "start"
        self.execution = self.ledger.update(self.execution, phase="starting", started=None)
        self.channel.start(cid, budget)
        self.execution = self.ledger.update(self.execution, phase="running", started=True,
                                            verification="reader." + READER_SHA256)

    def check_registration(self, row, image, budget):
        active = self.ledger.registry.pending_execution(row)
        bound = self.execution
        if (self.pending or active is None or bound is None or dict(active) != dict(bound)
                or any(row[key] != active[key] for key in ("task_id", "workspace_id", "commit_id"))
                or active["image_id"] != image or active["phase"] != "running"
                or self.engine is not self.ledger.engine):
            raise Fault("REGISTRATION_CHANGED", "Reader no longer bound")
        budget.execution_id = bound["execution_id"]
        if self.channel.process.poll() is not None:
            raise Fault("READER_LOST", "Reader no longer running")

    def verify(self, row, repo, image, budget):
        budget.stage = "reuse"
        self.check_registration(row, image, budget)
        if self.engine.identity(budget) != self.execution["engine_id"]:
            raise Fault("ENGINE_CHANGED", "Reader engine changed")
        info = self.engine.locate(self.execution, budget)
        if not info or not info["State"]["Running"]:
            raise Fault("READER_LOST", "Reader no longer running")
        self.engine.verify_isolation(info, self.execution, repo, ())
        budget.tighten()

    def _confirm_closed(self):
        process = self.channel.process
        if process is not None and process.poll() is None:
            try:
                self.channel.close()
            except Exception:
                pass
            if process.poll() is None:
                raise Fault("RELEASE_PENDING", "Local attachment still running")
        self.pending = False

    def finish(self, *, code=None, stage=None):
        if self.execution is None:
            return self._confirm_closed()
        start = self.ledger.clock()
        self.pending = True
        if self.execution["phase"] != "finished":
            status = "timed_out" if code == "TIME_LIMIT" else "error" if code else "completed"
            terminal = dict(phase="finished", status=status, finished_at=now(),
                            failure_stage=stage, error_code=code)
            try:
                self.execution = self.ledger.update(self.execution, **terminal)
            except Exception:
                self.ledger.defer(self.execution, terminal)
        # A local pipe close error never substitutes for an engine check.
        # Removal itself may be needed to unblock a stuck attachment.
        try:
            self.channel.close()
        except Exception:
            pass
        warning = self.ledger.release(self.execution, data={}, start=start)
        if warning:
            raise Fault("RELEASE_PENDING", "Reader release not confirmed")
        self.execution = None
        self._confirm_closed()
