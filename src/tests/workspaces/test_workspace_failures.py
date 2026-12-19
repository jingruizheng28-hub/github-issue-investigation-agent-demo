import errno
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from environment.checkout import Deadline, _environment, _error, run_process
from environment.config import MB
from environment.diagnostics import Failure
from environment.storage import tree_bytes
from .support import Clock, WorkspaceCase, git, note


def rejected(stderr):
    return subprocess.CompletedProcess([], 128, b"", stderr)


def assert_stopped(test, pid):
    if os.name == "nt":
        import _winapi
        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except OSError as exc:
            if exc.winerror != 87:  # PID no longer exists
                raise
        else:
            try:
                test.assertEqual(_winapi.WaitForSingleObject(handle, 0), 0)
            finally:
                _winapi.CloseHandle(handle)
    else:
        status = Path(f"/proc/{pid}/stat")
        if status.exists():
            test.assertEqual(status.read_text().split()[2], "Z")
        elif not Path("/proc").exists():
            with test.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
    note(pid=pid, stopped=True)


class Failures(WorkspaceCase):
    def test_F01_transient_and_persistent_reset(self):
        _, second = self.versions()
        for mode in ("recover", "repeat", "next_stage"):
            clock = Clock()
            manager = self.new_manager(clock=clock, sleep=clock.sleep)
            attempts = []

            def reset(args, cwd, env, remaining, sample):
                attempts.append("remote" if "ls-remote" in args else "transfer")
                if (len(attempts) == 1 or mode == "repeat"
                        or (mode == "next_stage" and "clone" in args)):
                    return rejected(b"connection reset by peer")
                return run_process(args, cwd, env, remaining, sample)

            with self.subTest(mode=mode), patch("environment.checkout.run_process", reset):
                if mode == "recover":
                    self.verified(self.prepare(mode, manager=manager), second)
                    manager.cleanup_workspace(mode)
                    self.assertEqual(self.archived(mode)["preparation_duration_ms"], 1000)
                else:
                    with self.fails("NETWORK_ERROR"):
                        self.prepare(mode, manager=manager)
                    self.archived(mode, "failed")
                    self.assertEqual(len(attempts), 2 if mode == "repeat" else 3)
                self.assertEqual(attempts.count("remote"), 2)
                self.assertEqual(clock.waits, [1])
                note(mode=mode, waits=clock.waits, attempts=attempts)

    def test_F02_repository_inaccessible(self):
        with patch("environment.checkout.run_process",
                   return_value=rejected(b"fatal: requested URL returned error: 404")) as run:
            with self.fails("REPOSITORY_ERROR"):
                self.prepare()
            self.assertEqual(run.call_count, 1)
        error = self.archived(status="failed")["error_message"]
        self.assertIn("HTTP 404", error)
        self.assertNotIn("not found", error)
        self.assertNotIn("clone", self.stages())
        generic = b"fatal: Could not read from remote repository."
        with patch("environment.checkout.run_process", return_value=rejected(generic)) as run:
            with self.fails("GIT_ERROR"):
                self.prepare("generic")
            self.assertEqual(run.call_count, 1)
        self.assertIn("unknown Git failure", self.archived("generic", "failed")["error_message"])

    def test_F03_missing_sha_and_non_commit(self):
        self.versions()
        blob = git(self.source, "rev-parse", "HEAD:version.txt")
        for task, sha in [("absent", "d" * 40), ("blob", blob)]:
            with self.subTest(task=task), self.fails("VERSION_ERROR"):
                self.prepare(task, sha)
            self.assertNotIn("ready", self.stages(task))
            self.assertNotIn("full_clone", self.stages(task))
            self.assertNotIn("checkout", self.stages(task))
            self.assertEqual(self.archived(task, "failed")["requested_version"], sha)
        self.assertNotIn("fetch", self.stages("blob"))
        # An arbitrary 40-character SHA may contain the digits of an HTTP error.
        message = b"upload-pack: not our ref " + b"404" + b"a" * 37
        self.assertEqual(_error("fetch", message, 128).code, "VERSION_ERROR")

    def test_F04_deadlines_and_live_process_tree(self):
        for task, usable, expected in [("step", 100, 3), ("phase", 100, 20), ("A", 5, 5),
                                       ("empty", 0, 0)]:
            clock = Clock()
            manager = self.new_manager(clock=clock, usable_seconds=lambda key: usable - clock())
            limits = []

            def delayed(args, cwd, env, remaining, sample):
                limits.append(remaining())
                if task == "A" and "ls-remote" in args:
                    return subprocess.CompletedProcess(args, 0, b"ref: refs/heads/develop\tHEAD\n"
                                                        + b"a" * 40 + b"\tHEAD\n", b"")
                clock.seconds += expected
                remaining()
                self.fail("did not enforce the deadline")

            with patch("environment.checkout.run_process", delayed), self.fails("WORKSPACE_TIMEOUT"):
                self.prepare(task, manager=manager)
            self.assertEqual(limits, [] if task == "empty" else [3, 5] if task == "A" else [3])
            note(task=task, limits=limits, elapsed=clock())
            self.assertFalse(list(self.root.iterdir()))

        # One reset at t=2, one wait. A originally gave us four seconds.
        clock = Clock()
        manager = self.new_manager(clock=clock, sleep=clock.sleep, usable_seconds=lambda _: 4)
        limits = []

        def fail_twice(args, cwd, env, remaining, sample):
            limits.append(remaining())
            clock.seconds += 2 if len(limits) == 1 else 1
            return rejected(b"connection reset")

        with patch("environment.checkout.run_process", fail_twice), self.fails("WORKSPACE_TIMEOUT"):
            self.prepare("retry", manager=manager)
        self.assertEqual(limits, [3, 1])
        self.assertEqual(clock.waits, [1])

        script = (
            "import subprocess,sys,time,os,pathlib;"
            "p=subprocess.Popen([sys.executable,'-I','-S','-c','import time;time.sleep(15)']);"
            "pathlib.Path('pids').write_text(str(os.getpid())+' '+str(p.pid));time.sleep(15)"
        )
        deadline = Deadline(1.5, time.monotonic, None)
        with self.assertRaisesRegex(Failure, "time exhausted"):
            run_process([sys.executable, "-I", "-S", "-c", script], self.tmp,
                        _environment(self.tmp, "file"), deadline.remaining, lambda: None)
        ids = (self.tmp / "pids").read_text().split()
        self.assertEqual(len(ids), 2)
        for pid in ids:
            assert_stopped(self, int(pid))

    def test_F05_single_limit_and_writer_termination(self):
        config = replace(self.config, max_workspace_size_mb=4096 / MB)
        manager = self.new_manager(config)
        probe = self.root / "probe"
        probe.mkdir()
        payload = probe / "payload"
        payload.write_bytes(b"x" * 4096)
        self.assertEqual(manager.storage.capacity(probe), (4096, 4096))
        with payload.open("ab") as f:
            f.write(b"x")
        with self.assertRaisesRegex(Failure, "4097 bytes"):
            manager.storage.capacity(probe)
        self.versions()
        pidfile = self.tmp / "writer.pid"

        def overflow(args, cwd, env, remaining, sample):
            if "clone" in args:
                script = (
                    "import os,sys,time,pathlib;"
                    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()));"
                    "pathlib.Path('partial-pack').write_bytes(b'x'*8192);time.sleep(12)"
                )
                args = [sys.executable, "-I", "-S", "-c", script, str(pidfile)]
            return run_process(args, cwd, env, remaining, sample)

        with patch("environment.checkout.run_process", overflow), self.fails("RESOURCE_ERROR"):
            self.prepare(manager=manager)
        assert_stopped(self, int(pidfile.read_text()))
        self.assertNotIn("full_clone", self.stages())
        self.assertEqual(list(self.root.iterdir()), [probe])
        history = self.archived(status="failed")
        self.assertIn("workspace limit", history["error_message"])
        self.assertGreaterEqual(history["workspace_size_bytes"], 8192)

    def test_F06_total_includes_orphans_and_retained(self):
        _, second = self.versions()
        owner = self.retained_manager("saved")
        path = self.verified(self.prepare("saved", manager=owner), second)
        owner.cleanup_workspace("saved")
        orphan = self.root / "orphan"
        orphan.mkdir()
        payload = orphan / "part"
        payload.write_bytes(b"123")
        amount = tree_bytes(self.root)
        manager = self.new_manager(replace(self.config, max_total_workspace_size_mb=amount / MB))
        self.assertEqual(manager.storage.capacity(path.parent)[1], amount)
        payload.write_bytes(b"1234")
        with patch("environment.checkout.run_process") as run, self.fails("RESOURCE_ERROR"):
            self.prepare(manager=manager)
        run.assert_not_called()
        self.assertIn("total limit", self.archived(status="failed")["error_message"])
        self.assertEqual(tree_bytes(self.root), amount + 1)
        self.assertEqual(payload.read_bytes(), b"1234")
        self.assertEqual((path / "version.txt").read_text(), "V2")
        note(limit=amount, observed=tree_bytes(self.root))
        manager.release_retained("saved")

    def test_F13_cause_and_redaction(self):
        secret = "synthetic-private-value"
        self.versions()
        for task, local in [("spawn", b"cannot spawn sh: Permission denied"),
                            ("msys", b"fatal error - NtCreateDirectoryObject: 0xC0000022")]:
            output = local + b"\nfatal: Could not read from remote repository."
            with patch("environment.checkout.run_process", return_value=rejected(output)) as run:
                with self.fails("GIT_ERROR"):
                    self.prepare(task)
                self.assertEqual(run.call_count, 1)
            error = self.archived(task, "failed")["error_message"]
            self.assertIn("[remote] exit=128", error)
            self.assertNotIn(local.decode(), error)
        with patch("environment.checkout.shutil.which", return_value=None), self.fails("GIT_ERROR"):
            self.prepare("git")
        self.assertIn("Git executable unavailable", self.archived("git", "failed")["error_message"])
        dirty = f"https://user:{secret}@example.test token={secret} raw-server-output".encode()
        for task, feedback, code in [
            ("disk", b"No space left on device ", "RESOURCE_ERROR"),
            ("unknown", b"unexpected ", "GIT_ERROR"),
        ]:
            with patch("environment.checkout.run_process",
                       return_value=rejected(feedback + dirty)), self.fails(code):
                self.prepare(task)
            history = self.archived(task, "failed")
            self.assertIn("exit=128", history["error_message"])
            self.assertNotIn(secret, str(dict(history)))
        with patch("environment.checkout.run_process",
                   side_effect=OSError(errno.ENOSPC, secret)), self.fails("RESOURCE_ERROR"):
            self.prepare("enospc")
        self.assertNotIn(secret, self.archived("enospc", "failed")["error_message"])

        def mismatch(args, cwd, env, remaining, sample):
            result = run_process(args, cwd, env, remaining, sample)
            if "--verify" in args:
                result.stdout = b"a" * 40
            return result

        with patch("environment.checkout.run_process", mismatch), self.fails("VERSION_ERROR"):
            self.prepare("mismatch")
        record = self.events[-1]
        self.assertEqual(record["actual"], "a" * 40)
        self.assertNotEqual(record["expected"], record["actual"])
        self.assertEqual(record["stage"], "prepare_failed")
        self.assertEqual(record["failed_stage"], "verify")
        for key in ("elapsed_ms", "remaining_ms", "retries", "fallbacks", "size_bytes"):
            self.assertIn(key, record)
        self.assertNotIn(secret, json.dumps(self.events))
        self.assertNotIn("raw-server-output", json.dumps(self.events))
        self.assertNotIn(str(self.tmp), str(self.events))

        # If the abort also fails, neither diagnosis should erase the other.
        with patch("environment.checkout.shutil.which", return_value=None), patch.object(
                self.manager.storage, "remove", side_effect=PermissionError(secret)
        ), self.fails("GIT_ERROR"):
            self.prepare("double")
        row = self.db.get("double")
        self.assertEqual(row["workspace_status"], "cleanup_failed")
        self.assertIn("GIT_ERROR", row["error_message"])
        self.assertIn("FILESYSTEM_ERROR", row["error_message"])
        self.manager.cleanup_workspace("double")
        self.assertNotIn(secret, self.archived("double", "failed")["error_message"])
        self.assertNotIn(secret, json.dumps(self.events))
