"""Small, bounded trust boundaries for configuration and exported evidence."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import unicodedata


class Blocked(ValueError):
    """Only constant, public reason codes cross the process boundary."""


def require(ok, code="invalid_record"):
    if not ok:
        raise Blocked(code)


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate_field")
    return obj


def _invalid(_):
    raise Blocked("invalid_number")


def _finite(s):
    n = float(s)
    require(math.isfinite(n), "invalid_number")
    return n


def decode(data: bytes | str):
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    return json.loads(data, object_pairs_hook=_unique, parse_constant=_invalid, parse_float=_finite)


def encode(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, allow_nan=False,
                       sort_keys=True, separators=(",", ":")) + "\n").encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def same(a, b) -> bool:
    """JSON type identity matters, e.g. False, 0, null and 0.0 are distinct."""
    return encode(a) == encode(b)


def natural(value) -> bool:
    return type(value) is int and value >= 0


def plain(path: Path, *, directory=False) -> Path:
    """Do not follow links, Windows junctions, device paths or alternate streams."""
    require(not str(path).startswith(("//", "\\\\")) and ".." not in path.parts
            and all(":" not in s for s in path.parts[1:] if s)
            and (not path.parts or path.is_absolute() or ":" not in path.parts[0]),
            "unsafe_path")
    path = path.absolute()
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        require(not stat.S_ISLNK(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                "unsafe_path")
    if directory:
        require(stat.S_ISDIR(info.st_mode), "directory_required")
    else:
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "file_required")
    return path


def read(path: Path, maximum=2_000_000) -> bytes:
    path = plain(path)
    before = path.stat()
    require(before.st_size <= maximum, "record_too_large")
    with path.open("rb") as f:
        require(os.path.samestat(before, os.fstat(f.fileno())), "input_changed")
        raw = f.read(maximum + 1)
    require(len(raw) == before.st_size, "input_changed")
    return raw


def put(directory: Path, name: str, data: bytes):
    """Names are application constants. Never resume into an existing record."""
    plain(directory, directory=True)
    require(re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*", name), "unsafe_name")
    require(len(data) <= 2_000_000, "record_too_large")
    with (directory / name).open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


# Check values before clipping, including the strings inside A's JSON-in-JSON fields.
# Unsafe A reports are withheld in their entirety, never silently rewritten.
_RISK = re.compile(
    r"(?i)-----\s*(?:begin|end)\b|private[ _-]?key|"
    r"(?:password|passwd|api[ _-]?key|access[ _-]?token|client[ _-]?secret|"
    r"authorization|cookie|credential|secret|token)[\\\"' ]*\s*[:=]|"
    r"bearer\s+|basic\s+[A-Za-z0-9+/]{12,}={0,2}|"
    r"(?:gh[pousr]_|github_pat_|sk-[\w-]{6}|AKIA[A-Z0-9]{16}|ASIA[A-Z0-9]{16})|"
    r"eyJ[\w-]+\.[\w-]+\.[\w-]+|://[^/\s]+@|"
    r"traceback \(most recent call|(?<![a-z0-9])[a-z]:[\\/]|"
    r"(?:^|[\s\"'=(\x60])(?:\\\\|/(?:[\w.-]+/)+)|"
    r"\b(?:CORTENSOR_API_KEY|OPENAI_API_KEY)\b|"
    r"[\w.%+-]+@[\w.-]+\.[a-z]{2,}\b|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]"
)


def unsafe(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    try:
        normalized.encode()
    except UnicodeEncodeError:
        return True
    return bool(_RISK.search(normalized))


def public(value):
    if isinstance(value, str):
        require(not unsafe(value), "sensitive_content")
    elif isinstance(value, dict):
        for key, item in value.items():
            require(isinstance(key, str) and not unsafe(key)
                    and not unsafe(key + "="), "sensitive_field")
            public(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            public(item)


def excerpt(value, limit=512):
    if not isinstance(value, str) or unsafe(value):
        return "[redacted]"
    return value[:limit]


def object_id(value, length=32):
    return type(value) is str and bool(re.fullmatch(rf"[0-9a-f]{{{length}}}", value))


def image_id(value):
    return type(value) is str and value.startswith("sha256:") and object_id(value[7:], 64)


def safe_path(value):
    from agent.exploration import valid_path

    if not valid_path(value) or unsafe(value):
        return False
    parts = value.lower().split("/")
    return (not any(p == ".env" or p.startswith(".env.") or p in {
        ".aws", ".ssh", ".gnupg", ".git", ".venv", "__pycache__", "node_modules",
        "id_rsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
        "credentials", "credentials.json", "secrets.json", ".docker", ".kube",
    } or p.endswith((".env", ".key", ".pem", ".pfx", ".p12")) for p in parts))


def signals(text):
    """Literal observations only. A duration, case count or Issue is not an HTTP status."""
    return sorted(set(re.findall(
        r"(?i)(?<!\w)HTTP(?:/\d(?:\.\d)?)?\s*[:=]?\s+([1-5]\d\d)(?!\d)", text)))
