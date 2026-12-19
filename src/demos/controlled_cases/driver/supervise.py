"""An empty-by-construction environment and a kill-on-close Windows job."""
import ctypes as ct
from ctypes import wintypes as w
import subprocess
import time

kernel = ct.WinDLL("kernel32", use_last_error=True)


def api(name, args, result=w.BOOL):
    f = getattr(kernel, name)
    f.argtypes, f.restype = args, result
    return f


create = api("CreateJobObjectW", [w.LPVOID, w.LPCWSTR], w.HANDLE)
assign = api("AssignProcessToJobObject", [w.HANDLE, w.HANDLE])
configure = api("SetInformationJobObject", [w.HANDLE, ct.c_int, w.LPVOID, w.DWORD])
close = api("CloseHandle", [w.HANDLE])
terminate = api("TerminateJobObject", [w.HANDLE, w.UINT])


def bounded(command, run, seconds):
    start = time.monotonic()
    job = create(None, None)
    if not job:
        raise OSError()
    try:
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, Windows x64, BasicLimitInformation.LimitFlags
        config = ct.create_string_buffer(144)
        ct.c_uint32.from_buffer(config, 16).value = 0x2000
        if ct.sizeof(ct.c_void_p) != 8 or not configure(job, 9, config, len(config)):
            raise OSError()
        env = environment(run)
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            if not assign(job, int(proc._handle)):
                proc.kill()
                raise OSError()
            try:
                proc.communicate(b"1", timeout=max(0, start + seconds - time.monotonic()))
                return proc.returncode
            except subprocess.TimeoutExpired:
                if not terminate(job, 124):
                    proc.kill()
                proc.wait(3)
                return 124
    finally:
        close(job)


def environment(run):
    return dict(SYSTEMROOT=r"C:\Windows", WINDIR=r"C:\Windows", PATH=r"C:\Windows\System32",
                   TEMP=str(run), TMP=str(run), HOME=str(run), USERPROFILE=str(run))
