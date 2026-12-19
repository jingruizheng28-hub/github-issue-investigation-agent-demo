"""Bind the original checkout and validate worker receipts. No source I/O here."""
from collections import Counter
import os
import re

from agent.exploration import Source, valid_path

from ..checkout import file_stamp
from ..sandbox.model import Fault
from ..storage import _identity, _plain_file
from . import reader
from .progress import Cursor, Hit


def _identity_error():
    return Fault("INVALID_TASK", "Unverified workspace identity", rejected=True)


def verify_workspace(manager, snapshot, tree, commit):
    task = snapshot.task_id
    current = manager.manifest(task)
    proof = manager._verified_trees.get(task)
    if (current is not snapshot or not proof or proof[0] is not snapshot or proof[1] is not tree
            or current.commit_id != commit or not re.fullmatch("[a-f0-9]{40}", commit)):
        raise _identity_error()
    row = manager.registry.get(task, timeout=0)
    if (not row or row["workspace_id"] != snapshot.workspace_id or row["commit_id"] != commit
            or row["workspace_status"] != "ready" or row["retained_for_debug"]
            or row["preparation_status"] != "succeeded" or row["removal_started"]
            or row["removed"] or row["repo_removed"] or task not in manager._live):
        raise _identity_error()
    manager.storage.check_lock(row, manager._live[task])
    repo = manager.storage.check(row, require_repo=True)
    git = repo / ".git"
    head = git / "HEAD"
    # Checkout.prepare always detaches HEAD. Only compare that bounded Git
    # identity record on the host. .git is masked in both kinds of container.
    if (row["repo_identity"] != tree.directories[""]
            or _identity(git) != tree.directories[".git/"]
            or file_stamp(_plain_file(head)) != tree.head):
        raise _identity_error()
    with head.open("rb") as stream:
        if (file_stamp(os.fstat(stream.fileno())) != tree.head
                or stream.read(43) not in (commit.encode() + b"\n", commit.encode() + b"\r\n")):
            raise _identity_error()
    if (file_stamp(_plain_file(head)) != tree.head
            or _identity(git) != tree.directories[".git/"]):
        raise _identity_error()
    return row, repo


def verify_paths(repo, tree, paths, budget):
    seen = set()
    for index, name in enumerate(paths):
        if index % 16 == 0:
            budget.check()
        prefix = ""
        for part in name.split("/")[:-1]:
            prefix += part + "/"
            if prefix not in seen:
                if _identity(repo / prefix) != tree.directories.get(prefix):
                    raise Fault("INTEGRITY", "Directory identity changed")
                seen.add(prefix)
        stamp = file_stamp(_plain_file(repo / name))
        if not stamp[1] or stamp != tree.stamps.get(name):
            raise Fault("INTEGRITY", "File identity changed")


def candidates(snapshot, tree, terms, budget):
    paths = []
    if len(snapshot.files) != len(tree.blobs):
        raise _identity_error()
    for index, name in enumerate(snapshot.files):
        if index % 64 == 0:
            budget.check()
        if name not in tree.blobs:
            raise _identity_error()
        if reader.allowed(name) and valid_path(name):
            paths.append(name)
    paths.sort(key=lambda path: (-reader.path_score(path, terms), path))
    budget.check()
    return tuple(paths)


def _bad():
    return Fault("READER_PROTOCOL", "Invalid scan receipt")


def accept(data, mode, selection, value, terms, cursor):
    if (type(data) is not dict
            or set(data) != {"done", "rows", "gaps", "binary", "line", "reason"}):
        raise _bad()
    done, line, binary = data["done"], data["line"], data["binary"]
    rows, gaps, reason = data["rows"], data["gaps"], data["reason"]
    if (type(done) is not int or not 0 <= done <= len(selection)
            or type(line) is not int or not 1 <= line <= 1_000_000
            or (not done and line <= cursor.line)
            or (line > 1 and (mode != "search" or done == len(selection)))
            or type(binary) is not int or not 0 <= binary <= done
            or type(rows) is not list or len(rows) > (reader.FILES if mode == "list" else reader.HITS)
            or type(gaps) is not dict or set(gaps) - {"encoding", "file_limit", "line_limit"}
            or any(type(n) is not int or n <= 0 for n in gaps.values())
            or binary + sum(gaps.values()) > done
            or reason not in ("end", "time_slice", "byte_slice", "line_slice", "hit_slice", "past_eof")):
        raise _bad()
    if ((reason == "end" and (line != 1 or done != len(selection)))
            or (reason in ("time_slice", "byte_slice") and
                (line != 1 or not done or done >= len(selection)))
            or (reason == "line_slice" and (line == 1 or len(rows) >= reader.HITS))
            or (reason == "hit_slice" and (mode != "search" or len(rows) != reader.HITS))
            or (reason == "past_eof" and (mode != "read" or binary or gaps))
            or (mode == "search" and len(rows) == reader.HITS and reason not in ("hit_slice", "end"))
            or (line > 1 and line > (cursor.line if not done else 1) + reader.SLICE)
            or (mode == "read" and (done != 1 or reason not in ("past_eof", "end")))
            or (mode == "verify" and reason != "end")):
        raise _bad()
    checked = selection[:done + (line > 1)]
    permitted = set(checked)
    if mode == "verify":
        if rows or done != len(selection) or gaps or binary:
            raise _bad()
        return
    if mode == "list" and len(rows) + binary + sum(gaps.values()) != done:
        raise _bad()
    if mode == "read":
        if gaps:
            raise Fault("COVERAGE_GAP", "File cannot be read safely")
        if binary:
            raise Fault("ACCESS_DENIED", "File outside visible scope", rejected=True)
        if len(rows) != (reason != "past_eof"):
            raise _bad()
    hits = []
    seen = set()
    for row in rows:
        if type(row) is not list or len(row) != 6 or type(row[0]) is not str:
            raise _bad()
        path, first, last, text, clipped, score = row
        if (path not in permitted or type(text) is not str or type(clipped) is not bool
                or type(score) is not int or not 0 <= score <= 13
                or (first is not None and type(first) is not int) or (path, first) in seen):
            raise _bad()
        if mode == "list":
            if first is not None or last is not None or text or clipped or score:
                raise _bad()
        elif (type(first) is not int or type(last) is not int
              or not 1 <= first <= last <= 1_000_000 or last - first >= 100
              or (mode != "search" and text.count("\n") != last - first)):
            raise _bad()
        elif mode == "search":
            if (value not in text or last - first != reader.span_of(value)
                    or reader.span_of(text) != last - first
                    or text.endswith(("\n", "\r")) != value.endswith(("\n", "\r"))
                    or len(text) > reader.EXCERPT
                    or (path == selection[0] and first < cursor.line)
                    or (line > 1 and path == selection[done] and first >= line)):
                raise _bad()
        elif (first != value[1] or last > value[2] or len(text) > reader.READ_CHARS):
            raise _bad()
        seen.add((path, first))
        hit = Hit(Source(path, first, last, text), clipped)
        hits.append((-reader.path_score(path, terms), -score, path, first, hit))
    if mode == "search":
        matching = {path for path, _ in seen}.intersection(selection[:done])
        if len(matching) + binary + sum(gaps.values()) > done:
            raise _bad()
    hits.sort()
    combined = Counter(dict(cursor.gaps)) + Counter(gaps)
    return Cursor(cursor.scanned + done, line, tuple(h[-1] for h in hits),
                  tuple(sorted(combined.items())), cursor.binary + binary,
                  cursor.found or bool(hits), tuple(checked)), reason
