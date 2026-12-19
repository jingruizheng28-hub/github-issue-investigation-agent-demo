from boot import CSV
"""Local synthetic provenance only. Never resolve an origin, run git or execute a target on host."""
import time
import json
import re
import boot
from contextlib import contextmanager
from boot import check, TARGET, SAMPLE, NAMES, DOCKER, sha, oid, tree, read, exact
from environment import WorkspaceConfig, WorkspaceManager, CatalogManager, workspace
from environment.checkout import Checkout
from environment.exploration import RepositoryExploration, reader, scope
from environment.sandbox import docker
from environment.sandbox.model import Deadline
from agent.exploration import Source, RepositoryPage
from shared.contracts import IssueInfo, TestCatalogEntry, TestResult, ExecutionStatus, TestOutcome

# Internal-only parser tokens required by the unchanged Runtime and report validator.
if CSV:
    ALIAS = "local-synthetic-04/csv-local-only"
    REPO = "https://github.com/" + ALIAS
    QUESTION = REPO + "/issues/1"
    TEST = "adapter_csv"
    DESCRIPTION = "检查 decode 的CSV处理（普通字段、中间空字段、引号内逗号、双引号转义、组合字段），共 5 个用例"
    CATALOG = {TEST: DESCRIPTION}
    COUNTS = {TEST: 5}
else:
    ALIAS = "local-synthetic-04/pagination-local-only"
    REPO = "https://github.com/" + ALIAS
    QUESTION = REPO + "/issues/1"
    TEST = "pagination_repro"
    DESCRIPTION = "检查商品目录第一页和第二页的返回数据"
    CATALOG = {"adapter_pagination": "检查 fetch_page 的分页处理（基础分页、页码偏移、动态分页大小、末页边界、跨页一致性），共 5 个用例",
               TEST: DESCRIPTION}
    COUNTS = {"adapter_pagination": 5, TEST: 2}
IMAGES = frozenset("sha256:" + x for x in (
    "06677ba546b471b0f477eb5a50755ebc635c58bbb5dc0c04bcc715909633da50",
    "0b409d405a9e8bc74148c90212d8fc57ff43ae3108ca1c8a574c5076ea81b8ef",
    "f79ea67230cfcdb91582541e043fb0259ee1ede9ec45954fa54eeb6b13d9088d"))


class Issue:
    def __init__(self, text):
        title, body = text.split("\n", 1)
        self.item = IssueInfo(ALIAS, 1, title.removeprefix("# "), body, QUESTION)

    def fetch_issue(self, url, timeout):
        check(url == QUESTION and 0 < timeout <= 10)
        return self.item


def frozen_names(commit, files):
    check(type(commit) is str and commit == TARGET and type(files) is dict and len(files) == len(NAMES))
    check(all(type(k) is str and re.fullmatch(r"[A-Za-z0-9_]+[.]py", k)
              and type(v) is bytes for k, v in files.items()))
    names = tuple(sorted(files))
    check(names == NAMES)
    approved = boot.baseline()
    prefix = boot.PREFIX + "repo/"
    check(tuple(sorted(k[len(prefix):] for k in approved if k.startswith(prefix))) == names)
    ids = {k: oid("blob", files[k]) for k in names}
    check(oid("tree", tree(ids)) == SAMPLE)
    for k in names:
        check(approved[prefix+k] == sha(files[k]))
    return names


class IndexedRepository:
    def __init__(self, repo, task, files, facts):
        self.repo, self.task, self.files, self.facts = repo, task, files, facts
        self.identity = task.task_id, task.workspace.commit_id
        self.names = frozen_names(self.identity[1], files)

    def __getattr__(self, key):
        return getattr(self.repo, key)

    async def read_file(self, task_id, commit, *, path, **kwargs):
        check((task_id, commit) == self.identity == (self.task.task_id, self.task.workspace.commit_id))
        check(self.names == frozen_names(commit, self.files))
        if type(path) is not str or path not in self.names:
            self.facts.setdefault("faults", []).append(dict(turn=self.task.budget.model_calls,
                stage="before_read", category="unapproved_path"))
            raise boot.Denied()
        return await self.repo.read_file(task_id, commit, path=path, **kwargs)


@contextmanager
def source(files):
    class FromObjects(Checkout):
        @staticmethod
        def _origin(url):
            check(url == REPO)
            return "local-synthetic", "none"

        def prepare(self):
            check(self.row["requested_version"] == TARGET and tuple(files) == NAMES)
            ids = {k: oid("blob", v) for k, v in files.items()}
            check(oid("tree", tree(ids)) == SAMPLE)
            self.row = self.storage.begin_clone(self.row, min(1, self.deadline.remaining()))
            # PR6 checks a detached identity marker. No Git DB, config, index, refs or commands.
            (self.repo / ".git").mkdir()
            marker = (TARGET + "\n").encode()
            payload = {**files, ".git/HEAD": marker}
            for k, data in payload.items():
                with (self.repo / k).open("xb") as out:
                    out.write(data)
            exact(self.repo, {k: sha(v) for k, v in payload.items()})
            self.actual = self.expected = TARGET
            self.branch = "local-synthetic"
            keys = self._verify_files("".join(f"100644 blob {v}\t{k}\0" for k, v in ids.items()))
            self.storage.check(self.row, require_repo=True)
            self.sample()
            self.deadline.remaining()
            return keys

    check(workspace.Checkout is Checkout)
    workspace.Checkout = FromObjects
    try:
        yield
    finally:
        workspace.Checkout = Checkout


def lines(files, name, first, last):
    check(name in NAMES and type(first) is type(last) is int and 1 <= first <= last < first + 100)
    body = list(reader.visible_lines(files[name].decode("utf8")))
    check(last <= len(body))
    return reader._read(name, body, first, last)[0][3]


class FixturePorts:
    """Unit and SDK contract tests only. No discovery, container or worker claims."""
    def __init__(self, manager, files):
        self.manager, self.files = manager, files
        self.prepare_workspace = manager.prepare_workspace
        self.cleanup_workspace = manager.cleanup_workspace

    def build_test_catalog(self, task_id, issue):
        from environment.discovery.scan import prescan, sample_evidence
        snapshot = self.manager.manifest(task_id)
        check(snapshot.commit_id == TARGET)
        with self.manager.use_workspace(task_id) as repo:
            scan = prescan(repo, snapshot, issue, usable=self.manager._usable(task_id))
        check(scan.status == "completed" and scan.plan)
        if CSV:
            check(len(scan.adapters) == 1 and scan.adapters[0]["path"] == NAMES[0])
            hashes = {k:v["sha256"] for k,v in scan.structures.items()}
        else:
            hashes = sample_evidence(scan.structures)["files"]
        check(hashes == {k:sha(v) for k,v in self.files.items()})
        return [TestCatalogEntry(k, v, "adapter") for k, v in CATALOG.items()]

    def run_tests(self, task_id, test_id, timeout_seconds):
        check(self.manager.manifest(task_id).commit_id == TARGET and test_id == TEST and
              0 < timeout_seconds <= 15)
        return TestResult(task_id, TEST, TARGET, ExecutionStatus.COMPLETED, TestOutcome.FAILED,
                          1, 1, "Synthetic offline assertion", "", "", False, True, COUNTS[TEST])

    async def read_file(self, task_id, commit, *, path, start_line, end_line, timeout_seconds):
        snapshot, verified = self.manager._verified_trees[task_id]
        _, repo = scope.verify_workspace(self.manager, snapshot, verified, commit)
        check(path in NAMES and 0 < timeout_seconds <= 5)
        read(repo / path, sha(self.files[path]))
        text = lines(self.files, path, start_line, end_line)
        return RepositoryPage(task_id, commit, (Source(path, start_line, end_line, text),))

    async def list_repository_files(self, task_id, commit, *, path, limit, timeout_seconds):
        check(path is None and 3 <= limit <= 20 and 0 < timeout_seconds <= 5)
        check(self.manager.manifest(task_id).commit_id == commit == TARGET)
        return RepositoryPage(task_id, commit, tuple(Source(k) for k in NAMES))


def empty_slot():
    deadline = Deadline(time.monotonic() + 3, time.monotonic)
    check(docker._run(["ps", "-aq", "--filter", "name=^/" + docker.SLOT + "$"], deadline) == b"")


def services(mode, run, files, started):
    def left(_, reserve=0):
        return max(0, started + 120 - reserve - time.monotonic())
    manager = WorkspaceManager(WorkspaceConfig(data_dir=run / "data"),
                               usable_seconds=lambda t: left(t, 20), remaining_seconds=left)
    if mode not in ("docker", "live"):
        ports = FixturePorts(manager, files)
        return manager, ports, ports
    from phase2_runtime.resources import ApprovedEngine
    read(DOCKER, "4726a71db9216b18ca4b7608dfcd49b9ef403c2f1c15e6f576d4c4a2db2bac1e")
    docker._binary = lambda: str(DOCKER)
    empty_slot()
    engine = ApprovedEngine(manager.executions.engine, IMAGES)
    manager.executions.engine = engine
    sandbox, repo = RepositoryExploration._with_approved_sandbox(manager)
    check(engine.probed == IMAGES and not engine.probe_unknown)
    return manager, CatalogManager(manager, sandbox), repo


def released(manager, mode, facts):
    check(not manager.registry.current() and not list(manager.storage.root.iterdir())
          and not list(manager.storage.locks.iterdir()) and not manager._live)
    with manager.registry.transaction(timeout=0) as db:
        check(not db.execute("select 1 from pending_cleanup").fetchone())
        rows = db.execute("select * from sandbox_executions").fetchall()
        check(all(r["released_at"] and not r["create_pending"] and r["commit_id"] == TARGET
                  and r["image_id"] in IMAGES for r in rows))
        facts["released_executions"] = len(rows)
        facts["starts"] = sum(r["started"] == 1 for r in rows)
    if mode in ("docker", "live"):
        empty_slot()
    facts["cleanup"] = True
