"""Private child. No SDK, product imports, shell, subprocesses, proxies or redirects."""
import http.client
import io
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import time
import winreg

if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("csv", "pagination"):
        sys.exit(2)
    CASE, PACKAGES = sys.argv.pop(1), sys.argv.pop(1)
else:
    from __main__ import CASE, PACKAGES
CSV = CASE == "csv"

if __name__ == "__main__":
    import hashlib
    directory = Path(__file__).absolute().parent
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and directory == Path.cwd() / "src/demos/controlled_cases/driver" and len(sys.argv) == 1
            and not {"boot", "run", "controlled", "wire"} & sys.modules.keys()):
        sys.exit(1)
    sys.pycache_prefix = str(Path.cwd() / "work/absent-cache")
    if os.path.lexists(sys.pycache_prefix):
        sys.exit(1)
    sys.path.append(str(directory))
    if (Path(sys.argv[0]).absolute() != directory / "sender.py"
            or hashlib.sha256((directory / "controlled.py").read_bytes()).hexdigest() !=
            "727cdb80fe9278dea8a39d3b4d691a340ca55cc3c9a6347fad168e451779fdba"):
        sys.exit(1)
    import controlled
    controlled.require(Path(controlled.__file__) == directory / "controlled.py")
    controlled.scope()
    import run as boot
    boot.check(Path(boot.__file__) == directory / "run.py")
    boot.preflight()
    sys.path.append(str(directory))
    sys.modules["boot"] = boot
else:
    import boot
from boot import check, read, save, sha, WORK
from controlled import authorize, RUN, scope
from wire import (MARK, MODEL, HOST, parse, encode, frame, final, intent, receive, write, remaining,
                  DuplicateKey, ForbiddenKey, unique)


VALUE_NAME = "DEEPSEEK_API_KEY"


def handle(value):
    # Win64 exposes unsigned pointer constants but audits signed Py_ssize_t.
    check(type(value) is int and -(1 << 63) <= value < (1 << 64))
    pointer = value % (1 << 64)
    check(pointer not in (0, (1 << 64) - 1))
    return pointer


class RegistryAudit:
    """One ordered open/result, return-value binding and QueryValueEx."""
    def __init__(self):
        self.stage = "open"

    def event(self, event, args):
        stage, self.stage = self.stage, "closed"
        check(type(args) is tuple)
        if stage == "open":
            check(event == "winreg.OpenKey" and len(args) == 3 and
                  handle(args[0]) == winreg.HKEY_CURRENT_USER and
                  type(args[1]) is str and args[1] == "Environment" and
                  type(args[2]) is int and args[2] == winreg.KEY_QUERY_VALUE)
            self.stage = "result"
        elif stage == "result":
            check(event == "winreg.OpenKey/result" and len(args) == 1)
            self.opened = handle(args[0])
            self.stage = "bind"
        else:
            check(stage == "query" and event == "winreg.QueryValue" and len(args) == 3 and
                  handle(args[0]) == self.opened and args[1] is None and
                  type(args[2]) is str and args[2] == VALUE_NAME)
            self.stage = "done"

    def bind(self, actual):
        stage, self.stage = self.stage, "closed"
        check(stage == "bind" and handle(actual) == self.opened)
        self.stage = "query"


def registry_event(live, audit, event, args):
    check(live is True and audit is not None)
    audit.event(event, args)


def isolate(live):
    def guard(event, args):
        if event.startswith(("subprocess.", "os.spawn", "os.exec", "os.startfile")) or event == "os.system":
            raise boot.Denied()
        if event.startswith("socket."):
            check(live and _auth is not None and event in ("socket.getaddrinfo", "socket.__new__", "socket.connect"))
            if event == "socket.getaddrinfo":
                check(args[:2] == (HOST, 443))
            if event == "socket.connect":
                check(args[1] == endpoint)
        if event.startswith("winreg."):
            registry_event(live, reading, event, args)
    sys.addaudithook(guard)


def tls_policy():
    import base64
    pins = parse(read(boot.DRIVER / "deps.json", boot.PINS))
    name = "certifi/cacert.pem"
    ca = read(boot.DEPS / name, base64.urlsafe_b64decode(pins[name]+"=").hex())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cadata=ca.decode("ascii"))
    check(ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED)
    check(ctx.cert_store_stats()["x509_ca"] > 0)
    return ctx


def connect(deadline, ctx, mark):
    global endpoint
    remaining(deadline)
    mark("dns")
    family, kind, proto, _, endpoint = socket.getaddrinfo(HOST, 443, socket.AF_INET,
                                                          socket.SOCK_STREAM, socket.IPPROTO_TCP)[0]
    check(endpoint[1] == 443)
    mark("connect")
    with socket.socket(family, kind, proto) as raw:
        raw.settimeout(remaining(deadline))
        raw.connect(endpoint)
        raw.settimeout(remaining(deadline))
        mark("tls")
        return ctx.wrap_socket(raw, server_hostname=HOST)


def validate_value(value, kind):
    check(type(kind) is int and kind == winreg.REG_SZ and type(value) is str and value != MARK)
    check(re.fullmatch(r"[a-zA-Z0-9._~-]{12,256}", value))


def prepare_auth(live, fault):
    global reading, _auth
    global armed
    check(_auth is None and (not live or (__name__ == "__main__" and armed and fault is None)))
    armed = False
    try:
        if live:
            reading = RegistryAudit()
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_QUERY_VALUE) as key:
                    reading.bind(int(key))
                    value, kind = winreg.QueryValueEx(key, VALUE_NAME)
                    check(reading.stage == "done")
            finally:
                reading = None
            validate_value(value, kind)
        else:
            if fault == "missing":
                raise FileNotFoundError()
            value = {"empty":"", "invalid":MARK+"\r\n"}.get(fault, MARK)
            check(re.fullmatch(r"[a-zA-Z0-9._~-]{12,256}", value))
        _auth = value.encode("ascii")
    except (OSError, boot.Denied):
        write(sys.stdout.buffer, dict(ok=False, stage="credential", turn=1))
        raise boot.Denied() from None


class Memory:
    def __init__(self, message, fault):
        self.message, self.fault, self.sent = message, fault, False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def settimeout(self, seconds):
        check(0 < seconds <= 30)

    def sendall(self, data):
        check(not self.sent and data == self.expected)
        self.sent = True
        if self.fault == "hang":
            time.sleep(10)
        if self.fault == "error":
            raise OSError()

    def makefile(self, mode):
        check(self.sent and mode == "rb")
        status = {"redirect":302, "rate":429}.get(self.fault, 200)
        msg = self.message
        if self.fault == "reasoning":
            msg = dict(msg, reasoning_content="invalid")
        body = encode(dict(id="offline", model=MODEL, object="chat.completion",
            choices=[dict(index=0, message=msg, finish_reason="tool_calls" if "tool_calls" in msg else "stop")],
            usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2)))
        return io.BytesIO(f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()+body)


class HTTPFailure(Exception):
    pass


class ActionFailure(boot.Denied):
    codes = ("blank", "invalid_json", "top_non_object", "duplicate_key", "forbidden_key", "other")


def check_action(content):
    def reject_constant(_):
        raise json.JSONDecodeError("invalid_json", "", 0)

    try:
        obj = json.loads(content, object_pairs_hook=unique, parse_constant=reject_constant)
    except DuplicateKey:
        code = "duplicate_key"
    except ForbiddenKey:
        code = "forbidden_key"
    except json.JSONDecodeError:
        code = "invalid_json" if content.strip() else "blank"
    except Exception:
        code = "other"
    else:
        if type(obj) is dict:
            return
        code = "top_non_object"
    raise ActionFailure(code)


def response(sock, deadline, auth, mark):
    mark("http")
    sock.settimeout(remaining(deadline))
    with http.client.HTTPResponse(sock, method="POST") as reply:
        reply.begin()
        check(type(reply.status) is int and 100 <= reply.status <= 599)
        mark("headers", reply.status)
        if reply.status != 200:
            raise HTTPFailure(reply.status)
        mark("envelope")
        check(reply.headers.get_content_type() == "application/json"
              and not reply.getheader("Content-Encoding") and not reply.getheader("Location"))
        data = reply.read(131073)
        check(len(data) <= 131072 and reply.length in (0, None) and auth not in data)
        mark("received")
        mark("structure")
        obj = parse(data)
    check(obj["model"] == MODEL and obj["object"] == "chat.completion" and
          len(obj["choices"]) == 1 and obj["choices"][0]["index"] == 0)
    item = obj["choices"][0]
    msg = item["message"]
    check(msg["role"] == "assistant" and set(msg) <= {"role","content","tool_calls"} and
          type(msg.get("content")) in (str, type(None)))
    calls = msg.get("tool_calls")
    if "tool_calls" in msg:
        mark("tool_count")
        check(type(calls) is list and len(calls) == 1)
        mark("finish_reason")
        check(item["finish_reason"] == "tool_calls")
        mark("tool_fields")
        call = calls[0]
        check(type(call) is dict)
        if "index" in call:
            check(type(call["index"]) is int and call["index"] == 0)
            call = call.copy()
            del call["index"]
        check(set(call) == {"id","type","function"} and call["type"] == "function"
              and type(call["id"]) is str and call["id"])
        fn = call["function"]
        check(type(fn) is dict and set(fn) == {"name","arguments"}
              and type(fn["name"]) is str and fn["name"])
        mark("tool_arguments")
        check(type(fn["arguments"]) is str and type(parse(fn["arguments"])) is dict)
        msg = dict(role="assistant", content="", tool_calls=[call])
    else:
        mark("finish_reason")
        check(item["finish_reason"] == "stop")
        mark("json_action")
        check_action(msg.get("content"))
    mark("usage")
    usage = {key:obj["usage"][key] for key in ("prompt_tokens","completion_tokens","total_tokens")}
    check(all(type(x) is int and x >= 0 for x in usage.values()) and usage["completion_tokens"] <= 1500)
    clean = dict(id="local", model=MODEL, object="chat.completion", usage=usage,
                 choices=[dict(index=0, message=msg, finish_reason=item["finish_reason"])])
    mark("sanitize")
    check(auth not in encode(clean))
    remaining(deadline)
    return clean


def transmit(run, n, packet, hello, live, manifest, ctx):
    trace = Trace(run, n)
    try:
        trace.mark("packet")
        _send(run, n, packet, hello, live, manifest, ctx, trace.mark)
    except BaseException as exc:
        trace.fail()
        if trace.stage == "json_action" and type(exc) is ActionFailure:
            code, = exc.args
            check(type(code) is str and code in ActionFailure.codes)
            save(run / f"{n}.json_failure.json", dict(turn=n, stage=trace.stage, category=code))
        raise boot.Denied() from None


class Trace:
    stages = ("packet", "credential", "frame", "dns", "connect", "tls", "write", "http",
              "headers", "envelope", "received", "structure", "tool_count", "finish_reason",
              "tool_fields", "tool_arguments", "json_action", "usage", "sanitize", "handoff")

    def __init__(self, run, n):
        check(type(n) is int and 1 <= n <= 8)
        self.run, self.n = run, n

    def mark(self, stage, status=None):
        check(type(stage) is str and stage in self.stages)
        record = dict(turn=self.n, stage=stage)
        if stage == "headers":
            check(type(status) is int and 100 <= status <= 599)
            record["http_status"] = status
        self.stage = stage
        save(self.run / f"{self.n}.{stage}.json", record)

    def fail(self):
        save(self.run / f"{self.n}.failed.json", dict(turn=self.n, stage=self.stage))


def _send(run, n, packet, hello, live, manifest, ctx, mark):
    check(type(n) is int and 1 <= n <= 8 and type(packet) is dict and
          set(packet) == {"turn", "deadline", "native", "sealed", "mock"} and
          type(packet["turn"]) is int and type(packet["native"]) is type(packet["sealed"]) is str)
    deadline = packet["deadline"]
    check(packet["turn"] == n <= 8 and deadline <= hello["end"] and (packet["mock"] is None) == live)
    remaining(deadline)
    payload = final(packet["native"].encode("ascii"), n)
    sealed = packet["sealed"].encode("ascii")
    check(sealed == frame(payload))
    pending = parse(read(run / f"{n}.intent.json"))
    check(type(pending["turn"]) is int and pending == intent(n, payload, deadline))
    if n > 1:
        previous = parse(read(run / f"{n-1}.done.json"))
        check(type(previous["turn"]) is int and previous["turn"] == n-1 and previous["status"] == "accepted")
    if live:
        check(authorize(hello["notice"]) == manifest and
              parse(read(run / "sender.lock")) == dict(scope=manifest, offline=False) and
              parse(read(run / "once.lock"))["notice"] == hello["notice"])
    if n == 1:
        save(run / "sender-imports.json", boot.origins(boot.DEPS, {}, {}))
        remaining(deadline)
        mark("credential")
        prepare_auth(live, hello["fault"])
    mark("frame")
    auth = _auth
    check(auth is not None)
    actual = frame(payload, auth)
    check(actual == sealed.replace(b"Authorization: Bearer "+MARK.encode()+b"\r\n",
                                   b"Authorization: Bearer "+auth+b"\r\n", 1))
    remaining(deadline)
    save(run / f"{n}.sending.json", dict(turn=n, status="unknown", frame_sha256=sha(sealed)))
    remaining(deadline)
    with (connect(deadline, ctx, mark) if live else Memory(packet["mock"], hello["fault"])) as sock:
        if live:
            check(sock.server_hostname == HOST and sock.getpeercert() and sock.getpeername() == endpoint)
        else:
            sock.expected = sealed
        mark("write")
        sock.settimeout(remaining(deadline))
        sock.sendall(actual)
        save(run / f"{n}.sent.json", dict(turn=n, dispatch=int(live), status="sent_waiting"))
        try:
            clean = response(sock, deadline, auth, mark)
        except HTTPFailure as exc:
            write(sys.stdout.buffer, dict(ok=False, stage="http", turn=n, status=exc.args[0]))
            raise boot.Denied() from None
    save(run / f"{n}.receipt.json", dict(turn=n, dispatch=int(live), status="validated"))
    mark("handoff")
    write(sys.stdout.buffer, dict(ok=True, turn=n, reply=clean))


def main():
    hello = receive(sys.stdin.buffer)
    live = hello["mode"] == "live"
    global armed
    check(__name__ == "__main__" and not armed and _auth is None)
    isolate(live)
    manifest = scope()
    if live:
        check(hello["run"] == RUN.name and hello["fault"] is None and authorize(hello["notice"]) == manifest)
        run = RUN
        boot.parents(run)
        lock = parse(read(run / "once.lock"))
        check(lock["notice"] == hello["notice"] and lock["scope"] == manifest and lock["state"] == "consumed")
        check(parse(read(run / "started.lock")) == dict(state="no_replay", worker=os.getppid()))
        check(parse(read(run / "clock.json"))["start"] + 100 == hello["end"])
    else:
        check(hello["mode"] in boot.MODES and hello["notice"] is None and
              re.fullmatch(r"offline-[0-9]+(?:/negative/[a-z]+)?", hello["run"]))
        run = WORK / hello["run"]
        boot.parents(run)
    check(parse(read(run / "sequence.lock")) == dict(scope=manifest, local_synthetic=True, offline=not live))
    check(parse(read(run / "channel.lock")) ==
          dict(parent=os.getppid(), binding=sha(hello["nonce"].encode()), end=hello["end"]))
    check(0 < hello["end"]-time.monotonic() <= 100)
    save(run / "sender.lock", dict(scope=manifest, offline=not live))
    if live:
        boot.provenance()
        boot.dependencies()
        boot.read(boot.DOCKER, "4726a71db9216b18ca4b7608dfcd49b9ef403c2f1c15e6f576d4c4a2db2bac1e")
    ctx = tls_policy() if hello["mode"] != "unit" else None
    boot.origins(boot.DEPS, {}, {})
    if not live and hello["fault"] == "ready":
        save(run / "ready-hang.json", dict(waiting=True))
        time.sleep(10)
    armed = live
    write(sys.stdout.buffer, {"ready":True, "pinned_ca":ctx is not None})
    for n in range(1, 9):
        if not sys.stdin.buffer.peek(1):
            break
        transmit(run, n, receive(sys.stdin.buffer), hello, live, manifest, ctx)


reading = None
_auth = None
endpoint = None
armed = False
if __name__ == "__main__":
    try:
        main()
    except BaseException:
        sys.exit(1)
