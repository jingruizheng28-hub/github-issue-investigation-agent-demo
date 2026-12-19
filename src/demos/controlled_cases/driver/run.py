"""04 single local synthetic fixture. No live command or credential input."""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
import zlib

ROOT = Path(__file__).absolute().parent.parent
if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("csv", "pagination"):
        sys.exit(2)
    CASE, PACKAGES = sys.argv.pop(1), sys.argv.pop(1)
else:
    from __main__ import CASE, PACKAGES
CSV = CASE == "csv"
STATE = ROOT.parents[2]
SRC = ROOT.parents[1]
DRIVER = ROOT / "driver"
WORK = STATE / "work"
PROOF = STATE / "proof"
DEPS = Path(PACKAGES).absolute()
TREE = "31cb2a2669b680f2afbb9252e2f786efc381e89d"
HEAD = "c800be7ea9da4dbcdecb74a418c0da39bfebf72f"
PARENT = "7308f3234a33ae790ead7853d3eb4561b0edbdfc"
if CSV:
    TARGET = "63f783bbf63c3a999d596b3395d6bc89a2c92ca1"
    SAMPLE = "7c667c8675e2488416f40f215a6ae79c4d7874ae"
    ISSUE = "ddba0c99f7f00716f57eae11c036f8ec0a56fc1fca57f75fd424a1fea9c4a8f6"
    NAMES = ("csv_parser.py",)
else:
    TARGET = "19d0a58d4422cfc8a32c27bbef461e0d7f703886"
    SAMPLE = "d11e8806103210e9dc7546560101c3ad77d0ecea"
    ISSUE = "24efae01cb8d93301225798a9143ae2494402dbba0b33c1e52746b96f0919dda"
    NAMES = ("catalog_client.py", "catalog_service.py", "check_pagination.py")
PREFIX = "phase2_benchmark/public/t2/" if CSV else "cases/pagination/"
PY = "4d6f5f81a4bca11191c4c7c6b43632694d0a4ce74e068619d8fdc161d469859a"
PINS = "6c3864b6f585386a6bfd0fea52de73de80c4a396f87646570926cab1ff08d1bb"
MODULES = {'base.json': '4cf966d27d330c42b8be3aa47cbf7f82357f03fa4320fe63f931303ebc57b6e3', 'boundary.py': 'c0f30821b51120cde5e07f521ff8a299946e6ff0647b33ca7e3a61578d202f4d', 'controlled.py': '727cdb80fe9278dea8a39d3b4d691a340ca55cc3c9a6347fad168e451779fdba', 'doubles.py': '0395c42d58a70ee1f64d26a3f2ead0554fa814a44dd760f65f2933d7f7df837e', 'gate.py': 'a79d368445aeedd006f40a1971db608e0371332aa939263f76de7f15f5e4f1bf', 'local.py': '0ca84fad3ed82f5816a9727c39333c7c6b7bfbff4ee4756746dbc545d934a8e3', 'negatives.py': '7deb02b13ead686426509cd652eca1c95b99f4b3245fe4f807763fcf3e4beb3c', 'sender.py': '709c264687ce920dbe094d90abf0c32250398d481c5d0f191013fc1116a5a9ea', 'session.py': 'fc71cf4c971cf7de921ece9fe59be7a1bee4dd2f03de1aa1343cbc35048e4255', 'supervise.py': '5355685eb876fbe257bfa618fe8c41866ba2a3eafc1b34733785332eb5c29def', 'wire.py': '8278244433f166ff8ec6354394ed1ed721b611137003c29c4cdf371490a4feec'}
MODES = ("unit", "sdk", "docker")
STDLIB = "bcc11fd5f4263999a78a9c8e07de7974aeb1c1796e7dcb973f8d4e2d4b305c72"
PYROOT = Path(sys.base_prefix)
stage = "bootstrap"
NOTICE = None


class Denied(Exception):
    pass


def check(ok):
    if not ok:
        raise Denied()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def regular(path, directory=False):
    s = path.lstat()
    check(not s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    check(stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode) and s.st_nlink == 1)
    return s


def parents(path):
    for p in [*reversed(path.parents), path]:
        regular(p, True)


def read(path, expected=None):
    regular(path)
    data = path.read_bytes()
    check(expected is None or sha(data) == expected)
    return data


def exact(root, files):
    # Inspect type and name before reading any file, including unexpected files.
    dirs = {""}
    for name in files:
        dirs.update(p.as_posix() for p in Path(name).parents if p != Path("."))
    found = set()
    parents(root)
    for d in dirs:
        p = root / d
        parents(p)
        for f in p.iterdir():
            key = f.relative_to(root).as_posix()
            check(key in dirs or key in files)
            regular(f, key in dirs)
            if key in files:
                found.add(key)
    check(found == set(files))
    return {key: read(root / key, expected) for key, expected in files.items()}


def oid(kind, data):
    return hashlib.sha1(kind.encode() + b" " + str(len(data)).encode() + b"\0" + data).hexdigest()


def tree(files):
    nested, rows = {}, {}
    for path, blob in files.items():
        name, slash, tail = path.partition("/")
        if slash:
            nested.setdefault(name, {})[tail] = blob
        else:
            rows[name] = b"100644 " + name.encode() + b"\0" + bytes.fromhex(blob)
    for name, group in nested.items():
        rows[name + "/"] = b"40000 " + name.encode() + b"\0" + bytes.fromhex(oid("tree", tree(group)))
    return b"".join(rows[k] for k in sorted(rows))


def baseline():
    return json.loads(read(DRIVER / "base.json", MODULES["base.json"]))


def provenance():
    global stage
    stage = "source"
    pins = baseline()
    check(len(pins) == 277)
    # Reject shadow modules before putting the checkout on sys.path.
    allowed = {SRC / k for k in pins}
    directories = {SRC, ROOT.parent}
    for path in allowed:
        directories.update(p for p in path.parents if p.is_relative_to(SRC))
    for directory in directories:
        parents(directory)
        for entry in directory.iterdir():
            if entry == ROOT or (directory == SRC and entry.name == ".git"):
                continue
            check(entry in directories or entry in allowed)
    blobs, files = {}, {}
    for k, pin in pins.items():
        path = SRC / k
        parents(path.parent)
        data = read(path, pin)
        blobs[k] = oid("blob", data)
        if k == PREFIX + "issue.md":
            issue = data
        if k.startswith(PREFIX + "repo/"):
            files[k.removeprefix(PREFIX + "repo/")] = data
    check(oid("tree", tree(blobs)) == TREE)
    stage = "fixture"
    check(sha(issue) == ISSUE and tuple(sorted(files)) == NAMES)
    check(oid("tree", tree({k:oid("blob",v) for k,v in files.items()})) == SAMPLE)
    return pins, issue.decode("utf8"), files


def dependencies():
    # Exactly the package bytes in the independent RECORD set. No .pth or bytecode.
    pins = json.loads(read(DRIVER / "deps.json", PINS))
    parents(DEPS)
    result = {k:base64.urlsafe_b64decode(v+"=").hex() for k,v in pins.items()}
    check(len(result) == 3101)
    exact(DEPS, result)
    return result


def preflight():
    check(sys.version_info[:3] == (3, 12, 10) and sys.flags.isolated and sys.flags.no_site
          and sys.dont_write_bytecode and STATE == Path.cwd() and ROOT == STATE / "src/demos/controlled_cases")
    parents(WORK)
    parents(PROOF)
    check(Path(sys.executable) == PYROOT / "python.exe" and not (PYROOT / "python312.zip").exists())
    read(Path(sys.executable), PY)
    exact(DRIVER, {**MODULES, "run.py": None, "deps.json": PINS, "python.json": STDLIB})
    stdlib = json.loads(read(DRIVER / "python.json", STDLIB))
    check(len(stdlib) == 649)
    for name, pin in stdlib.items():
        read(PYROOT / name, pin)
    sys.path[:] = [str(PYROOT / "DLLs"), str(PYROOT / "Lib")]
    # Ignore pre-existing bytecode for all further imports.
    sys.pycache_prefix = str(WORK / "absent-cache")
    check(not os.path.lexists(sys.pycache_prefix))


def save(path, record):
    with path.open("x", encoding="ascii") as out:
        json.dump(record, out, sort_keys=True, indent=2)
        out.flush()
        os.fsync(out.fileno())


def origins(pkgs, sources, vendor):
    result = {}
    stdlib = json.loads(read(DRIVER / "python.json", STDLIB))
    for m in list(sys.modules.values()):
        loc = getattr(m, "__file__", None)
        if not loc or loc.startswith("<"):
            continue
        p = Path(loc).absolute()
        for root, prefix, pins in [ (pkgs, "deps", vendor),
                                   (DRIVER, "driver", {**MODULES, "run.py": None}),
                                   (SRC, "source", sources), (PYROOT, "python", stdlib)]:
            if p.is_relative_to(root):
                key = p.relative_to(root).as_posix()
                result[prefix + "/" + key] = sha(read(p, pins[key]))
                break
        else:
            raise Denied()
    return result


def task(mode, run, facts):
    global stage
    import logging
    logging.disable(100)
    import socket
    from supervise import environment
    from wire import COMMAND
    def guard(event, args):
        if (event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                      "socket.sendto", "socket.bind", "os.system", "os.startfile", "winreg.OpenKey")
                or event == "socket.__new__" and args[1] in (socket.AF_INET, socket.AF_INET6)):
            raise Denied()
        if event == "subprocess.Popen":
            exe, argv, cwd, env = args
            check(env is not None and
                  set(env) <= {"SYSTEMROOT", "WINDIR", "PATH", "HOME", "USERPROFILE", "TEMP", "TMP"})
            # Windows emits the serialized CreateProcess command line in the audit event.
            cmd = argv if isinstance(argv, str) else subprocess.list2cmdline(argv)
            helpers = [subprocess.list2cmdline([sys.executable, "-I", "-B", "-S",
                       str(SRC / "environment/discovery" / x)]) for x in ("reader.py","structure.py")]
            docker = subprocess.list2cmdline([str(DOCKER), "--host", "npipe:////./pipe/dockerDesktopLinuxEngine",
                                              "--config", str(cwd)]) + " "
            if cmd == subprocess.list2cmdline(COMMAND):
                check(exe in (None, sys.executable) and cwd is None and env == environment(run))
                return
            check(exe in (None, sys.executable) and cmd in helpers or
                  mode in ("docker", "live") and exe in (None, str(DOCKER)) and cmd.startswith(docker))
    sys.addaudithook(guard)
    sources, issue, files = provenance()
    facts.update(source_count=len(sources), tree=TREE, commit=HEAD, parent=PARENT, offline_anchor_model_allowed=False,
                 sample_commit=TARGET, sample_tree=SAMPLE, issue=ISSUE, files={k: sha(v) for k,v in files.items()})
    stage = "dependencies"
    pkgs = DEPS
    vendor = {} if mode == "unit" else dependencies()
    facts["dependency_count"] = len(vendor)
    stage = "import"

    sys.path.extend([str(DRIVER), str(SRC)] + ([str(pkgs)] if vendor else []))
    if vendor:
        import openminion
        check(openminion.__version__ == "0.1.9")
    if mode == "unit":
        import doubles
        doubles.install()
    import session
    stage = "loop"
    origins(pkgs, sources, vendor)
    session.execute(mode, run, facts, issue, files)
    stage = "imports"
    table = origins(pkgs, sources, vendor)
    save(run / "imports.json", table)
    facts.update(imports=len(table), imports_sha256=sha(read(run / "imports.json")))
    stage = "recheck"
    if vendor:
        dependencies()
    preflight()
    provenance()
    facts["external_provenance_checked"] = True
    from controlled import scope
    check(scope() == facts["scope"])


DOCKER = PYROOT.parents[1] / "DockerDesktop/resources/bin/docker.exe"


def child(mode, run, notice=None):
    global NOTICE
    NOTICE = notice
    sys.modules["boot"] = sys.modules[__name__]
    facts = dict(mode=mode, status="refused", dispatch=0, sdk_prepared=0, sdk_encoded=0, feedback=0,
                 cleanup="not_started", step4b=False, public_source="source_mismatch")
    try:
        check((notice is not None) == (mode == "live"))
        if notice is None:
            check(mode in MODES and sys.stdin.buffer.read(1) == b"1")
        preflight()
        parents(run)
        if notice is None:
            check(run.parent == WORK and json.loads(read(run / "once.lock")) == {"scope":mode,"state":"consumed"})
        else:
            sys.path.append(str(DRIVER))
            check(Path(sys.modules["__main__"].__file__).absolute() == DRIVER / "controlled.py"
                  and sys.argv[1:] == ["_job", "--04-once", notice])
            from controlled import RUN, authorize
            check(run == RUN and authorize(notice) == json.loads(read(run / "once.lock"))["scope"])
        sys.path.append(str(DRIVER))
        save(run / "started.lock", {"state":"no_replay", "worker":os.getpid()})
        task(mode, run, facts)
        facts["status"] = "live_complete" if notice else "offline_complete"
    except BaseException as err:
        facts["stage"] = stage
        facts["failure"] = type(err).__name__ if type(err) in (Denied, PermissionError, FileNotFoundError,
             ValueError, ImportError, ModuleNotFoundError, OSError, RuntimeError, TypeError, KeyError,
             AttributeError, TimeoutError, AssertionError, IndexError) else "blocked"
        trace = err.__traceback__
        facts["lines"] = []
        while trace:
            name = Path(trace.tb_frame.f_code.co_filename).name
            if name in MODULES or name == "run.py":
                facts["lines"].append([name, trace.tb_lineno])
            trace = trace.tb_next
        cause = err.__cause__
        while cause is not None:
            trace = cause.__traceback__
            while trace:
                name = Path(trace.tb_frame.f_code.co_filename).name
                if name in MODULES or name == "run.py":
                    facts["lines"].append([name, trace.tb_lineno])
                trace = trace.tb_next
            cause = cause.__cause__
    if facts["cleanup"] == "not_started" and (run / "data").exists():
        facts["cleanup"] = "unverified"
    save(run / "result.json", facts)
    return int(facts["status"] == "refused")


def audit_shapes():
    # Supervisor only. Abort every registry event before any Windows operation.
    import winreg
    class Blocked(Exception):
        pass

    def stop(event, args):
        if event.startswith("winreg."):
            check((event, args) == expected)
            raise Blocked()

    sys.addaudithook(stop)
    name = "OfflineShapeProbe"
    for expected, probe in (
        (("winreg.OpenKey", (0, name, 1)), lambda: winreg.OpenKey(0, name, 0, winreg.KEY_QUERY_VALUE)),
        (("winreg.QueryValue", (0, None, name)), lambda: winreg.QueryValueEx(0, name)),
    ):
        try:
            probe()
        except Blocked:
            continue
        raise Denied()


def launch(mode):
    preflight()
    check(mode in MODES)
    name = "offline-" + str(time.time_ns())
    run = WORK / name
    sys.path.append(str(DRIVER))
    from controlled import scope, consume, job
    scope()
    audit_shapes()
    consume(run)
    save(run / "once.lock", {"scope": mode, "state": "consumed"})
    from supervise import bounded
    if mode == "unit":
        check(bounded([sys.executable, "-I", "-B", "-S", "-c", "import time;time.sleep(10)"], run, .4) == 124)
    code = job(sys.modules[__name__], run, [sys.executable, "-I", "-B", "-S", __file__, CASE, PACKAGES, mode, name])
    result = run / "result.json"
    facts = json.loads(read(result))
    facts.update(run=name, exit=code, entry=sha(read(DRIVER / "run.py")), deadline_job_test=mode == "unit",
                 winreg_null_probes_blocked=2, stdlib_count=649)
    save(PROOF / (name + ".json"), facts)
    print(name, facts["status"], facts.get("stage", ""), facts.get("failure", ""), facts.get("lines", []))
    return code


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] in MODES and sys.argv[2].startswith("offline-") and sys.argv[2][8:].isdigit():
            code = child(sys.argv[1], WORK / sys.argv[2])
        elif len(sys.argv) <= 2:
            code = launch(sys.argv[1] if len(sys.argv) == 2 else "unit")
        else:
            raise Denied()
    except BaseException:
        print("refused")
        code = 2
    sys.exit(code)
