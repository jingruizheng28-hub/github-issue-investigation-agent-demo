"""Narrow local Docker CLI boundary. Never invoke a shell or load user CLI settings."""
import errno
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

from shared.config import DEFAULTS

from .model import CONTAINER_ID, IMAGE_ID, Deadline, Fault
from .protocol import MAX_FRAME, Transcript

SLOT = "issue-agent-bpr2-slot-v1"
EXECUTION = "io.issue-agent.execution"
WORKSPACE = "io.issue-agent.workspace"
ROLE = "io.issue-agent.role"
READER = "io.issue-agent.reader"
PYTHON = "/usr/local/bin/python"
SCRIPTS = "/opt/issue-agent"
RUNNER = f"{SCRIPTS}/_issue_agent_runtime/runner.py"
_HOST = ("npipe:////./pipe/dockerDesktopLinuxEngine" if os.name == "nt"
         else "unix:///var/run/docker.sock")


def isolation() -> list[str]:
    limits = DEFAULTS.sandbox
    return [
        "--pull=never", "--name", SLOT, "--network=none", "--ipc=none",
        "--user=65532:65532", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--read-only", "--log-driver=none", "--no-healthcheck",
        f"--pids-limit={limits.pids_limit}", f"--cpus={limits.cpu_cores}",
        f"--memory={limits.memory_bytes}", f"--memory-swap={limits.memory_bytes}",
        "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={limits.tmpfs_bytes},mode=1777",
        "--entrypoint", PYTHON,
    ]


def _command(execution, modules):
    operation = execution["operation"]
    if operation == "EXPLORE":
        if modules or execution["group_id"] is not None:
            raise Fault("INVALID_PLAN", "No modules in reader mode")
        from ..exploration.channel import reader_command
        return reader_command()
    if operation not in ("DISCOVER", "RUN_TESTS"):
        raise Fault("INVALID_OPERATION", "Unexpected container operation")
    return ["-I", "-B", "-u", RUNNER, operation, *modules]


def _binary():
    if os.name == "nt":
        for directory in (
            Path.home() / "AppData/Local/Programs/DockerDesktop",
            Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Docker/Docker",
        ):
            candidate = directory / "resources/bin/docker.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("docker", path=os.defpath + os.pathsep + "/usr/local/bin")


class _ReaderNotDispatched(Fault):
    """Local negative evidence for this specific, live EXPLORE create only."""

    def __init__(self, execution, reason, code, message):
        super().__init__(code, message)
        self.execution = execution
        self.reason = reason


@contextmanager
def _reader_preparation(execution, stage):
    """Annotate only a local exception before entering process construction."""
    try:
        yield
    except (Fault, OSError) as exc:
        if execution is not None:
            exc._reader_preparation = (execution, stage)
        raise


@contextmanager
def _process(args, deadline, *, reader_create=None):
    with ExitStack() as stack:
        with _reader_preparation(reader_create, "binary"):
            binary = _binary()
            if not binary:
                raise Fault("ENGINE_OFFLINE", "Docker CLI unavailable")
        with _reader_preparation(reader_create, "settings"):
            settings = stack.enter_context(tempfile.TemporaryDirectory())
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
        env.update(HOME=settings, USERPROFILE=settings, TEMP=settings, TMP=settings)
        try:
            deadline.check()
        except Fault as exc:
            if reader_create is not None and exc.code == "TIME_LIMIT":
                raise _ReaderNotDispatched(reader_create, "deadline", exc.code, str(exc)) from None
            raise
        try:
            process = subprocess.Popen(
                [binary, "--host", _HOST, "--config", settings, *args],
                cwd=settings, env=env, stdout=subprocess.PIPE,
                stdin=subprocess.PIPE if "--interactive" in args else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL if args[0] == "start" else subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            # Only a local launch failure. Neither a timeout nor an error in
            # __enter__, communicate, kill or cleanup can certify non-dispatch.
            # An unspecified error may follow child creation. When the OS supplies
            # a reason, accept only path, access and exec rejections. I/O,
            # child-state, interruption and unknown errors stay pending.
            if reader_create is not None and (
                    isinstance(exc, (FileNotFoundError, NotADirectoryError,
                                     IsADirectoryError, PermissionError))
                    or (type(exc) is OSError and exc.errno in
                        (errno.ENOEXEC, errno.E2BIG, errno.ENAMETOOLONG))):
                raise _ReaderNotDispatched(reader_create, "launch", "ENGINE_OFFLINE",
                                           "Local Docker client could not start") from None
            raise Fault("ENGINE_OFFLINE", "Local Docker client could not start") from None
        with process:
            try:
                yield process
            finally:
                if process.poll() is None:
                    process.kill()  # Only the local CLI. Container cleanup is independent.


def _run(args, deadline: Deadline, *, missing=None, reader_create=None) -> bytes | None:
    """Only for bounded metadata and image probes. Workspace output is streamed."""
    client = (_process(args, deadline) if reader_create is None else
              _process(args, deadline, reader_create=reader_create))
    with client as process:
        try:
            out, err = process.communicate(timeout=deadline.remaining())
        except subprocess.TimeoutExpired:
            raise Fault("TIME_LIMIT", "Docker control request timed out") from None
        if process.returncode:
            lower = err.lower()
            if missing and missing in lower:
                return None
            if any(s in lower for s in (b"cannot connect", b"failed to connect",
                                         b"error during connect", b"is the docker daemon")):
                raise Fault("ENGINE_OFFLINE", "Local Linux engine unavailable")
            if b"name" in lower and b"already in use" in lower:
                conflict = Fault("SANDBOX_BUSY", "Docker sandbox slot occupied", rejected=True)
                if reader_create is not None:
                    conflict._reader_conflict = reader_create
                raise conflict
            raise Fault("DOCKER_ERROR", "Docker control request failed")
        return out.strip()


class _Receipts(queue.Queue):
    """The attachment reader owns the receipt time, including under backpressure."""

    def __init__(self, clock):
        super().__init__(maxsize=4)
        self.clock = clock

    def put(self, line, *, received_at, timeout):
        super().put((line, received_at), timeout=timeout)


def _read_lines(stream, lines, stop):
    try:
        while not stop.is_set():
            line = stream.readline(MAX_FRAME)
            received_at = lines.clock()
            while not stop.is_set():
                try:
                    lines.put(line, received_at=received_at, timeout=0.05)
                    break
                except queue.Full:
                    continue
            if not line:
                return
    except (OSError, ValueError):
        return


def _write_scope(stream, payload):
    # Never block the deadline reader on a full stdin pipe or a lost attachment.
    try:
        stream.write(struct.pack(">I", len(payload)))
        stream.write(payload)
        stream.flush()
    except (OSError, ValueError):
        pass


class DockerEngine:
    def preflight(self, image_id, deadline):
        deadline.remaining()
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="sandbox-preflight") as pool:
            identity = pool.submit(self.identity, deadline)
            image = pool.submit(self.image, image_id, deadline)
            # Resolve in priority order. Pool shutdown joins both probes even on error.
            engine_id = identity.result()
            metadata = image.result()
        deadline.remaining()
        return engine_id, metadata

    def identity(self, deadline):
        value = _run(["info", "--format", "{{.ID}}"], deadline).decode("ascii")
        if not re.fullmatch("[0-9a-f-]{36,64}", value):
            raise Fault("ENGINE_OFFLINE", "Local engine ID unavailable")
        return value

    def image(self, name, deadline):
        raw = _run(["image", "inspect", name], deadline, missing=b"no such image")
        if raw is None:
            raise Fault("IMAGE_MISSING", "Prebuilt image unavailable")
        return json.loads(raw)[0]

    def probe(self, role, image_id, deadline):
        raw = _run(["run", "--rm", *isolation(), image_id, "-I", "-B",
                    f"{SCRIPTS}/probe.py", role], deadline)
        return json.loads(raw)

    def create(self, execution, repo, modules, deadline):
        reader = execution if execution["operation"] == "EXPLORE" else None
        if any(ch in str(repo) for ch in ',\n\r"'):
            with _reader_preparation(reader, "mount"):
                raise Fault("INVALID_MOUNT", "Unsupported Docker mount source", rejected=True)
        with _reader_preparation(reader, "command"):
            command = _command(execution, modules)
        args = [
            "create", "--interactive", *isolation(),
            "--label", f"{EXECUTION}={execution['execution_id']}",
            "--label", f"{WORKSPACE}={execution['workspace_id']}",
            *(["--label", f"{READER}=b-pr6"] if execution["operation"] == "EXPLORE" else []),
            "--mount", f"type=bind,src={repo},dst=/workspace,readonly",
            "--mount", "type=tmpfs,dst=/workspace/.git,tmpfs-size=4096,readonly",
            execution["image_id"], *command,
        ]
        if execution["operation"] == "EXPLORE":
            raw = _run(args, deadline, reader_create=execution)
        else:
            raw = _run(args, deadline)
        value = raw.decode("ascii")
        if not CONTAINER_ID.fullmatch(value):
            raise Fault("CREATE_UNKNOWN", "Cannot verify container ID")
        return value

    def inspect(self, container_id, deadline):
        if not CONTAINER_ID.fullmatch(container_id):
            raise Fault("OWNERSHIP_UNKNOWN", "Invalid container ID")
        raw = _run(["container", "inspect", container_id], deadline,
                   missing=b"no such container")
        return None if raw is None else json.loads(raw)[0]

    def locate(self, execution, deadline):
        """When create acknowledgement was lost, locate by nonce, never by slot name."""
        cid = execution["container_id"]
        if not cid:
            nonce = execution["execution_id"]
            if not re.fullmatch("[0-9a-f]{32}", nonce):
                raise Fault("OWNERSHIP_UNKNOWN", "Invalid execution identifier")
            ids = _run(["container", "ls", "-aq", "--no-trunc", "--filter",
                        f"label={EXECUTION}={nonce}"], deadline).decode("ascii").splitlines()
            if not ids:
                return None
            if len(ids) != 1:
                raise Fault("OWNERSHIP_UNKNOWN", "Ambiguous execution labels")
            cid, = ids
        info = self.inspect(cid, deadline)
        if info is not None:
            labels = info["Config"]["Labels"]
            if (info["Id"] != cid or info["Name"] != "/" + SLOT
                    or labels.get(EXECUTION) != execution["execution_id"]
                    or labels.get(WORKSPACE) != execution["workspace_id"]
                    or (execution["operation"] == "EXPLORE" and labels.get(READER) != "b-pr6")
                    or not IMAGE_ID.fullmatch(execution["image_id"])
                    or info["Image"] != execution["image_id"]):
                raise Fault("OWNERSHIP_UNKNOWN", "Container identity mismatch")
        return info

    def start(self, cid: str, transcript: Transcript, startup: Deadline, end: Deadline):
        """Issue exactly one start. Separate deadlines for exec proof and completion."""
        with _process(["start", "--attach", "--interactive", cid], startup) as process:
            transcript.started = None  # Request sent. Silence cannot prove non-start.
            lines = _Receipts(end.clock)
            stop = threading.Event()
            reader = threading.Thread(target=_read_lines, args=(process.stdout, lines, stop),
                                      daemon=True)
            reader.start()
            armed = False
            try:
                while not transcript.exited and transcript.started is not False:
                    limit = end if transcript.started is True else startup
                    try:
                        # Drain already received frames even if this consumer
                        # was descheduled across the deadline. Never wait past it.
                        line, received_at = lines.get(timeout=max(0, limit.end - limit.clock()))
                    except queue.Empty:
                        raise Fault("TIME_LIMIT", "No response before deadline") from None
                    if received_at >= limit.end:
                        raise Fault("TIME_LIMIT", "Supervisor frame arrived after deadline")
                    if not line:
                        break
                    if line == b"R\n" and not armed and transcript.started is None:
                        # PID 1 starts its clock before R. Charge both startup and
                        # transport time without comparing Windows and Linux clocks.
                        process.stdin.write(f"{end.remaining()}\n".encode("ascii"))
                        process.stdin.flush()
                        if transcript.payload:
                            threading.Thread(target=_write_scope, args=(process.stdin, transcript.payload),
                                             daemon=True).start()
                        armed = True
                        continue
                    if line == b"T\n" and armed:
                        raise Fault("TIME_LIMIT", "Supervisor deadline reached")
                    try:
                        transcript.consume(line, received_at)
                    except (KeyError, TypeError, ValueError, RecursionError):
                        if transcript.events and line.endswith(b"\n"):
                            transcript.events.invalidate()
                        raise Fault("INVALID_REPORT", "Invalid supervisor frame") from None
            finally:
                stop.set()
                if process.poll() is None and not transcript.exited:
                    process.kill()
                reader.join(timeout=max(0.0, min(0.05, end.end - end.clock())))

    def verify_created(self, execution, repo, modules, deadline):
        info = self.locate(execution, deadline)
        if not info or info["State"]["Status"] != "created":
            raise Fault("CREATE_UNKNOWN", "Created container not confirmed")
        self.verify_isolation(info, execution, repo, modules)

    def verify_isolation(self, info, execution, repo, modules):
        config = info["Config"]
        host = info["HostConfig"]
        limits = DEFAULTS.sandbox
        mounts = {m["Destination"]: m for m in info["Mounts"]}
        allowed_env = {"PATH", "LANG", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256",
                       "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "OPENBLAS_NUM_THREADS",
                       "OMP_NUM_THREADS"}
        expected = dict(NetworkMode="none", IpcMode="none", Privileged=False,
                        CapDrop=["ALL"], SecurityOpt=["no-new-privileges"], ReadonlyRootfs=True,
                        Memory=limits.memory_bytes, MemorySwap=limits.memory_bytes,
                        NanoCpus=limits.cpu_cores * 10**9, PidsLimit=limits.pids_limit,
                        Tmpfs={"/tmp": f"rw,noexec,nosuid,nodev,size={limits.tmpfs_bytes},mode=1777"})
        if (any(host[k] != v for k, v in expected.items())
                or host["LogConfig"]["Type"] != "none" or host["CapAdd"]
                or config["User"] != "65532:65532" or config["WorkingDir"] != "/workspace"
                or not config["OpenStdin"] or config["Tty"] or config["Entrypoint"] != [PYTHON]
                or config["Cmd"] != _command(execution, modules)
                or any(pair.split("=", 1)[0] not in allowed_env for pair in config["Env"])
                or len(info["Mounts"]) != 2 or set(mounts) != {"/workspace", "/workspace/.git"}
                or any(m["RW"] for m in mounts.values())
                or mounts["/workspace/.git"]["Type"] != "tmpfs"
                or mounts["/workspace"]["Type"] != "bind"
                or Path(mounts["/workspace"]["Source"]) != repo):
            raise Fault("ISOLATION_ERROR", "Container differs from isolation policy")

    def remove(self, verified_id: str, deadline):
        if not CONTAINER_ID.fullmatch(verified_id):
            raise Fault("OWNERSHIP_UNKNOWN", "Unverified removal target")
        _run(["container", "rm", "--force", verified_id], deadline,
             missing=b"no such container")
        if self.inspect(verified_id, deadline) is not None:
            raise Fault("CLEANUP_UNCONFIRMED", "Container still present")
