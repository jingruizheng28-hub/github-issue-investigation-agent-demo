import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("csv", "pagination"):
        sys.exit(2)
    CASE, PACKAGES = sys.argv.pop(1), sys.argv.pop(1)
else:
    from __main__ import CASE, PACKAGES
CSV = CASE == "csv"
ROOT = Path(__file__).absolute().parent.parent
STATE = ROOT.parents[2]
TASK = "controlled-v1-" + CASE
ENTRY = "driver/controlled.py"
RUN = STATE / "work" / TASK
REVIEW = STATE / "reviews" / (TASK + ".json")


def require(value):
    if not value:
        raise ValueError()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def checked(path):
    for p in reversed(path.parents):
        s = p.lstat()
        require(stat.S_ISDIR(s.st_mode) and not s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    s = path.lstat()
    require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and
            not s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return path.read_bytes()


def scope():
    directory = ROOT / "driver"
    names = sorted(p.name for p in directory.iterdir())
    require(all(re.fullmatch("[a-z0-9_]+[.](py|json)", n) for n in names))
    data = "".join(f"{digest(checked(directory / n))}  driver/{n}\n" for n in names).encode("ascii")
    require(data == checked(ROOT / "driver.sha256"))
    directory_hash = digest(os.path.normcase(str(STATE.resolve(strict=True))).encode("utf-8"))
    return digest(data + CASE.encode() + b"\0" + directory_hash.encode("ascii"))


def verify(raw, notice, manifest, entry, task):
    require(re.fullmatch("[0-9a-f]{64}", notice) and digest(raw) == notice and len(raw) <= 4096)
    actual = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
    expected = dict(reviewer="02", operator="04", task=task, entry=ENTRY,
                    entry_sha256=entry, scope=manifest, provider="deepseek", model="deepseek-flash",
                    thinking={"type": "disabled"}, tasks=1)
    require(actual == expected and type(actual["tasks"]) is int)


def authorize(notice):
    require(Path.cwd() == STATE and Path(__file__).absolute() == ROOT / ENTRY and
            sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
    manifest = scope()
    verify(checked(REVIEW), notice, manifest, digest(checked(ROOT / ENTRY)), TASK)
    return manifest


def operator(args):
    require(len(args) == 2 and args[0] == "--04-once" and re.fullmatch("[0-9a-f]{64}", args[1]))
    return args[1]


def consume(path):
    path.mkdir(exist_ok=False)


def job(boot, path, cmd):
    # Both supervisors restore the driver import path after preflight.
    if str(boot.DRIVER) not in sys.path:
        sys.path.append(str(boot.DRIVER))
    from supervise import bounded
    boot.save(path / "clock.json", dict(start=time.monotonic()))
    code = bounded(cmd, path, 120)
    if not (path / "result.json").exists():
        boot.save(path / "result.json", dict(status="timeout_or_unknown", cleanup="unverified"))
        return 124
    return code


def main(args):
    require(__name__ == "__main__" and sys.argv[1:] == args and
            Path(sys.argv[0]).absolute() == ROOT / ENTRY)
    worker = len(args) == 3 and args[0] == "_job"
    notice = operator(args[1:] if worker else args)
    if worker:
        require(sys.stdin.buffer.read(1) == b"1")
    manifest = authorize(notice)  # Verify every local module before importing one.
    require(not {"run", "boot", "controlled", "sender", "supervise", "wire", "session"} & sys.modules.keys())
    sys.pycache_prefix = str(STATE / "work/absent-cache")
    require(not os.path.lexists(sys.pycache_prefix))
    sys.path.append(str(ROOT / "driver"))
    import run as boot
    require(Path(boot.__file__) == ROOT / "driver/run.py")
    sys.modules["boot"] = boot
    boot.preflight()
    lock = dict(scope=manifest, notice=notice, task=TASK, state="consumed")
    if worker:
        boot.parents(RUN)
        state = json.loads(checked(RUN / "once.lock"))
        require(state == dict(lock, supervisor=os.getppid()))
        return boot.child("live", RUN, notice)
    boot.provenance()
    boot.dependencies()
    boot.origins(boot.DEPS, {}, {})
    require(authorize(notice) == manifest)
    consume(RUN)
    boot.save(RUN / "once.lock", dict(lock, supervisor=os.getpid()))
    cmd = [sys.executable, "-I", "-B", "-S", str(ROOT / ENTRY), CASE, PACKAGES, "_job", *args]
    return job(boot, RUN, cmd)


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except BaseException:
        code = 2
    print("complete" if code == 0 else "stopped")
    sys.exit(code)
