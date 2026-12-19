"""PID 1 multiplexes two serial job queues. Never add the checkout to this interpreter's path."""
import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

from .runner import environment, plan_fd, send

MAX_RECORD = 256 * 1024
clock = time.monotonic


def stop_tree(proc, other_pids):
    """Do not advance a queue until its process group and adopted children are gone."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=0.08)
    end = clock() + 0.08
    while True:
        try:
            while os.waitpid(-proc.pid, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            # PID 1 adopts orphans. An escaped session is ambiguous: stop the
            # entire namespace instead of assuming it is safe to continue.
            children = Path("/proc/1/task/1/children").read_text().split()
            if set(map(int, children)) - other_pids:
                raise RuntimeError("unattributed descendant")
            return
        if clock() >= end:
            raise RuntimeError("process group still active")
        time.sleep(0.001)


class Job:
    def __init__(self, branch, index, data, deadline, streams):
        self.branch = branch
        self.index = index
        self.deadline = deadline
        self.streams = streams
        self.buffer = bytearray()
        self.finished = False
        self.missing = set()
        directory = tempfile.mkdtemp(prefix=branch + "-")
        read_fd, write_fd = os.pipe()
        fd = plan_fd(data)
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-u", "/opt/issue-agent/_issue_agent_runtime/discover_worker.py",
                 str(write_fd), str(fd), branch], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                pass_fds=(write_fd, fd), env=environment(directory))
        finally:
            os.close(write_fd)
            os.close(fd)
        self.channels = {self.proc.stdout: b"O", self.proc.stderr: b"E", os.fdopen(read_fd, "rb"): b"F"}
        for stream, tag in self.channels.items():
            os.set_blocking(stream.fileno(), False)
            streams.register(stream, selectors.EVENT_READ, (self, tag))

    def drain(self, stream, tag, event):
        try:
            chunk = os.read(stream.fileno(), 16384)
        except BlockingIOError:
            return False
        if not chunk:
            self.streams.unregister(stream)
            stream.close()
            return False
        if tag != b"F":
            send(tag.lower() if self.branch == "adapter" else tag, chunk)
            return True
        self.buffer.extend(chunk)
        if len(self.buffer) > MAX_RECORD + 16384:
            raise ValueError
        while (end := self.buffer.find(b"\n")) >= 0:
            if self.finished or end > MAX_RECORD:
                raise ValueError
            item = json.loads(self.buffer[:end])
            del self.buffer[:end + 1]
            if item == {"finished": True}:
                self.finished = True
                continue
            if item.get("status") == "DEPENDENCY_MISSING" and "missing" in item:
                self.missing.add((item["path"], item["missing"]))
            event(self, "record", item=item)
        return True


def discover(plan, owner, deadline):
    started = clock()
    # Leave a short interval for stopping children and flushing the final frames.
    end = deadline - min(0.15, max(0, (deadline - started) * 0.08))
    # Reserve 20 ms of the adapter window for signal delivery, reap and the final frame.
    ends = {"repository": end, "adapter": min(end, started + min(1, plan["adapter_seconds"]) - 0.02)}
    queues = {"repository": deque(enumerate(plan["roots"])), "adapter": deque(enumerate(plan["adapters"]))}
    active = {}
    fallback = plan["fallback"]
    retry = []
    sequence = 0

    def event(job, kind, **data):
        nonlocal sequence
        now = clock()
        if kind == "record" and now >= job.deadline:
            return
        sequence += 1
        doc = dict(seq=sequence, owner=owner, kind=kind, at_us=int((now - started) * 1e6), **data)
        if job:
            doc.update(branch=job.branch, job=job.index, pid=job.proc.pid)
        line = (json.dumps(doc, separators=(",", ":")) + "\n").encode("ascii")
        for pos in range(0, len(line), 16384):
            send(b"F", line[pos:pos + 16384])

    def schedule(branch):
        queue = queues[branch]
        now = clock()
        if not queue and branch == "repository" and retry and ends[branch] - now > 0.05:
            # One different, evidenced import context, only the unresolved modules.
            index, item = retry.pop(0)
            retry.clear()
            queue.append((index, item))
        if not queue or now >= ends[branch]:
            event(None, "branch_end", branch=branch, pending=len(queue))
            del queues[branch]
            return
        index, data = queue.popleft()
        quota = (ends[branch] - now) / (len(queue) + 1)
        job = Job(branch, index, data, now + quota, streams)
        active[branch] = job
        event(job, "start", grant_us=int(quota * 1e6), remaining=len(queue) + 1,
              scheduled_us=int((now - started) * 1e6),
              retry=[m["path"] for m in data["modules"]] if "extra_root" in data else [])

    def finish(job, status):
        branch = job.branch
        del active[branch]
        try:
            stop_tree(job.proc, {other.proc.pid for other in active.values()})
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            event(job, "abort", code="ISOLATION_UNCONFIRMED")
            send(b"X", b"125")
            os._exit(125)  # Stop the private namespace before admitting any more work.
        for stream, tag in job.channels.items():
            if not stream.closed:
                while status == "ok" and clock() < job.deadline and job.drain(stream, tag, event):
                    pass
                if not stream.closed:
                    streams.unregister(stream)
                    stream.close()
        if status == "ok":
            if clock() >= job.deadline:
                status = "timeout"
            elif job.proc.returncode or not job.finished or job.buffer:
                status = "incomplete"
        event(job, "end", status=status, stopped=True)
        if fallback and branch == "repository" and job.missing and status == "ok":
            root = plan["roots"][job.index]
            option = fallback[0]
            paths = {p for p, name in job.missing if name in option["provides"]}
            if paths and root["top_level_dir"] != option["extra_root"]:
                retry.append((job.index, dict(root, extra_root=option["extra_root"],
                                              modules=[m for m in root["modules"] if m["path"] in paths])))
                fallback.clear()

    with selectors.DefaultSelector() as streams:
        send(b"B")
        event(None, "open", budget_us={k: max(0, int((t - started) * 1e6)) for k, t in ends.items()})
        while queues:
            for branch in list(queues):
                if branch not in active:
                    schedule(branch)
            if not active:
                break
            wait = max(0, min(job.deadline for job in active.values()) - clock())
            for key, _ in streams.select(min(0.01, wait)):
                job, tag = key.data
                if job.branch in active and clock() < job.deadline:
                    try:
                        job.drain(key.fileobj, tag, event)
                    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                        finish(job, "invalid")
            for job in list(active.values()):
                if clock() >= job.deadline:
                    finish(job, "timeout")
                elif job.proc.poll() is not None:
                    finish(job, "ok")
        event(None, "done")
    send(b"X", b"0")
