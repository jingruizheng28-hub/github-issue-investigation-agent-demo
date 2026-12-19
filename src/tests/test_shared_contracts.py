import unittest
from dataclasses import MISSING, fields, is_dataclass
from enum import Enum
from typing import Literal

import shared
from shared import (
    ExecutionStatus,
    IssueInfo,
    TaskRequest,
    TaskStatus,
    TestCatalogEntry,
    TestOutcome,
    TestResult,
    WorkspaceResult,
)


class SharedContractTests(unittest.TestCase):
    def test_dataclass_fields(self):
        expected = {
            TaskRequest: [
                ("task_id", str),
                ("repo_url", str),
                ("issue_url", str),
                ("requested_version", str | None),
            ],
            IssueInfo: [
                ("repository_full_name", str),
                ("issue_number", int),
                ("title", str),
                ("body", str),
                ("html_url", str),
            ],
            WorkspaceResult: [
                ("task_id", str),
                ("workspace_path", str),
                ("commit_id", str),
                ("resolved_default_branch", str),
                ("requested_version", str | None),
            ],
            TestCatalogEntry: [
                ("test_id", str),
                ("description", str),
                ("source", Literal["repository", "adapter"]),
            ],
            TestResult: [
                ("task_id", str),
                ("test_id", str),
                ("commit_id", str),
                ("execution_status", ExecutionStatus),
                ("test_outcome", TestOutcome),
                ("exit_code", int | None),
                ("duration_ms", int),
                ("summary", str),
                ("stdout", str),
                ("stderr", str),
                ("truncated", bool),
                ("started", bool | None),
                ("tests_run", int | None),
                ("rejection_reason", str | None),
            ],
        }
        for cls, schema in expected.items():
            with self.subTest(contract=cls.__name__):
                self.assertTrue(is_dataclass(cls))
                self.assertEqual([(f.name, f.type) for f in fields(cls)], schema)
                for field in fields(cls):
                    optional = field.name in {"requested_version", "rejection_reason"}
                    self.assertIs(field.default, None if optional else MISSING)
                    self.assertIs(field.default_factory, MISSING)

    def test_string_enums(self):
        expected = {
            ExecutionStatus: ["completed", "rejected", "timed_out", "error"],
            TestOutcome: ["passed", "failed", "inconclusive"],
            TaskStatus: [
                "created", "initializing", "ready", "running_test",
                "completed", "failed", "timed_out",
            ],
        }
        for cls, values in expected.items():
            with self.subTest(enum=cls.__name__):
                self.assertTrue(issubclass(cls, Enum))
                self.assertTrue(issubclass(cls, str))
                actual = {name: member.value for name, member in cls.__members__.items()}
                self.assertEqual(actual, {value.upper(): value for value in values})

    def test_request_and_workspace_defaults(self):
        repo = "https://github.com/example/project"
        request = TaskRequest("task-1", repo, f"{repo}/issues/1")
        workspace = WorkspaceResult(request.task_id, "/tmp/project", "a" * 40, "main")
        self.assertIsNone(request.requested_version)
        self.assertIsNone(workspace.requested_version)

    def test_empty_issue_body(self):
        issue = IssueInfo(
            "example/project", 1, "Example", "", "https://github.com/example/project/issues/1"
        )
        self.assertEqual(issue.body, "")

    def test_catalog_sources(self):
        for source in ("repository", "adapter"):
            entry = TestCatalogEntry("test-1", "Check parsing", source)
            self.assertEqual(entry.source, source)

    def test_required_nullable_exit_code(self):
        args = dict(
            task_id="task-1",
            test_id="test-1",
            commit_id="a" * 40,
            execution_status=ExecutionStatus.ERROR,
            test_outcome=TestOutcome.INCONCLUSIVE,
            duration_ms=0,
            summary="Runner unavailable",
            stdout="",
            stderr="",
            truncated=False,
            started=False,
            tests_run=0,
        )
        result = TestResult(exit_code=None, **args)
        self.assertIsNone(result.exit_code)
        self.assertIsNone(result.rejection_reason)
        with self.assertRaises(TypeError):
            TestResult(**args)

    def test_package_exports(self):
        exports = (
            TaskRequest, IssueInfo, WorkspaceResult, TestCatalogEntry,
            TestResult, ExecutionStatus, TestOutcome, TaskStatus,
        )
        self.assertCountEqual(shared.__all__, [cls.__name__ for cls in exports])
        for cls in exports:
            self.assertIs(cls, getattr(shared.contracts, cls.__name__))
