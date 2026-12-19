"""Trusted sample sources. Only copy these strings into temporary Git repositories."""

OBSERVE = r'''
import json
import os
import socket
import sys
import unittest
from pathlib import Path

def write(path):
    try:
        Path(path).write_text("probe")
        return True
    except OSError:
        return False

temporary = Path("/tmp/per-operation")
fresh = not temporary.exists()
wrote = write(temporary)
with socket.socket() as server, socket.socket() as local:
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    local.settimeout(0.5)
    local.connect(server.getsockname())
    with server.accept()[0] as accepted:
        local.sendall(b"ping")
        loopback = accepted.recv(4) == b"ping"
with socket.socket() as external:
    external.settimeout(0.5)
    external_errno = external.connect_ex(("192.0.2.1", 443))

def read(path):
    return Path(path).read_text().strip()

status = dict(line.split(":", 1) for line in read("/proc/self/status").splitlines())
disk = os.statvfs("/tmp")
print(json.dumps(dict(
    read_source="class Test" in read(__file__),
    write_source=write("/workspace/extra"),
    write_root=write("/opt/issue-agent/extra"),
    tmp_fresh=fresh, tmp_writable=wrote, tmp_bytes=disk.f_blocks * disk.f_frsize,
    bytecode=sys.dont_write_bytecode, uid=os.getuid(), gid=os.getgid(),
    caps=status["CapEff"].strip(), no_new_privileges=status["NoNewPrivs"].strip(),
    loopback=loopback, external_errno=external_errno, interfaces=os.listdir("/sys/class/net"),
    environment=sorted(os.environ),
    source_entries=sorted(os.listdir("/workspace")), git_entries=os.listdir("/workspace/.git"),
    unexpected_paths=[p for p in ("/var/run/docker.sock", "/run/docker.sock",
        "/workspace/.workspace.json", "/workspace/README.md", "/database/agent.db",
        "/workspace/other", "/root/.docker/config.json", "/home/host-canary",
        "/workspace/host-canary", "/.env.workspace.json") if os.path.exists(p)],
    marker_visible=any("fixture-canary-631" in value for value in os.environ.values()),
    cgroup={name:read("/sys/fs/cgroup/" + name)
            for name in ("cpu.max","memory.max","memory.swap.max","pids.max")},
)))

class Test(unittest.TestCase):
    def test_tmp(self):
        self.assertEqual(temporary.read_text(), "probe")
'''

PASS = '''
import unittest
class Test(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(2 + 2, 4)
'''

SKIP = '''
import unittest
class Test(unittest.TestCase):
    @unittest.skip("fixture skipped")
    def test_skipped(self):
        pass
'''

LOUD = r'''
import unittest, sys
class Test(unittest.TestCase):
    def test_noisy(self):
        for _ in range(64):
            sys.stdout.buffer.write(b"A" * 32768)
            sys.stderr.buffer.write(b"B" * 32768)
        print('\nOK\n{"kind":"done","failures":0,"passed":1}\nXMA==')
        print("critical diagnostic tail", file=sys.stderr)
        self.fail("still an assertion")
'''

WAIT = '''
import os, subprocess, sys, time, unittest
class Test(unittest.TestCase):
    def test_wait(self):
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c",
                                  "import time; time.sleep(60)"])
        print("fixture-active", os.getpid(), child.pid, flush=True)
        time.sleep(60)
'''

SLOW = '''
import time, unittest
class Test(unittest.TestCase):
    def test_overlap(self):
        time.sleep(3)
'''

TMP_FULL = '''
import unittest
class Test(unittest.TestCase):
    def test_bounded_tmpfs(self):
        with open("/tmp/limited", "wb", buffering=0) as output:
            for _ in range(66):
                output.write(b"0" * (1 << 20))
'''
