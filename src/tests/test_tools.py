import unittest
from dataclasses import asdict, replace
from unittest.mock import AsyncMock, Mock, patch

from agent import TaskRuntime
from agent.context import InvestigationContext, encode
from agent.exploration import RepositoryPage, Source
from agent.model import ModelResponse, ModelToolCall, ToolDefinition
from agent.orchestrator import InvestigationResult
from agent.tools import Permission, Tool, ToolExecutor, ToolRegistry
from shared import ExecutionStatus, TaskStatus, TestCatalogEntry, TestOutcome, TestResult
from tests.fake_exploration import FakeRepositoryExplorationPort
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry = ToolRegistry()
        self.definition = ToolDefinition("lookup", "Lookup", {
            "type": "object", "additionalProperties": False,
            "properties": {"kind": {"type": "string", "enum": ["file"]}},
        })
        self.tool = Tool(self.definition, Permission.READ_ONLY, 3, AsyncMock())

    def test_export_is_independent(self):
        self.registry.register(self.tool)
        definitions = self.registry.definitions(frozenset(Permission))
        self.assertEqual(definitions, (self.definition,))
        definitions[0].input_schema.clear()
        self.assertEqual(self.registry.definitions(frozenset(Permission)), (self.definition,))

    def test_duplicate(self):
        self.registry.register(self.tool)
        with self.assertRaises(ValueError):
            self.registry.register(self.tool)

    def test_invalid_definition(self):
        for tool in (replace(self.tool, timeout=True), replace(self.tool, handler=None),
                     replace(self.tool, permission="read"), replace(self.tool, timeout=-1),
                     replace(self.tool, definition=replace(self.definition, name="bad name")),
                     replace(self.tool, definition=replace(self.definition, input_schema={}))):
            with self.subTest(tool=tool), self.assertRaises(ValueError):
                self.registry.register(tool)

    def test_enum(self):
        self.registry.register(self.tool)
        with self.assertRaises(ValueError):
            self.registry.validate(ModelToolCall("lookup", {"kind": "other"}),
                                   frozenset(Permission), 500)


class ToolFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Mock(return_value=0)
        self.env = FakeEnvironment([TestCatalogEntry("parse", "Parser tests", "repository")])
        self.runtime = TaskRuntime(self.env, FakeIssueClient(), clock=self.clock,
                                   task_id_factory=iter(("one", "two")).__next__)
        self.task = self.runtime.create_task(REPO, ISSUE, SHA)
        self.repo = FakeRepositoryExplorationPort()
        self.context = InvestigationContext(self.task)
        self.executor = self.bind()

    def bind(self, **options):
        return ToolExecutor(self.runtime, self.task, self.repo, self.context, **options)

    def proposal(self, name, **args):
        return InvestigationResult("one", SHA, ModelResponse("", (ModelToolCall(name, args),)))

    async def call(self, name, **args):
        return await self.executor.execute(self.proposal(name, **args))


class ToolTests(ToolFixture):
    def test_allowlist(self):
        names = [t.name for t in self.executor.definitions()]
        self.assertEqual(names, ["list_repository_files", "search_code", "read_file",
                                 "get_repository_metadata", "get_test_catalog"])
        self.assertEqual([t.name for t in self.bind(allow_tests=True).definitions()],
                         names + ["run_registered_test"])

    async def test_unknown_and_denied(self):
        for name in ("shell", "write_file", "run_tests"):
            self.assertEqual((await self.call(name)).error, "unknown_tool")
        self.assertEqual((await self.call("run_registered_test", test_id="parse")).error,
                         "authorization")
        self.assertEqual(len(self.env.calls), 2)
        self.assertFalse(self.task.test_results)

    async def test_invalid_arguments(self):
        for args in ({}, {"query": " "}, {"query": "x" * 161}, {"query": 5}, {"query": None},
                     {"query": set()}, {"query": "\ud800"}, {"query": "a", "task_id": "two"},
                     {"query": "a", "commit_id": SHA}, {"query": "a", "workspace_path": "src"},
                     *({"query": "a", "limit": n} for n in (True, 1.0, 0, 21, -1))):
            with self.subTest(args=args):
                self.assertEqual((await self.call("search_code", **args)).error, "validation")
        self.assertFalse(self.repo.calls)

    async def test_oversized_request(self):
        self.executor = self.bind(input_bytes=40)
        self.assertEqual((await self.call("search_code", query="x" * 40)).error, "validation")
        self.assertFalse(self.repo.calls)

    async def test_paths(self):
        for path in ("/etc/passwd", "../key", "a/../b", "D:/path", "C:x", r"\\host\share",
                     "a\0b", "%2e%2e/file", ".git/config", "a//b", "nul.txt", "x\udfff"):
            with self.subTest(path=path):
                result = await self.call("read_file", path=path, start_line=1, end_line=2)
                self.assertEqual(result.error, "validation")
        self.assertFalse(self.repo.calls)

    async def test_line_bounds(self):
        for start, end in ((0, 1), (-1, 2), (4, 2), (1, 101), (True, 2), (1, 1000001)):
            result = await self.call("read_file", path="README.md", start_line=start, end_line=end)
            self.assertEqual(result.error, "validation")
        self.assertFalse(self.repo.calls)

    async def test_cross_task_and_commit(self):
        proposal = self.proposal("search_code", query="parse")
        for bad in (replace(proposal, task_id="two"), replace(proposal, commit_id="b" * 40)):
            self.assertEqual((await self.executor.execute(bad)).error, "authorization")
        self.task.workspace.task_id = "two"
        self.assertEqual((await self.executor.execute(proposal)).error, "authorization")
        self.assertFalse(self.repo.calls)

    async def test_lifecycle_and_deadline(self):
        self.task.status = TaskStatus.FAILED
        self.assertEqual((await self.call("list_repository_files")).error, "lifecycle")
        self.task.status = TaskStatus.READY
        for now in (100, 120):
            self.clock.return_value = now
            self.assertEqual((await self.call("list_repository_files")).error, "deadline")
        self.assertIs(self.task.status, TaskStatus.TIMED_OUT)
        self.assertFalse(self.repo.calls)

    async def test_timeout(self):
        original = self.repo.search_code

        async def late(*args, **kwargs):
            self.clock.return_value = 100
            return await original(*args, **kwargs)

        self.clock.return_value = 98
        self.repo.search_code = late
        result = await self.call("search_code", query="parse")
        self.assertEqual(self.repo.calls, [("one", SHA, "search", "parse", 2)])
        self.assertEqual(result.error, "timeout")
        self.assertFalse(self.context.evidence)

    async def test_safe_errors(self):
        self.repo.error = OSError("secret /host/private")
        result = await self.call("search_code", query="sensitive")
        self.assertEqual(result.error, "environment")
        self.assertNotIn("secret", repr(result))
        self.assertNotIn("sensitive", repr(self.context.history))

    async def test_timeout_exception(self):
        self.repo.error = TimeoutError("internal provider path")
        result = await self.call("search_code", query="parse")
        self.assertEqual(result.error, "timeout")
        self.assertFalse(result.success)
        self.assertFalse(result.evidence_ids)

    async def test_sensitive_arguments(self):
        self.executor = self.bind(allow_tests=True)
        result = await self.call("run_registered_test", test_id="api_key=private")
        self.assertEqual(result.error, "validation")
        self.assertNotIn("private", str(self.context.history))
        self.assertFalse(self.task.test_results)

    async def test_wrong_source(self):
        for page in (RepositoryPage("two", SHA, ()), RepositoryPage("one", "b" * 40, ()),
                     RepositoryPage("one", SHA, (Source("../outside", 1, 1),))):
            self.repo.search_code = AsyncMock(return_value=page)
            self.assertEqual((await self.call("search_code", query="parse")).error, "environment")
        self.assertFalse(self.context.evidence)

    async def test_list_and_search(self):
        listing = await self.call("list_repository_files", path="src")
        self.assertEqual(listing.data[0]["path"], "src/parser.py")
        result = await self.call("search_code", query="parse", limit=1)
        self.assertTrue(result.truncated)
        self.assertEqual(result.data[0]["start_line"], 1)
        self.assertEqual(self.repo.calls, [("one", SHA, "list", "src", 5),
                                           ("one", SHA, "search", "parse", 5)])

    async def test_output_cap(self):
        self.repo.files["README.md"] = "x" * 9000
        self.executor = self.bind(output_chars=512)
        result = await self.call("read_file", path="README.md", start_line=1, end_line=1)
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(encode(asdict(result))), 512)
        self.assertEqual(result.data[0]["path"], "README.md")
        self.assertEqual(len(result.evidence_ids), 1)

    async def test_metadata_and_catalog(self):
        metadata = await self.call("get_repository_metadata")
        self.assertEqual(metadata.data[0]["commit"], SHA)
        self.assertNotIn("/tasks", str(metadata))
        catalog = await self.call("get_test_catalog")
        self.assertEqual(catalog.data[0]["description"], "Parser tests")
        self.assertNotIn("repository", str(catalog.data))

    async def test_summary_projection(self):
        from agent.context import ContextBuilder
        from agent.report import _test, ReportError
        self.executor = self.bind(allow_tests=True)
        self.env.run_result = TestResult("one","parse",SHA,ExecutionStatus.COMPLETED,
            TestOutcome.FAILED,1,5,"password=hidden_value\nHTTP 422 " + "x"*400,"raw","",False,True,1)
        r = await self.call("run_registered_test", test_id="parse")
        event = self.context.history[-1]
        citation = _test(self.task, event, r.data[0])
        self.assertTrue(r.truncated and citation.truncated)
        self.assertEqual(citation.summary, r.data[0]["text"])
        body = ContextBuilder().build(self.context).messages[-1].content
        self.assertIn("HTTP 422", body)
        self.assertIn("completed / failed", body)
        self.assertNotIn("hidden_value", body)
        with self.assertRaises(ReportError):
            _test(self.task, event, dict(r.data[0], text="altered"))

    async def test_registered_quota_and_outcomes(self):
        self.executor = self.bind(allow_tests=True)
        self.env.run_result = TestResult("one", "parse", SHA, ExecutionStatus.COMPLETED,
                                         TestOutcome.FAILED, 1, 5, "failure", "raw", "", False, True, 1)
        with patch.object(self.runtime, "run_registered_test",
                          wraps=self.runtime.run_registered_test) as run:
            for i in range(2):
                result = await self.call("run_registered_test", test_id="parse")
                self.assertEqual(result.summary, "completed / failed")
                self.assertNotIn("raw", repr(result))
                evidence = self.context.evidence[result.evidence_ids[0]]
                self.assertEqual(evidence.test_run_id, result.invocation_id)
                self.assertEqual(evidence.test_id, "parse")
            third = await self.call("run_registered_test", test_id="parse")
            self.assertEqual(third.summary, "rejected / inconclusive")
            self.assertEqual(run.call_count, 3)
        self.assertEqual(len(self.env.calls), 4)
        self.assertEqual(self.task.budget.consumed_test_runs, 2)
        self.assertEqual(self.task.budget.reserved_test_slots, 0)

    async def test_test_timeout_is_inconclusive(self):
        self.executor = self.bind(allow_tests=True)
        self.env.run_result = TestResult("one", "parse", SHA, ExecutionStatus.TIMED_OUT,
                                         TestOutcome.INCONCLUSIVE, None, 15000, "", "", "", False, True, 0)
        result = await self.call("run_registered_test", test_id="parse")
        self.assertEqual(result.summary, "timed_out / inconclusive")
        self.assertEqual(self.task.budget.consumed_test_runs, 1)
        self.assertIs(self.task.status, TaskStatus.READY)
