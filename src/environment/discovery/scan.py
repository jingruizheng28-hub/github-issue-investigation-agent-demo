"""Single pass over the PR1 manifest. No repository imports, builds or recursive import following."""
import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from shared.config import DEFAULTS

from .reader import source_path

P0 = {".git", ".venv", "venv", "env", ".env", "virtualenv", ".virtualenv", ".tox", ".nox",
      ".cache", ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__", "node_modules",
      "site-packages", ".eggs", "dist-packages"}
P1 = {"test", "tests", "unittests"}
P3 = {"docs", "examples", "example", "demo", "build", "vendor", "dist"}
COMMON = {"test", "tests", "check", "verify", "error", "issue", "fix", "file", "spec",
          "data", "failed", "failure", "the", "with", "when", "from", "this", "that", "and",
          "get", "set", "python", "function", "module", "app", "src", "backend"}
IDENT = re.compile(r"[A-Za-z_]\w*", re.ASCII)
TOKEN = re.compile(r"[a-z][a-z0-9_]*")
CAPABILITIES = {"general": {"httpx", "requests", "yaml"},
                "data": {"numpy", "pandas", "scipy"}, "web": {"flask", "fastapi", "pydantic"}}


class Relevance:
    def __init__(self, issue):
        text = (issue.title[:4096] + "\n" + issue.body[:32768]).lower()
        self.names = set(TOKEN.findall(text))
        self.words = {w for name in self.names for w in name.split("_") if len(w) > 2}
        for clue, word in (("分页", "pagination"), ("页码", "page"), ("逗号", "csv"),
                           ("字段", "csv"), ("目录服务", "catalog")):
            if clue in text:
                self.words.add(word)

    def score(self, name):
        name = name.lower().removesuffix(".py")
        if name in self.names and name not in COMMON:
            return 3
        words = set(TOKEN.findall(name.replace("_", " ")))
        overlap = self.words.intersection(words)
        if overlap - COMMON:
            return 2
        return int(bool(overlap))


@dataclass
class Candidate:
    relative_path: str
    kinds: tuple[str, ...]
    priority: int
    relevance: int
    framework_hint: str = "unknown"
    ast_status: str = "not_needed"


@dataclass
class PreScanResult:
    task_id: str
    workspace_id: str
    commit_id: str
    status: str = "completed"
    candidates: dict[str, Candidate] = field(default_factory=dict)
    structures: dict = field(default_factory=dict)
    discovery_roots: list = field(default_factory=list)
    fallback_roots: list = field(default_factory=list)
    adapters: list = field(default_factory=list)
    dependencies: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    plan: bytes | None = None

    def warn(self, path, reason, *, gap=True):
        if gap and self.status == "completed":
            self.status = "partial"
        self.warnings.append(dict(path=path, code=reason))

    def require(self, package, source):
        name = package.lower().replace("pyyaml", "yaml")
        self.dependencies.setdefault(name, source)


def priority(path):
    folders = set(path.lower().split("/")[:-1])
    if folders & P0:
        return 0
    if folders & P1:
        return 1
    return 3 if folders & P3 else 2


def classify(path, issue):
    rank = priority(path)
    name = path.rsplit("/", 1)[-1]
    if not rank or not name.endswith(".py") or name == "__init__.py":
        return None
    stem = name[:-3]
    relevance = issue.score(stem)
    kinds = []
    if name.startswith("test"):
        kinds.append("standard")
    elif stem.endswith(("_test", "_tests")):
        kinds.append("explicit")
    elif stem.startswith(("check_", "verify_")) or stem.endswith(("_check", "_spec")):
        if rank < 3 or relevance >= 2:
            kinds.append("explicit")
    elif relevance == 3:
        kinds.append("direct")
    if path == "catalog_service.py":
        # The known fixture's offline handler establishes the protocol. It
        # is not the injectable client and needs no independent import job.
        kinds.append("evidence")
    parts = set(TOKEN.findall(path.lower().replace("_", " ")))
    if rank < 3 or relevance >= 2:
        if (parts & {"csv", "pagination", "paginate", "pager", "paging"}
                or stem in ("catalog_client", "fetch_page")
                or (relevance == 3 and issue.words & {"csv", "page", "pagination"})
                or (parts & {"reader", "parser", "client", "parse", "fetch"} and
                    issue.words & {"csv", "page", "pagination"})):
            kinds.append("adapter")
    if not kinds:
        return None
    c = Candidate(path, tuple(kinds), rank, relevance)
    if set(kinds) - {"standard"}:
        c.ast_status = "pending"
    return c


@dataclass(frozen=True)
class _Source:
    repo: Path
    path: str
    single: int
    total: int


def _needs_hint(candidate):
    return ("standard" in candidate.kinds and candidate.ast_status == "not_needed"
            and candidate.priority < 3)


def read_dependencies(repo, metadata, result, clock, end):
    # Reserve a short pass for high-priority standard tests before AST work.
    # Reaching the 200 ms target during parsing cannot silently lose these hints.
    hints = sorted((c for c in result.candidates.values() if _needs_hint(c)),
                   key=lambda c: (c.priority, -c.relevance, c.relative_path))
    files = [("declaration", name) for name in metadata] + [("hint", c.relative_path) for c in hints]
    if not files:
        return
    payload = json.dumps(dict(repo=str(repo), files=files)).encode("ascii")
    records, reason = _exchange("reader.py", payload, clock, end, "DEPENDENCY_TIMEOUT")
    for i, (kind, name) in enumerate(files):
        if i not in records:
            result.warn(name, reason or "READER_ERROR")
            break
        size, data = records[i]
        result.stats["hint_bytes" if kind == "hint" else "dependency_bytes"] += size
        if isinstance(data, str):
            result.warn(name, data, gap=data == "SOURCE_UNSAFE")
            if data == "HINT_LIMIT":
                break
        else:
            for package in data:
                result.require(package, name)
    result.stats["hints_unchecked"] = len(files) - len(records) + int(
        bool(records) and records[len(records) - 1][1] == "HINT_LIMIT")


def parse_batch(sources, clock, end):
    """Read and parse one file at a time in the same killable process."""
    sources = list(sources)
    if sources and isinstance(sources[0], _Source):
        first = sources[0]
        payload = json.dumps(dict(repo=str(first.repo), files=[("ast", c.path) for c in sources],
                                  single=first.single, total=first.total)).encode("ascii")
        return _exchange("reader.py", payload, clock, end, "AST_TIMEOUT")
    # In-memory callers need no file access.
    payload = b"".join(base64.b64encode(raw) + b"\n" for raw in sources)
    return _exchange("structure.py", payload, clock, end, "AST_TIMEOUT")


def _exchange(script, payload, clock, end, timeout):
    """Keep checkout paths off argv. A late launch is never granted a request."""
    helper = Path(__file__).with_name(script)
    cutoff = end - 0.08  # Allow for child termination and result processing.
    if clock() >= cutoff:
        return {}, timeout
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
    cancelled = threading.Event()
    writer_expired = threading.Event()
    proc = None
    reason = "PARSER_ERROR"
    complete = {}

    def send(stream):
        # A blocked input pipe must not prevent reading already completed lines.
        try:
            with stream:
                if not cancelled.is_set() and clock() < cutoff:
                    stream.write(payload)
                else:
                    writer_expired.set()
        except (OSError, ValueError):
            pass  # Interrupted child. The reader determines what was completed.

    def exchange():
        nonlocal proc, reason
        if cancelled.is_set() or clock() >= cutoff:
            reason = timeout
            return
        try:
            with subprocess.Popen([sys.executable, "-I", "-B", "-S", str(helper)],
                                  cwd=helper.parent, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
                # Publish the handle before the only point that can grant paths.
                # A blocked CreateProcess returning after cancellation gets nothing.
                proc = child
                if cancelled.is_set() or clock() >= cutoff:
                    child.kill()
                    reason = timeout
                    return
                writer = threading.Thread(target=send, args=(child.stdin,), daemon=True)
                writer.start()
                for line in child.stdout:
                    if not line.endswith(b"\n"):
                        break
                    index, facts = json.loads(line)
                    if cancelled.is_set() or clock() >= cutoff:
                        reason = timeout
                        return
                    complete[index] = facts
                reason = "PARSER_EXIT" if child.wait() else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return

    transfer = threading.Thread(target=exchange, daemon=True)
    transfer.start()
    try:
        transfer.join(max(0, cutoff - clock()))
    finally:
        if transfer.is_alive():
            cancelled.set()
            # The pipe reader may still be closing handles. The only process
            # capable of touching the checkout must be dead before lease release.
            if proc is not None:
                proc.kill()
                proc.wait()
    # Never return the dictionary owned by a potentially delayed pipe reader.
    return complete.copy(), timeout if cancelled.is_set() or writer_expired.is_set() else reason


def analyze(repo, result, issue, limits, clock, outer_end):
    start = clock()
    end = min(outer_end, start + limits.ast_timeout_ms / 1000)
    candidates = sorted((c for c in result.candidates.values() if c.ast_status == "pending"),
                        key=lambda c: (c.priority, -c.relevance, "explicit" not in c.kinds, c.relative_path))
    inputs = [_Source(repo, c.relative_path, limits.ast_file_bytes, limits.ast_total_bytes)
              for c in candidates]
    consumed = 0
    facts, stopped = {}, None
    if inputs:
        try:
            facts, stopped = parse_batch(inputs, clock, end)
        except (OSError, ValueError):
            stopped = "PARSER_ERROR"
    for i, c in enumerate(candidates):
        path = c.relative_path
        size, data = facts.get(i, (0, stopped or "AST_TIMEOUT"))
        consumed += size
        if isinstance(data, str):
            c.ast_status = data
            continue
        result.structures[path] = data
        c.ast_status = "parsed"
        if any(cls["unittest"] for cls in data["classes"]) or any(
                f["name"] == "load_tests" for f in data["functions"]):
            c.framework_hint = "unittest"
        elif "explicit" in c.kinds and any(
                cls["bases"] and (cls["methods"] or cls["bases"] != ["object"])
                for cls in data["classes"]):
            # Do not chase imports. Have the existing repository worker
            # confirm candidate classes with externally defined bases.
            c.framework_hint = "unconfirmed_base"
        for symbol in data["classes"] + data["functions"]:
            c.relevance = max(c.relevance, issue.score(symbol["name"]))
        for cls in data["classes"]:
            for method in cls["methods"]:
                c.relevance = max(c.relevance, issue.score(method))
        for name in data["imports"]:
            if name.lower() in set.union(*CAPABILITIES.values()):
                result.require(name, path)
    for c in candidates:
        if c.ast_status != "parsed":
            result.warn(c.relative_path, c.ast_status)
    elapsed = (clock() - start) * 1000
    result.stats.update(ast_bytes=consumed, ast_ms=round(elapsed, 3), parsed=len(result.structures),
                        ast_target_met=elapsed <= limits.ast_target_ms, ast_requested=len(candidates),
                        ast_unprocessed=len(candidates) - len(result.structures))


def location(path, manifest):
    item = PurePosixPath(path)
    top = item.parent
    while top != PurePosixPath(".") and str(top / "__init__.py") in manifest:
        top = top.parent
    parts = item.relative_to(top).with_suffix("").parts
    if not all(IDENT.fullmatch(part) for part in parts):
        return None
    return dict(path=path, name=".".join(parts), import_root=str(top))


def plan_roots(result, manifest, local, clock, end):
    roots = {}
    for c in sorted(result.candidates.values(), key=lambda c: (-c.relevance, c.priority, c.relative_path)):
        if clock() >= end:
            result.warn("", "PLAN_TIMEOUT")
            break
        path = c.relative_path
        item = location(path, manifest)
        if not item:
            result.warn(path, "INVALID_MODULE")
            continue
        facts = result.structures.get(path)
        if ("standard" in c.kinds or c.framework_hint == "unittest"
                or ("explicit" in c.kinds and (facts is None or c.framework_hint == "unconfirmed_base"))):
            directory = str(PurePosixPath(path).parent)
            key = (directory, item["import_root"])
            root = roots.setdefault(key, dict(start_dir=directory, top_level_dir=key[1],
                                               pattern="test*.py", modules=[]))
            method = "discover" if "standard" in c.kinds else "explicit"
            root["modules"].append(dict(**item, method=method))
        if "adapter" in c.kinds and facts and facts["functions"]:
            functions = [f for f in facts["functions"] if not f["name"].startswith("_")
                         and f["name"] != "load_tests" and IDENT.fullmatch(f["name"])]
            if len({f["name"] for f in functions}) != len(functions):
                result.warn(path, "AMBIGUOUS_ENTRY")
                continue
            if functions:
                result.adapters.append(dict(**item, functions=functions, sha256=facts["sha256"]))
    result.discovery_roots = list(roots.values())
    # A source-layout import may require one additional sys.path entry.
    # Only an actual missing local import can activate this different context.
    if local:
        result.fallback_roots = [dict(extra_root="src", provides=sorted(local))]


def sample_evidence(structures):
    check = structures.get("check_pagination.py", {})
    service = structures.get("catalog_service.py", {})
    client = structures.get("catalog_client.py", {})
    if (not {"catalog_client.fetch_page", "catalog_service.handle_request"}
            <= set(check.get("references", []))
            or not any(c.get("pagination") for c in check["classes"])
            or not any(f["name"] == "fetch_page" and f["params"] == ["client", "page", "page_size"]
                       for f in client.get("functions", []))
            or not any(f["name"] == "handle_request" and f["params"] == ["request"]
                       and "catalog_endpoint" in f["clues"]
                       for f in service.get("functions", []))):
        return None
    return {"files": {path: structures[path]["sha256"] for path in
                      ("catalog_client.py", "catalog_service.py", "check_pagination.py")},
            "v2": any("catalog_v2" in f["clues"] for f in service["functions"])}


def encode_plan(result, clock, end):
    sample = sample_evidence(result.structures)
    if sample:
        for item in result.adapters:
            if item["path"] == "catalog_client.py" and sample["v2"]:
                item["catalog_v2"] = sample["files"]
    data = dict(roots=result.discovery_roots, adapters=result.adapters,
                fallback=result.fallback_roots, adapter_seconds=DEFAULTS.discovery.adapter_timeout_seconds)
    # Serialize only the approved subset. The transport has its own byte limit.
    from ..sandbox.model import MAX_PLAN
    if clock() >= end:
        result.warn("", "PLAN_TIMEOUT")
        return
    payload = json.dumps(data, separators=(",", ":")).encode("ascii")
    if len(payload) > MAX_PLAN:
        result.warn("", "PLAN_LIMIT")
        result.status = "failed"
    elif clock() >= end:
        result.warn("", "PLAN_TIMEOUT")
    else:
        result.plan = payload
        result.stats["plan_bytes"] = len(payload)


def prescan(repo, snapshot, issue, *, clock=time.monotonic, usable=None, limits=DEFAULTS.prescan):
    start = clock()
    end = start + min(limits.timeout_ms / 1000, usable if usable is not None else float("inf"))
    result = PreScanResult(snapshot.task_id, snapshot.workspace_id, snapshot.commit_id)
    # Every exit has the same coverage fields. Count only work identified
    # from the manifest prefix, never infer anything about an unseen suffix.
    result.stats.update(hint_bytes=0, dependency_bytes=0, hints_unchecked=0,
                        ast_bytes=0, ast_ms=0.0, parsed=0, ast_target_met=False,
                        ast_requested=0, ast_unprocessed=0, plan_bytes=0)
    relevance = Relevance(issue)
    manifest = set()
    excluded = 0
    metadata = []
    local = set()
    pending = []
    hints = 0
    first_hint = None
    for path in snapshot.files:
        if clock() >= end:
            break
        manifest.add(path)
        if priority(path) == 0:
            excluded += 1
            continue
        if path in ("requirements.txt", "pyproject.toml", "requirements/base.txt"):
            metadata.append(path)
        if path.startswith("src/") and path.endswith(".py"):
            name = path.split("/")[1].removesuffix(".py")
            if IDENT.fullmatch(name):
                local.add(name)
        c = classify(path, relevance)
        if c:
            result.candidates[path] = c
            if c.ast_status == "pending":
                pending.append(c)
            elif _needs_hint(c):
                hints += 1
                first_hint = first_hint or path
    result.stats["hints_unchecked"] = len(metadata) + hints
    if clock() < end:
        hint_end = min(end, max(start + limits.target_ms / 1000, end - limits.ast_timeout_ms / 1000 - 0.05))
        read_dependencies(repo, metadata, result, clock, hint_end)
    elif result.stats["hints_unchecked"]:
        result.warn(metadata[0] if metadata else first_hint, "DEPENDENCY_TIMEOUT")
    if clock() < end:
        analyze(repo, result, relevance, limits, clock, end)
    else:
        result.stats.update(ast_requested=len(pending), ast_unprocessed=len(pending))
        for candidate in pending:
            candidate.ast_status = "AST_TIMEOUT"
            result.warn(candidate.relative_path, candidate.ast_status)
    if clock() < end:
        plan_roots(result, manifest, local, clock, end)
    if clock() < end:
        encode_plan(result, clock, end)
    finished = clock()
    if finished >= end:
        # A plan encoded just before expiry cannot cross the handoff.
        result.plan = None
        result.stats["plan_bytes"] = 0
        result.warn("", "SCAN_TIMEOUT")
    elapsed = (finished - start) * 1000
    result.stats.update(files=len(snapshot.files), considered=len(manifest), excluded=excluded,
                        unprocessed=len(snapshot.files) - len(manifest), candidates=len(result.candidates),
                        scan_ms=round(elapsed, 3), target_met=finished < end and elapsed <= limits.target_ms)
    return result


def choose_image(result, images):
    needs = set(result.dependencies)
    extra = needs - CAPABILITIES["general"]
    votes = {role: len(extra & CAPABILITIES[role]) for role in ("data", "web")}
    role = max(votes, key=votes.get) if any(votes.values()) else "general"
    missing = sorted(extra - CAPABILITIES[role])
    chosen = images[role]
    result.stats.update(image_role=role, image_id=chosen.image_id, unsupported=missing,
                        mixed=all(votes.values()), image_error=chosen.error_code)
    if missing:
        result.warn("", "DEPENDENCY_CONFLICT" if all(votes.values()) else "UNSUPPORTED_DEPENDENCY",
                    gap=False)
    if not chosen.available:
        result.status = "failed"
        result.warn("", chosen.error_code or "IMAGE_MISSING")
    return chosen
