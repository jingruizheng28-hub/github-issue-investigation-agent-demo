"""Pinned, standalone reader for isolated CPython. Never import a target module.

Only pure policy helpers are also used on the host (paths and Issue text).
Every open of a candidate blob and every parse happens in the reader process.
"""
import ast
import hashlib
import json
import math
import os
import re
import signal
import stat
import sys
import time
import unicodedata
from contextlib import ExitStack

VERSION = "explore-2"
FILES = 300
HITS = 64
SLICE = 4096
FILE_BYTES = 1 << 20
BATCH_BYTES = 4 << 20
FRAME = 1 << 20
READ_CHARS = 3400
EXCERPT = 360
SUFFIXES = (".py", ".pyi", ".md", ".rst", ".txt", ".toml", ".json", ".yaml",
            ".yml", ".ini", ".cfg")
SKIP = frozenset("""
.git .hg .svn .bzr .github-private .ssh .gnupg .aws .azure .config .docker .kube
venv env virtualenv environments .tox .nox site-packages __pypackages__ packages
node_modules bower_components vendor vendors vendored deps dependencies third_party
third-party extern external lib64 __pycache__ cache caches htmlcov coverage dist build
out output outputs log logs generated target artifacts wheels tmp temp .idea .vscode
evaluation evaluations acceptance benchmark benchmarks grading grader judge rubrics
oracle answers answer_key ground_truth evidence reference_answers gold goldens
private hidden_tests expected_results review reviews solutions scoring scorecards
""".split())
# Check each component, not just the final suffix. Excludes development
# answers, secret-bearing names, generated metadata and cache variants.
_DENY = re.compile(
    r"(?i)(?:^|[-_. ])(?:env|venv|pipenv|cache|credentials?|secrets?|"
    r"tokens?|private|passwords?|passwd|passwdfile|oauth2?|auth|service[-_. ]?accounts?|"
    r"cookies?(?:[-_. ]?(?:jar|store|export|data|backup))?|netrc|pypirc|pem|keys?|pfx|authdata|"
    r"p12|keystore|id_(?:rsa|dsa|ecdsa|ed25519)|authorized_keys|kubeconfig|"
    r"eval(?:uation)?s?|benchmarks?|acceptance|grading|rubrics?|gold(?:en)?s?|"
    r"reference[-_. ]?answers?|ground[-_. ]?truth|answers?|expected(?:[-_. ]?results?)?|"
    r"oracles?|solutions?|review|evidence|scores?|generated|coverage|lock)"
    r"(?:$|[-_. ])|验收|评测|判据|答案|私钥|凭证|基准|密钥|密码|令牌"
)
_FIELD = re.compile(
    r"(?i)password|passwd|passphrase|secret|token(?:\b|_)|api[_. -]?key|access[_. -]?key|"
    r"(?:private|client|account)[_. -]?key|authorization|credentials?|"
    r"(?:cookies?(?:[_. -]?(?:jar|value|header|string|data))?|\bauth(?:entication)?\b)"
    r"(?:\\?['\"]\s*+\]?)?\s*+[:=]|"
    r"(?:access|refresh|api|auth|session|oauth|github|id|client)[_. -]?token|"
    r"(?:session|connection)[_. -]?(?:id|key|string)|"
    r"\b(?:bearer|basic)\s+\S+|auth[_. -]?(?:key|token)|"
    r"(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)[\w-]+|AKIA[A-Z0-9]{16}|"
    r"eyJ[\w-]+\.[\w-]+\.[\w-]+|://[^/\s]*@|traceback|密钥|密码|令牌|私钥|凭证"
)
_MACHINE = re.compile(
    r"(?i)(?<![\w])[a-z]:[\\/]|\\\\|/(?:users|home|root|var|etc|private|tmp|"
    r"opt|mnt|usr|workspace|run|proc|sys|dev|app)/|file://"
)
_PEM = re.compile(r"-----\s*BEGIN ([A-Z0-9 -]{1,64})-----", re.I)
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{32,}")
_UNSAFE_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029"
                           r"\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
# NUL is forbidden both in text files and in literal queries. Keep it internal
# so adjacent public fields can still be searched, never across a hidden span.
_GAP = "\0"
# An escaped quote cannot start a new key. Without this guard a long string
# of escaped quotes with no terminator is scanned again at every quote.
_STRING = re.compile(r""" (?<!\\) (?:"(?:[^"\\\n]++|\\.)*+"|'(?:[^'\\\n]++|\\.)*+') """, re.X)
_SEPARATOR = re.compile(r"(\s*+)[:=]\s*+")
_END_VALUE = re.compile(r"\s*+(?:[,}\]]|\Z)")


def allowed(path, *, directory=False):
    if (type(path) is not str or not 1 <= len(path) <= 240
            or path != unicodedata.normalize("NFKC", path)):
        return False
    for part in path.casefold().split("/"):
        if (not re.fullmatch(r"[\w. -]+", part) or part.startswith(" ") or (part.startswith(".") and part != ".github")
                or part.endswith((" ", ".")) or part in SKIP or part.endswith(".egg-info")
                or re.fullmatch(r"(?:con|nul|prn|aux|com\d|lpt\d)(?:\..*)?", part)
                or _DENY.search(part) or _FIELD.search(part) or _OPAQUE.search(part)):
            return False
    return directory or part in ("dockerfile", "makefile") or part.endswith(SUFFIXES)


def _mask_members(text):
    """Mask a complete, delimited value before splitting into physical lines."""
    if '"' not in text and "'" not in text:
        return text
    decoder = json.JSONDecoder()
    parts, start = [], 0
    for key in _STRING.finditer(text):
        if key.start() < start:
            continue
        sep = _SEPARATOR.match(text, key.end())
        if sep is None:
            continue
        name = key[0][1:-1]
        if "\\" in name and key[0][0] == '"':
            try:
                name = decoder.decode(key[0])
            except ValueError:
                pass
        if not _FIELD.search(unicodedata.normalize("NFKC", name) + ":"):
            continue
        try:
            if text.startswith("'", sep.end()):
                literal = _STRING.match(text, sep.end())
                if literal is None:
                    raise ValueError
                end = literal.end()
            else:
                _, end = decoder.raw_decode(text, sep.end())
            if not _END_VALUE.match(text, end):
                raise ValueError
        except (ValueError, RecursionError, OverflowError):
            # Retain the block/indentation rules below for YAML and TOML.
            # A split separator or escaped key can be invisible to those
            # line rules. Without a verified end, withhold the remainder.
            if ("\n" not in sep[1] and "\\" not in key[0]
                    and not text.startswith(("[", "{"), sep.end())):
                continue
            # Stop after one malformed compound value. Do not parse each
            # nested prefix again or invent a line after a terminal newline.
            end = len(text) - int(text.endswith("\n"))
        pem = _PEM.search(text, key.start(), end)
        if pem:
            # A block ending inside an array cannot expose later elements.
            # An opener without a unique closer inside the field must not
            # disappear and expose a block body outside the field either.
            close = "-----END " + pem[1].upper() + "-----"
            if _PEM.search(text, pem.end(), end) or close not in text[pem.end():end].upper():
                end = len(text) - int(text.endswith("\n"))
        hidden = _GAP + ("\n" + _GAP) * text.count("\n", key.start(), end)
        parts.extend((text[start:key.start()], hidden))
        start = end
        if start >= len(text) - 1:
            break
    return "".join(parts) + text[start:] if parts else text


def visible_lines(text):
    """Preserve physical lines. A hidden line never becomes searchable text."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "\x01")
    lines = _mask_members(text).split("\n")
    if not lines[-1]:
        lines.pop()
    block = None
    uncertain = False
    indent = None
    pending_markup = False
    sensitive_section = False
    for line in lines:
        if uncertain:
            yield None
            continue
        norm = unicodedata.normalize("NFKC", line).replace(_GAP, " ")
        stripped = norm.lstrip()
        depth = len(norm) - len(stripped)
        if block:
            if block in norm.upper():
                block = None
            yield None
            continue
        pem = _PEM.search(norm)
        if pem:
            end = "-----END " + pem[1].upper() + "-----"
            if end not in norm[pem.end():].upper():
                block = end
            yield None
            continue
        header = re.fullmatch(r"\[{1,2}([^\[\]\n]+)\]{1,2}\s*(?:[#;].*)?", stripped)
        if header:
            section = header[1].replace('"', "").replace("'", "").strip()
            sensitive_section = bool(_DENY.search(section) or _FIELD.search(section + ":"))
        if sensitive_section:
            for quote in ('"""', "'" * 3):
                if norm.count(quote) % 2:
                    block = quote
                    break
            yield None
            continue
        # Match Markdown decoration without rewriting the visible source.
        plain = stripped.replace("*", "").replace(chr(96), "")
        plain = re.sub(r"(?<!\w)(_{1,3})([^\W_][\w. -]{0,48}?)([:=]?)\1(?!\w)", r"\2\3", plain)
        if (plain != stripped and _FIELD.search(plain)
                and re.search(r"[:=]\s*[|>][-+\d]*\s*(?:#.*)?$", plain)):
            indent = depth if indent is None else min(depth, indent)
            yield None
            continue
        if plain != stripped and _FIELD.search(plain) and re.search(r"[:=]\s*$", plain):
            pending_markup = True
            indent = depth if indent is None else min(depth, indent)
            yield None
            continue
        if pending_markup:
            if stripped:
                pending_markup = False
                if (_FIELD.search(norm) or re.fullmatch("(?i)basic|bearer", stripped.rstrip())
                        or stripped.endswith(chr(92)) or any(c in stripped for c in ("'", '"', "[", "{", "("))):
                    uncertain = True
            yield None
            continue
        if indent is not None:
            if not stripped or depth > indent:
                yield None
                continue
            indent = None
        if _GAP in line and not norm.strip(" \t{}[],"):
            yield None
            continue
        if (stripped.startswith("[") and "]" in stripped
                and (_FIELD.search(norm) or _DENY.search(stripped.strip("[] ")))):
            # Credential sections in INI/TOML have no guaranteed indentation.
            uncertain = True
            yield None
            continue
        if (re.fullmatch(r"(?i)basic|bearer", stripped.rstrip()) or _FIELD.search(norm)
                or (plain != stripped and _FIELD.search(plain))
                or _MACHINE.search(norm) or _UNSAFE_CHARS.search(norm)):
            # Fail closed on unterminated structured values. Never slice a
            # PEM, Python/TOML triple-quoted or YAML block before masking.
            for quote in ('"""', "'" * 3):
                if norm.count(quote) % 2:
                    block = quote
                    break
            else:
                if re.search(r"[:=]\s*[|>][-+\d]*\s*(?:#.*)?$", norm):
                    indent = depth
                elif (re.search(r"[:=]\s*+(?:[\[({]|\\)?\s*+(?:#.*)?$", norm)
                      or re.search(r"(?i)(?:\bbasic|\bbearer|password|passphrase|secret|"
                                   r"token|credentials?|api[_. -]?key)\s*#*\s*$", norm)
                      or norm.rstrip().endswith("\\")
                      or any(norm.count(a) > norm.count(b) for a, b in ("()", "[]", "{}"))
                      or any(norm.count(q) % 2 for q in ("'", '"'))):
                    # Unknown end (structured values, split strings, etc.).
                    # Do not guess a safe resumption point from a partial value.
                    uncertain = True
                elif ":" in norm or "=" in norm:
                    indent = depth
            yield None
        else:
            yield line


def clues(title, body):
    result = {}
    text = "\n".join(value[:limit] for value, limit in ((title, 512), (body, 8192))
                     if type(value) is str)
    for line in visible_lines(text):
        if not line:
            continue
        for word in re.findall(r"\b\w[\w.-]{1,63}\b", line.casefold()):
            if word in {"the", "and", "for", "with", "from", "this", "that",
                        "py", "in", "of", "on", "to", "is", "at", "it"}:
                continue
            if word.isdecimal() and not re.fullmatch(r"[1-5]\d\d", word):
                continue
            if not _OPAQUE.search(word) and not _DENY.search(word):
                result[word] = None
                if len(result) == 24:
                    break
        if len(result) == 24:
            break
    return tuple(result)


def path_score(path, terms):
    folder, _, name = path.casefold().rpartition("/")
    return sum(4 if term in name else 1 if term in folder else 0 for term in terms)


class IntegrityError(Exception):
    pass


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class BatchLimit(Exception):
    pass


def _load(path, expected, remaining):
    """Open relative to held no-follow directories. Recheck the complete chain."""
    if not allowed(path) or not re.fullmatch("[0-9a-f]{40}", expected):
        raise IntegrityError
    with ExitStack() as stack:
        parent = None
        links = []
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        components = ["/workspace", *path.split("/")]
        for i, part in enumerate(components):
            before = os.stat(part, dir_fd=parent, follow_symlinks=False)
            last = i == len(components) - 1
            if (not before.st_ino or (i and before.st_dev != device)
                    or (last and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1))
                    or (not last and not stat.S_ISDIR(before.st_mode))):
                raise IntegrityError
            fd = os.open(part, flags if last else flags | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, fd)
            if _signature(os.fstat(fd)) != _signature(before):
                raise IntegrityError
            links.append((parent, part, fd, _signature(before)))
            parent, device = fd, before.st_dev
        if before.st_size > FILE_BYTES:
            return None
        if before.st_size > remaining:
            raise BatchLimit
        data = bytearray()
        while block := os.read(fd, 32768):
            data.extend(block)
            if len(data) > FILE_BYTES:
                raise IntegrityError
        for base, name, handle, initial in reversed(links):
            if (_signature(os.stat(name, dir_fd=base, follow_symlinks=False)) != initial
                    or _signature(os.fstat(handle)) != initial):
                raise IntegrityError
        digest = hashlib.sha1(f"blob {len(data)}\0".encode("ascii"), usedforsecurity=False)
        digest.update(data)
        if len(data) != before.st_size or digest.hexdigest() != expected:
            raise IntegrityError
        return data

def _definitions(path, lines, size):
    if not path.casefold().endswith((".py", ".pyi")) or size > 65536:
        return {}
    try:
        tree = ast.parse("\n".join(line if line and _GAP not in line else "" for line in lines))
        return {node.lineno: node.name for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    except (SyntaxError, RecursionError, ValueError, MemoryError, OverflowError):
        return {}


def _read(path, lines, first, last):
    parts, clipped, used = [], False, 0
    for line in lines[first - 1:last]:
        if line is None:
            line, clipped = "[redacted]", True
        elif _GAP in line:
            line, clipped = line.replace(_GAP, "[redacted]"), True
        space = READ_CHARS - used - bool(parts)
        if space < len(line):
            if space > 0:
                parts.append(line[:space])
            clipped = True
            break
        parts.append(line)
        used += len(line) + (len(parts) > 1)
    if not parts:
        return []
    return [[path, first, first + len(parts) - 1, "\n".join(parts), clipped, 0]]


def span_of(query):
    return len(re.findall(r"\r\n?|\n", query)) - int(query.endswith(("\n", "\r")))


def _search(rows, path, lines, first, query, terms, ast_size, endings=None):
    """Match original separators without inventing a physical line at EOF."""
    span = span_of(query)
    keyword = re.split(r"[\r\n]", query, 1)[0]
    terminal = query.endswith(("\n", "\r"))
    last = min(first - 1 + SLICE, len(lines))
    definitions = None
    for index in range(first - 1, last):
        line = lines[index]
        if line is None or keyword not in line or index + span >= len(lines):
            continue
        if span or terminal:
            parts = lines[index:index + span + 1]
            if None in parts or not line.endswith(keyword):
                continue
            offset = len(line) - len(keyword)
            line = "".join(part + (endings[k] if endings is not None and k < len(endings)
                                    else "\n" if endings is None and k + 1 < len(lines) else "")
                           for k, part in enumerate(parts, index))
            if not keyword and query.startswith("\n") and line.startswith("\r\n", offset):
                offset += 1
            if not line.startswith(query, offset):
                continue
            if terminal:
                line = line[:offset + len(query)]
            else:
                line = line.rstrip("\r\n")
        else:
            offset = line.find(query)
        if definitions is None:
            definitions = _definitions(path, lines, ast_size)
        name = definitions.get(index + 1, "")
        score = (8 if query in name else 4 if name else 0)
        score += 2 if query in path else 0
        folded = line.casefold()
        score += min(3, sum(term in folded for term in terms))
        masked = _GAP in line
        if masked:
            offset += line.count(_GAP, 0, offset) * (len("[redacted]") - 1)
            line = line.replace(_GAP, "[redacted]")
        left = max(0, offset - 80)
        if len(line) <= EXCERPT:
            left = 0
        rows.append([path, index + 1, index + span + 1, line[left:left + EXCERPT],
                     masked or len(line) > EXCERPT, score])
        if len(rows) == HITS:
            last = index + 1
            break
    return last + 1 if last < len(lines) else 1


def _parallel_load(batch, sizes, stop):
    """Only for a whole group known to fit. Bind each read to its own byte allowance."""
    from concurrent.futures import ThreadPoolExecutor
    if (len(sizes) != len(batch) or any(type(n) is not int or not 0 <= n <= FILE_BYTES
                                        for n in sizes) or sum(sizes) > BATCH_BYTES):
        raise IntegrityError

    def check(item, size):
        if time.monotonic() >= stop:
            raise IntegrityError
        try:
            data = _load(*item, size)
        except BatchLimit:
            raise IntegrityError from None
        if data is None or len(data) != size:
            raise IntegrityError
        return data

    with ThreadPoolExecutor(max_workers=12) as pool:
        return list(pool.map(check, batch, sizes))


def scan(request, stop):
    mode = request["mode"]
    batch = request["files"]
    first = request["line"]
    if (mode not in ("list", "search", "read", "verify") or not 1 <= len(batch) <= FILES
            or first < 1 or (mode != "search" and first != 1)):
        raise IntegrityError
    if mode == "read" and (len(batch) != 1 or not 1 <= request["first"] <= request["last"]
                           <= 1_000_000 or request["last"] - request["first"] >= 100):
        raise IntegrityError
    if mode == "search":
        query = request["query"]
        terms = request["terms"]
        if (not 1 <= len(query) <= 160 or not query.strip() or "\x00" in query
                or span_of(query) >= 100 or len(terms) > 24):
            raise IntegrityError
    loaded = _parallel_load(batch, request["sizes"], stop) if "sizes" in request else None
    if mode == "verify":
        if loaded is None:
            raise IntegrityError
        return dict(rows=[], done=len(batch), line=1, gaps={}, binary=0, reason="end")
    rows, gaps = [], {}
    done = total = binary = parsed = 0
    reason = "end"
    for path, expected in batch:
        if done and time.monotonic() >= stop:
            reason = "time_slice"
            break
        try:
            data = loaded[done] if loaded is not None else _load(path, expected, BATCH_BYTES - total)
        except BatchLimit:
            reason = "byte_slice"
            break
        if data is not None:
            total += len(data)
        gap = None
        if data is None:
            gap = "file_limit"
        elif b"\0" in data:
            binary += 1
        else:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeError:
                gap = "encoding"
            else:
                if re.search(r"[\x01-\x08\x0e-\x1a\x1c-\x1f]", text):
                    binary += 1
                elif text.count("\n") + text.count("\r") - text.count("\r\n") > 131072:
                    gap = "line_limit"
                elif mode == "list":
                    rows.append([path, None, None, "", False, 0])
                else:
                    lines = list(visible_lines(text))
                    if mode == "read":
                        rows = _read(path, lines, request["first"], request["last"])
                        if not rows:
                            reason = "past_eof"
                    else:
                        parsed += len(data)
                        first = _search(rows, path, lines, first, query, terms,
                                        len(data) if parsed <= 524288 else FILE_BYTES,
                                        re.findall(r"\r\n?|\n", text))
                        if first > 1:
                            reason = "hit_slice" if len(rows) == HITS else "line_slice"
                            break
        if gap:
            gaps[gap] = gaps.get(gap, 0) + 1
        done += 1
        first = 1
        if mode == "search" and len(rows) == HITS:
            reason = "hit_slice"
            break
    return dict(rows=rows, done=done, line=first, gaps=gaps, binary=binary, reason=reason)


def _reply(message):
    frame = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(frame) >= FRAME:
        raise IntegrityError
    sys.stdout.buffer.write(frame + b"\n")
    sys.stdout.buffer.flush()


def main():
    if (not sys.flags.isolated or not sys.flags.no_site or os.getuid() != 65532
            or os.getcwd() != "/workspace" or "/workspace" in sys.path
            or not (os.statvfs("/workspace").f_flag & os.ST_RDONLY)):
        raise IntegrityError
    # Set an explicit handler even when the reader is PID 1 in its namespace.
    signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
    _reply(dict(ready=VERSION))
    while True:
        # An abandoned attachment has no reason to outlive one task.
        signal.setitimer(signal.ITIMER_REAL, 120)
        frame = sys.stdin.buffer.readline(FRAME)
        if not frame:
            return
        start = time.monotonic()
        if not frame.endswith(b"\n"):
            raise IntegrityError
        request = json.loads(frame)
        seconds = request["seconds"]
        if not math.isfinite(seconds) or not 0 < seconds <= 5:
            raise IntegrityError
        remaining = seconds - (time.monotonic() - start)
        if remaining <= 0:
            raise IntegrityError
        signal.setitimer(signal.ITIMER_REAL, remaining)
        result = scan(request, start + seconds * .80)
        _reply(dict(nonce=request["nonce"], result=result))
        del frame, request, result


if __name__ == "__main__":
    try:
        main()
    except (IntegrityError, OSError):
        _reply(dict(error="INTEGRITY"))
        raise SystemExit(2) from None
    except Exception:
        _reply(dict(error="READER_ERROR"))
        raise SystemExit(2) from None
