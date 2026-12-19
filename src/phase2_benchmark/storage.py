"""Strict local inputs and create-only outputs. Never follow a path from evidence."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat


class Invalid(ValueError):
    """A stable, safe reason code. Do not include input values or OS messages."""


def require(ok, code):
    if not ok:
        raise Invalid(code)


def integer(value, minimum=0):
    return type(value) is int and minimum <= value < 2**63


def number(value):
    return type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value)


def fields(obj, required, code="missing_field", *, closed=False):
    require(type(obj) is dict and set(required) <= obj.keys()
            and (not closed or set(required) == obj.keys()), code)


def matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value, re.ASCII) is not None


def identifier(value):
    return matches(value, r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}") and safe(value)


def hexstr(value, length=64):
    return matches(value, "[0-9a-f]{%d}" % length)


# Defense in depth; the source must already be a sanitized PR7 export.
_PRIVATE = re.compile(
    r"(?i)-----BEGIN |(?:api[_ -]?key|access[_ -]?token|password|passwd|secret|"
    r"cookie|authorization|credential|bearer)\s*[\"']?\s*[:= ]\s*\S|"
    r"gh[pousr]_|github_pat_|sk-[\w-]{8}|AKIA[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"://[^\s/]+@|(?:(?<!\w)[a-z]:[\\/]|\\\\[^\\]|/(?:home|users|root|mnt|private|tmp|etc)/)|"
    r"traceback \(most recent|[\x00-\x08\x0b\x0c\x0e-\x1f\u202a-\u202e\u2066-\u2069]"
)


def safe(value, maximum=4096):
    return (type(value) is str and len(value) <= maximum and not _PRIVATE.search(value)
            and not any(0xd800 <= ord(ch) <= 0xdfff for ch in value))


def digest(data: bytes):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def fingerprint(obj):
    return digest(canonical(obj))


def same(left, right):
    # bool, int and float are distinct on the wire.
    return canonical(left) == canonical(right)


def _pairs(items):
    result = dict(items)
    require(len(items) == len(result), "duplicate_json_key")
    return result


def _validate(value, depth=0):
    require(depth <= 32, "nested_json")
    if type(value) is str:
        value.encode("utf-8")
    elif type(value) is float:
        require(math.isfinite(value), "non_finite")
    elif type(value) is dict:
        for key, item in value.items():
            key.encode("utf-8")
            _validate(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _validate(item, depth + 1)


def decode(data):
    try:
        obj = json.loads(data.decode("utf-8") if type(data) is bytes else data,
                         object_pairs_hook=_pairs)
        _validate(obj)
        return obj
    except Invalid:
        raise
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        raise Invalid("invalid_utf8_json") from None


def local(path: Path) -> Path:
    """Reject existing symlinks/junctions, Windows devices, UNC and data streams."""
    path = Path(path)
    require(not str(path).startswith(("//", "\\\\")) and ".." not in path.parts, "unsafe_path")
    path = path.absolute()
    for item in reversed((path, *path.parents)):
        require(":" not in item.name and not item.is_reserved()
                and not item.name.endswith((" ", ".")), "unsafe_path")
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        require(not stat.S_ISLNK(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ), "linked_path")
    return path


def separate(*paths):
    roots = [local(p).resolve() for p in paths]
    for i, a in enumerate(roots):
        for b in roots[:i]:
            require(not (a.is_relative_to(b) or b.is_relative_to(a)), "overlapping_roots")


def read(path, limit=1_048_576):
    try:
        path = local(path)
        info = path.stat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "not_private_file")
        require(info.st_size <= limit, "size_limit")
        with path.open("rb") as stream:
            current = os.fstat(stream.fileno())
            require(os.path.samestat(info, current), "changed_file")
            data = stream.read(limit + 1)
        require(len(data) == info.st_size and len(data) <= limit, "size_or_read_change")
        return data
    except FileNotFoundError:
        raise Invalid("missing_file") from None
    except OSError:
        raise Invalid("unreadable_file") from None


def load(path, limit=1_048_576):
    return decode(read(path, limit))


def new_directory(path):
    path = local(path)
    require(not path.exists(), "destination_exists")
    path.mkdir(parents=True, exist_ok=False)
    return path


def write(path, data):
    """Exclusive creation. An interrupted write remains visible and is never retried."""
    path = local(path)
    if type(data) is not str:
        data = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    with path.open("xb") as stream:
        stream.write(data.encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())
