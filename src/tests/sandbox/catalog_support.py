"""Trusted fixtures and the internal lookup + RUN_TESTS driver. No A-side execution service."""
import sys
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import patch

from .support import SandboxCase, note, record
from environment.sandbox import Sandbox, check_images
from environment.discovery import groups, scan  # keep patch targets loaded outside the temporary imports

try:
    from environment.catalog import CatalogManager, EnvironmentOperationError
except ModuleNotFoundError as exc:
    if exc.name not in ("agent", "agent.ports", "shared.contracts"):
        raise
    with patch.dict(sys.modules, {
        "agent.ports": SimpleNamespace(EnvironmentOperationError=RuntimeError),
        "shared.contracts": SimpleNamespace(IssueInfo=SimpleNamespace, TestCatalogEntry=SimpleNamespace,
                                            WorkspaceResult=SimpleNamespace,
                                            # PR3 alone never constructs a PR4 result.
                                            TestResult=None, ExecutionStatus=None, TestOutcome=None),
    }):
        from environment.catalog import CatalogManager, EnvironmentOperationError


GOOD = """import unittest
class Original(unittest.TestCase):
    def test_visible(self):
        self.assertTrue(True)
"""


def issue(title="", body=""):
    return SimpleNamespace(title=title, body=body)


class CatalogCase(SandboxCase):
    @classmethod
    def setUpClass(cls):
        cls.images = check_images()
        note(images={k: asdict(v) for k, v in cls.images.items()})
        if not cls.images["general"].available:
            raise AssertionError(cls.images["general"])

    def setUp(self):
        super().setUp()
        # Probe once before the suite, reuse the same verified IDs for isolated tasks.
        with patch("environment.sandbox.service.check_images", return_value=self.images):
            self.sandbox = Sandbox(self.manager)
        self.catalog = CatalogManager(self.manager, self.sandbox)
        self.general = self.images["general"].image_id
        self.engine = self.manager.executions.engine

    def build(self, files, task="fixture", info=None):
        self.prepare(files, task)
        try:
            entries = self.catalog.build_test_catalog(task, info or issue())
            note(task=task, catalog=[vars(e) for e in entries])
            return {e.test_id: e for e in entries}
        finally:
            state = self.catalog._tasks.get(task)
            if state and state.scan:
                s = state.scan
                note(task=task, commit=s.commit_id, workspace=s.workspace_id, metrics=s.stats,
                     warnings=s.warnings, roots=s.discovery_roots, fallback=s.fallback_roots,
                     candidates=[asdict(c) for c in s.candidates.values()],
                     dependencies=s.dependencies, adapters=s.adapters)
            if state and state.result:
                record(state.result)
                self.assertEqual(len(vars(state.result)), 6)

    def discovered(self, task="fixture"):
        return self.catalog._tasks[task].result

    def replay(self, group_id, task="fixture", seconds=15):
        group = self.catalog.lookup(task, group_id)
        note(task=task, group=asdict(group))
        result = self.invoke(task=task, image_id=group.image_id, plan=group.plan, seconds=seconds)
        discovery = self.discovered(task)
        self.assertEqual(result.data.get("image_id"), discovery.data["image_id"])
        self.assertEqual(result.data["commit_id"], discovery.data["commit_id"])
        self.assertNotEqual(result.data["container_id"], discovery.data["container_id"])
        self.assertEqual(result.data["cleanup"], "released")
        self.assertTrue(self.execution(task)["released_at"])
        return result

    def counts(self, result, ran, failures=0, errors=0):
        self.assertEqual((result.status, result.started, result.exit_code),
                         ("completed", True, int(bool(failures or errors))), result)
        self.assertTrue(result.data["counts_complete"])
        self.assertEqual((result.data["ran"], result.data["failures"], result.data["errors"],
                          result.data["passed"]), (ran, failures, errors, ran - failures - errors))


CSV_CONTRACT = ("Parse one CSV line into a list of strings. Comma-separated. "
                "Preserve middle empty fields. Quoted commas. Escaped double quotes. "
                "Keep trailing empty fields. Preserve Unicode and leading zeroes.")
PAGING_CONTRACT = ("One-based pagination. GET /items. Query: page, limit. Ascending integer IDs. "
                   "Returns IDs. Short last page. Response JSON: ids array.")


def csv_source(n=5, *, name="parse_row", param="line", body=None):
    docs = CSV_CONTRACT.split(". ")
    count = {0: 1, 1: 2, 4: 5, 5: len(docs)}[n]
    if body is None:
        body = f"return next(csv.reader([{param}]))"
    return (f"import csv\ndef {name}({param}):\n"
            f"    \"\"\"{'. '.join(docs[:count])}\"\"\"\n    {body}\n")


def pagination_source(*, wrong=False):
    result = "return response.json()['ids']"
    if wrong:
        result = "return [3, 5, 6, 7] if page == 2 and page_size == 4 else response.json()['ids']"
    return (f'def fetch_page(client, page, page_size):\n    """{PAGING_CONTRACT}"""\n'
            '    response = client.get("/items", params={"page": page, "limit": page_size})\n'
            '    response.raise_for_status()\n'
            f'    {result}\n')


# Original public Issue text, independent of the repository mounted into the container.
PAGINATION_ISSUE = issue('升级目录服务后，客户端无法读取商品列表的第二页',
    """
升级到目录服务 v2 后，原有 Python 客户端读取商品列表的第二页时收到 HTTP 422。

## 复现条件

目录中有 10 件商品，ID 从 1 到 10，按升序排列。使用原有客户端请求第 2 页，每页 3 件。

| 预期结果 | 实际结果 |
| --- | --- |
| 返回商品 ID `[4, 5, 6]` | 请求返回 HTTP 422 |

请复现这一现象，定位导致请求失败的代码，并提供另一位开发者可以复查的源码位置和测试证据。
""")
