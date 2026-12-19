"""Run a fixed argv under a killable process tree. No shell or inherited stdin."""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .diagnostics import Failure

# The trusted helper cannot spawn anything until the parent has assigned it to
# the job. -I -S excludes user paths, the checkout and site startup scripts.
_GATE = (
    "import subprocess,sys;"
    "sys.stdin.buffer.read(1)==b'1' or sys.exit(125);"
    "sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))"
)


if os.name == "nt":
    import _winapi
    import ctypes as ct
    from ctypes import wintypes as wt

    class _BasicLimits(ct.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ct.c_int64), ("PerJobUserTimeLimit", ct.c_int64),
            ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ct.c_size_t),
            ("MaximumWorkingSetSize", ct.c_size_t), ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ct.c_size_t), ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class _Limits(ct.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits), ("IoInfo", ct.c_uint64 * 6),
            ("MemoryLimits", ct.c_size_t * 4),
        ]

    class _Accounting(ct.Structure):
        _fields_ = [
            ("Times", ct.c_int64 * 4), ("PageFaults", wt.DWORD),
            ("TotalProcesses", wt.DWORD), ("ActiveProcesses", wt.DWORD),
            ("TerminatedProcesses", wt.DWORD),
        ]

    _kernel = ct.WinDLL("kernel32", use_last_error=True)

    def _api(name, result, *args):
        function = getattr(_kernel, name)
        function.argtypes = args
        function.restype = result
        return function

    _create = _api("CreateJobObjectW", wt.HANDLE, wt.LPVOID, wt.LPCWSTR)
    _assign = _api("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
    _set = _api("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD)
    _query = _api("QueryInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int,
                  wt.LPVOID, wt.DWORD, wt.LPVOID)
    _terminate = _api("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
    _close = _api("CloseHandle", wt.BOOL, wt.HANDLE)

    class _Job:
        def __init__(self, process):
            self.handle = _create(None, None)
            if not self.handle:
                raise ct.WinError(ct.get_last_error())
            limits = _Limits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not (_set(self.handle, 9, ct.byref(limits), ct.sizeof(limits))
                    and _assign(self.handle, int(process._handle))):
                error = ct.WinError(ct.get_last_error())
                _close(self.handle)
                raise error

        def _process_handles(self, handles):
            # Accounting can hit zero before the last process handle is signalled.
            capacity = 16
            while True:
                # JOBOBJECT_BASIC_PROCESS_ID_LIST starts with two DWORD counts.
                data = ct.create_string_buffer(8 + capacity * ct.sizeof(ct.c_size_t))
                if _query(self.handle, 3, data, ct.sizeof(data), None):
                    break
                if ct.get_last_error() != 234:  # ERROR_MORE_DATA
                    raise ct.WinError(ct.get_last_error())
                capacity *= 2
            count = wt.DWORD.from_buffer(data, 4).value
            for pid in (ct.c_size_t * count).from_buffer(data, 8):
                try:
                    handles.append(_winapi.OpenProcess(0x00100000, False, pid))
                except OSError as exc:
                    if exc.winerror != 87:  # already exited
                        raise

        def close(self):
            handles = []
            try:
                self._process_handles(handles)
                if not _terminate(self.handle, 1):
                    raise ct.WinError(ct.get_last_error())
                info = _Accounting()
                until = time.monotonic() + 2
                for handle in handles:
                    timeout = max(0, int((until - time.monotonic()) * 1000))
                    if _winapi.WaitForSingleObject(handle, timeout) != 0:
                        raise Failure("GIT_ERROR", "process exit not confirmed")
                while _query(self.handle, 1, ct.byref(info), ct.sizeof(info), None):
                    if info.ActiveProcesses == 0:
                        return
                    if time.monotonic() >= until:
                        raise Failure("GIT_ERROR", "process tree still active")
                    time.sleep(0.01)
                raise ct.WinError(ct.get_last_error())
            finally:
                _close(self.handle)
                for handle in handles:
                    _winapi.CloseHandle(handle)


def run_process(argv: list[str], cwd: Path, env: dict[str, str],
                remaining: Callable[[], float], sample: Callable[[], None]
                ) -> subprocess.CompletedProcess:
    windows = os.name == "nt"
    command = [sys.executable, "-I", "-S", "-c", _GATE, *argv] if windows else argv
    remaining()
    with subprocess.Popen(
        command, cwd=cwd, env=env, shell=False, start_new_session=not windows,
        creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
        stdin=subprocess.PIPE if windows else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        job = None
        try:
            if windows:
                job = _Job(process)
                remaining()
                process.stdin.write(b"1")
                process.stdin.close()
                process.stdin = None
            while True:
                try:
                    out, err = process.communicate(timeout=min(0.1, remaining()))
                    remaining()
                    return subprocess.CompletedProcess(argv, process.returncode, out, err)
                except subprocess.TimeoutExpired:
                    remaining()
                    sample()
        finally:
            try:
                if job:
                    job.close()
                elif windows:
                    process.kill()  # gate never opened
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            finally:
                if process.returncode is None:
                    process.communicate()
