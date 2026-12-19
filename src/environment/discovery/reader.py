"""Isolated static I/O. Read only the supplied manifest subset, never import a checkout."""
import json
import os
import re
import stat
import sys
import warnings
from pathlib import Path

IMPORT_HINT = rb"(?m)^[ \t]*(?:from|import)\s+(numpy|scipy|pandas|flask|fastapi|pydantic|httpx|requests|yaml)\b"


def source_path(repo, relative):
    """Validate the same path and plain-file conditions for pre-scan and replay."""
    parts = relative.split("/")
    if any(not part or part in (".", "..") or "\\" in part or ":" in part for part in parts):
        raise ValueError("unsafe source")
    path = repo
    for index, part in enumerate(parts):
        path = path / part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("linked source")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
                raise ValueError("unsafe directory")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe file")
    return path, info


def declarations(name, raw):
    text = raw.decode("utf-8-sig")
    if name == "pyproject.toml":
        import tomllib
        meta = tomllib.loads(text)
        lines = meta.get("project", {}).get("dependencies", [])
        poetry = meta.get("tool", {}).get("poetry", {}).get("dependencies", {})
        lines = [*lines, *poetry.keys()]
    else:
        lines = text.splitlines()
    packages = []
    for line in lines:
        match = re.match(r"\s*([A-Za-z][\w.-]*)(?:\s|$|[<>=~!\[])", line, re.ASCII)
        if match and match[1].lower() != "python":
            packages.append(match[1])
    return packages


def emit(index, size, data):
    print(json.dumps([index, [size, data]], separators=(",", ":")), flush=True)


def read(request):
    repo = Path(request["repo"])
    parse = None
    used = 0
    for index, (kind, name) in enumerate(request["files"]):
        count = 0
        try:
            if kind == "hint" and used >= 65536:
                emit(index, 0, "HINT_LIMIT")
                break
            path, info = source_path(repo, name)
            size = info.st_size
            if kind == "ast":
                if size > request["single"]:
                    emit(index, 0, "FILE_LIMIT")
                    continue
                if size > request["total"] - used:
                    emit(index, 0, "TOTAL_LIMIT")
                    continue
            elif kind == "hint":
                size = min(4096, size, 65536 - used)
            elif size > 65536:
                emit(index, 0, "DEPENDENCY_LIMIT")
                continue
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if (not os.path.samestat(info, opened) or opened.st_nlink != 1
                        or opened.st_size != info.st_size):
                    raise ValueError("source changed while opening")
                raw = stream.read(size)
            count = len(raw)
            if kind != "declaration":
                used += count
            if count != size:
                raise ValueError
            if kind == "ast":
                # Preserve bytes charged even if parsing this file is interrupted.
                emit(index, count, "AST_TIMEOUT")
                # Import only after a verified read. Even if startup stalls,
                # the parent already has the byte charge, never a parsed fact.
                if parse is None:
                    sys.path.insert(0, str(Path(__file__).resolve().parent))
                    from structure import parse
                data = parse(raw)
            elif kind == "hint":
                data = [word.decode("ascii") for word in re.findall(IMPORT_HINT, raw)]
            else:
                data = declarations(name, raw)
        except (ValueError, TypeError, AttributeError, RecursionError, OSError):
            data = "DEPENDENCY_UNREADABLE" if kind == "declaration" else "SOURCE_UNSAFE"
        emit(index, count, data)


if __name__ == "__main__":
    warnings.simplefilter("ignore")
    read(json.load(sys.stdin.buffer))
    # The single request is complete. All sources were closed and each
    # record flushed. Skip interpreter teardown, not the parent's wait.
    os._exit(0)
