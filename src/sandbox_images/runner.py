"""PID 1. Frame test output separately from the worker's private result pipe."""
import base64
import hashlib
import json
import struct
import os
import selectors
import signal
import subprocess
import sys
import time


def send(tag, block=b""):
    sys.stdout.buffer.write(tag + base64.b64encode(block) + b"\n")


def expire(*_):
    # Exiting PID 1 terminates every task in this private PID namespace,
    # including descendants in other sessions. Never wait for a blocked log pipe.
    try:
        os.set_blocking(1, False)
        os.write(1, b"T\n")
    finally:
        os._exit(124)


def environment(tmp=None):
    env = {"HOME": tmp or "/tmp", "PATH": "/usr/local/bin:/usr/bin:/bin",
           "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
           "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
    if tmp is not None:
        env["TMPDIR"] = tmp
    return env


def plan_fd(plan):
    fd = os.memfd_create("approved-plan")
    with os.fdopen(fd, "wb", closefd=False) as stream:
        stream.write(json.dumps(plan, separators=(",", ":")).encode("ascii"))
        stream.seek(0)
    return fd


def read_scope(operation, digest):
    size, = struct.unpack(">I", sys.stdin.buffer.read(4))
    if not 0 < size <= 2 * 1024 * 1024 + 128:
        raise ValueError
    block = sys.stdin.buffer.read(size)
    if len(block) != size or hashlib.sha256(block).hexdigest() != digest:
        raise ValueError
    request = json.loads(block)
    if request["operation"] != operation or request["version"] != 4:
        raise ValueError
    return request


def main():
    signal.signal(signal.SIGALRM, expire)
    signal.alarm(5)  # No grant (e.g. lost attachment) means no worker.
    ready = time.monotonic()
    send(b"R")
    grant = sys.stdin.buffer.readline(64)
    if not grant.endswith(b"\n"):
        send(b"N")
        return
    remaining = ready + float(grant) - time.monotonic()
    if not 0 < remaining <= 15:
        send(b"N")
        return
    signal.setitimer(signal.ITIMER_REAL, remaining)
    args = sys.argv[1:]
    fd = None
    if len(args) == 3 and args[1] == "--plan-v4":
        try:
            request = read_scope(args[0], args[2])
        except (KeyError, ValueError, struct.error):
            send(b"N")
            return
        sys.path.insert(0, "/opt/issue-agent")
        if args[0] == "DISCOVER":
            from _issue_agent_runtime.discovery import discover
            discover(request["plan"], request["owner"], ready + float(grant))
            return
        fd = plan_fd(request["plan"])
        args[2] = str(fd)
    read_fd, write_fd = os.pipe()
    try:
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-u", "/opt/issue-agent/_issue_agent_runtime/worker.py",
             str(write_fd), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=(write_fd,) if fd is None else (write_fd, fd), env=environment(),
        )
    except OSError:
        send(b"N")
        return
    finally:
        os.close(write_fd)
        if fd is not None:
            os.close(fd)
    send(b"B")  # Popen confirmed exec, independently of the test process's logs.
    with selectors.DefaultSelector() as streams:
        for stream, tag in ((child.stdout, b"O"), (child.stderr, b"E"), (read_fd, b"F")):
            streams.register(stream, selectors.EVENT_READ, tag)
        while streams.get_map() and child.poll() is None:
            for key, _ in streams.select(timeout=0.05):
                block = os.read(key.fd, 16384)
                if block:
                    send(key.data, block)
                else:
                    streams.unregister(key.fd)
        # A descendant can inherit a log FD. Drain the bytes already queued at
        # worker exit, without waiting for that descendant to close the pipe.
        for key in streams.get_map().values():
            os.set_blocking(key.fd, False)
            for _ in range(64):
                try:
                    block = os.read(key.fd, 16384)
                except BlockingIOError:
                    break
                if not block:
                    break
                send(key.data, block)
    send(b"X", str(child.wait()).encode())


if __name__ == "__main__":
    main()
