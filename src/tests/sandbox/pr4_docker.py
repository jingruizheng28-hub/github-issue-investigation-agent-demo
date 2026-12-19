"""Explicit opt-in only. Real TaskRuntime + B + Linux sandbox, local Git and controlled Issue."""
import json
import logging
import time
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from agent import TaskRuntime, TaskInitializationError, TestResultValidationError
from agent.budget import BudgetConfig
from environment.catalog import CatalogManager
from environment.checkout import Checkout
from environment.sandbox import DISCOVER, RUN_TESTS, Sandbox, check_images
from shared import IssueInfo, TestResult

from .catalog_support import PAGINATION_ISSUE, csv_source, pagination_source
from .support import PAGINATION, SOURCES, URL, SandboxCase, git


def record(**facts):
    logging.getLogger("tests.pr4").info(json.dumps(facts, ensure_ascii=False))


class LocalIssue:
    def fetch_issue(self, issue_url, *, timeout):
        return IssueInfo(URL.split("github.com/")[1], 1, PAGINATION_ISSUE.title,
                         PAGINATION_ISSUE.body, issue_url)


class JointRun(SandboxCase):
    @classmethod
    def setUpClass(cls):
        cls.images = check_images()
        record(images={role: asdict(image) for role, image in cls.images.items()})
        if not all(image.available for image in cls.images.values()):
            raise AssertionError("Three verified images required")

    def setUp(self):
        super().setUp()
        with patch("environment.sandbox.service.check_images", return_value=self.images):
            self.sandbox = Sandbox(self.manager)
        self.catalog = CatalogManager(self.manager, self.sandbox)
        self.raw = []
        self.outputs = []
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "--template=", "-b", "develop")
        self.enterContext(patch.object(Checkout, "_origin", return_value=(self.source.as_uri(), "file")))
        self.budgets = {}
        self.enterContext(patch.object(self.sandbox, "execute", self.trace(self.sandbox.execute)))
        self.enterContext(patch.object(self.catalog, "run_tests", self.trace(self.catalog.run_tests)))

    def trace(self, original):
        def observe(*args):
            task = args[0]
            if len(args) == 3:
                budget = self.budgets[task]
                record(dispatch=args, reserved=budget.reserved_test_slots,
                       usable=budget.usable_seconds(), now=time.monotonic())
            result = original(*args)
            if isinstance(result, TestResult):
                self.outputs.append(result)
                record(result=asdict(result), chars=list(map(len, (result.summary, result.stdout, result.stderr))))
            else:
                self.raw.append(result)
                evidence = asdict(result)
                for channel in ("stdout", "stderr"):
                    log = evidence["output"][channel]
                    if len(log) > 4000:
                        evidence["output"][channel] = dict(chars=len(log), tail=log[-96:])
                record(sandbox=evidence)
            return result
        return observe

    def pin(self, files, label):
        for name, body in files.items():
            (self.source / name).write_bytes(body if type(body) is bytes else body.encode())
        git(self.source, "add", "--", *files)
        git(self.source, "commit", "-m", label)
        return git(self.source, "rev-parse", "HEAD")

    def start(self, key, sha, seconds=15):
        runtime = TaskRuntime(self.catalog, LocalIssue(), BudgetConfig(test_timeout_seconds=seconds),
                              task_id_factory=lambda: key)
        task = runtime.create_task(URL, URL + "/issues/1", sha)
        self.budgets[key] = task.budget
        self.assertEqual(task.status, "ready")
        self.assertEqual(task.workspace.commit_id, git(Path(task.workspace.workspace_path), "rev-parse", "HEAD"))
        self.assertEqual(task.workspace.commit_id, sha)
        self.assertEqual(task.budget.consumed_test_runs, 0)
        self.assertFalse(task.test_results)
        record(task=key, pin=sha, catalog=[asdict(entry) for entry in task.catalog],
               workspace=self.manager.manifest(key).workspace_id, provider="A11 no registration")
        self.addCleanup(self.close, task)
        return runtime, task

    def close(self, task):
        key = task.task_id
        self.catalog.cleanup_workspace(key)
        self.catalog.cleanup_workspace(key)
        self.assertNotIn(key, self.catalog._tasks)
        self.assertFalse(Path(task.workspace.workspace_path).exists())
        self.assertTrue(self.db.archived(key))
        self.assertIsNone(self.db.get(key))
        record(cleaned=key, archived=True, initiated_by="driver", retry=True)

    def run_group(self, runtime, task, name, outcome):
        group = self.catalog.lookup(task.task_id, name)
        discovery = self.catalog._tasks[task.task_id].result
        self.assertEqual(discovery.data["operation"], DISCOVER)
        record(group=asdict(group))
        before = task.budget.consumed_test_runs
        result = runtime.run_registered_test(task, name)
        self.assertIs(task.test_results[-1], result)
        self.assertIs(self.outputs[-1], result)
        self.assertIs(type(result), TestResult)
        self.assertEqual((result.task_id, result.test_id, result.commit_id),
                         (task.task_id, name, task.workspace.commit_id))
        self.assertEqual((result.execution_status, result.test_outcome), ("completed", outcome), result)
        self.assertTrue(result.started)
        self.assertLessEqual(len(result.summary + result.stdout + result.stderr), 4000)
        data = self.raw[-1].data
        self.assertEqual(data["operation"], RUN_TESTS)
        self.assertEqual(data["cleanup"], "released")
        self.assertTrue(data["scope_verified"])
        self.assertEqual(self.execution(task.task_id)["execution_id"], data["execution_id"])
        self.assertTrue(self.execution(task.task_id)["released_at"])
        for field in ("task_id", "workspace_id", "image_id", "commit_id"):
            self.assertEqual(data[field], discovery.data[field])
        for field in ("container_id", "execution_id"):
            self.assertNotEqual(data[field], discovery.data[field])
        self.assertEqual(task.budget.consumed_test_runs, before + 1)
        self.assertEqual(task.budget.reserved_test_slots, 0)
        self.assertEqual(task.status, "ready")
        record(saved=len(task.test_results), same_object=True, consumed=before+1, reserved=0,
               available=task.budget.available_test_slots, state=task.status)
        return result

    def test_E08_E09_E19_E20_E21(self):
        files = {n: (PAGINATION / n).read_bytes() for n in SOURCES}
        base = self.pin(files, "original")
        corrected = files["catalog_client.py"].replace(b'"page_size": page_size', b'"limit": page_size')
        fixed = self.pin({"catalog_client.py": corrected}, "correct")
        wrong = corrected.replace(b'return response.json()["ids"]',
                                  b'return [1, 2, 3] if page == 2 else response.json()["ids"]')
        other = self.pin({"catalog_client.py": wrong}, "wrong")
        self.assertEqual(len({base, fixed, other}), 3)
        a, one = self.start("original", base)
        b, two = self.start("correct", fixed)
        self.assertIs(a.run_registered_test(one, "unknown").started, False)
        self.assertFalse(self.outputs)
        name = "pagination_repro"
        self.assertEqual(self.catalog.lookup(one.task_id, name).source, "adapter")
        value = self.run_group(a, one, name, "failed")
        self.assertEqual((value.tests_run, value.exit_code), (2, 1))
        self.assertEqual(value.summary.count("HTTP 422"), 2)
        for word in ("test_first_page", "test_second_page", "page=2&page_size=3", "limit"):
            self.assertIn(word, value.summary)
        self.run_group(b, two, name, "passed")
        self.run_group(a, one, "adapter_pagination", "failed")
        self.assertIs(a.run_registered_test(one, name).started, False)
        self.assertEqual(len(self.outputs), 3)
        self.close(one)
        self.run_group(b, two, "adapter_pagination", "passed")
        c, three = self.start("wrong", other)
        value = self.run_group(c, three, name, "failed")
        self.assertIn("[1, 2, 3] != [4, 5, 6]", value.summary)
        self.assertIn("通过 1", value.summary)

    def test_E10_templates(self):
        partial = csv_source().replace(" Escaped double quotes. Keep trailing empty fields. Preserve Unicode and leading zeroes.", "")
        sha = self.pin({"csv_one.py": partial, "csv_two.py": csv_source(name="parse_line"),
                        "pagination.py": pagination_source()}, "adapters")
        a, task = self.start("adapters", sha)
        for name in ("adapter_csv_001", "adapter_csv_002"):
            value = self.run_group(a, task, name, "passed")
            if name.endswith("001"):
                self.assertEqual(value.tests_run, 3)
                self.assertNotIn("mixed", value.summary)
        b, other = self.start("paging", sha)
        self.assertEqual(self.run_group(b, other, "adapter_pagination", "passed").tests_run, 5)

    def test_E01_E02_no_tests(self):
        sha = self.pin({"helpers.py": "def helper(): return 1\n"}, "empty")
        _, task = self.start("empty", sha)
        self.assertEqual(task.catalog, [])
        self.assertTrue(Path(task.workspace.workspace_path).exists())
        bad = self.pin({"test_bad.py": "raise ImportError('controlled')\n"}, "broken")
        with self.assertRaises(TaskInitializationError) as exc:
            self.start("broken", bad)
        self.assertEqual(exc.exception.stage, "build_test_catalog")
        self.assertNotIn("broken", self.catalog._tasks)
        self.assertTrue(self.db.archived("broken"))

    def test_E15_E25_E26_legacy_A(self):
        for label, first, second, status, outcome in (
            ("timeout", "print('FAILED AssertionError')", "time.sleep(12)", "timed_out", "inconclusive"),
            ("failure_timeout", "self.fail('real difference')", "time.sleep(12)", "timed_out", "failed"),
            ("failure_exit", "self.fail('real difference')", "os._exit(7)", "error", "failed")):
            code = ("import os, unittest, time\nclass Sample(unittest.TestCase):\n"
                    f"    def test_a(self): {first}\n    def test_b(self): {second}\n")
            sha = self.pin({"test_sample.py": code}, label)
            a, task = self.start(label, sha, seconds=4)
            before = len(self.outputs)
            with self.assertRaises(TestResultValidationError):
                a.run_registered_test(task, "repo_001")
            self.assertEqual(len(self.outputs), before + 1)
            value = self.outputs[-1]
            self.assertEqual((value.execution_status, value.test_outcome, value.tests_run), (status, outcome, None))
            self.assertEqual((task.status, task.test_results), ("failed", []))
            self.assertEqual((task.budget.consumed_test_runs, task.budget.reserved_test_slots), (1, 0))
            self.assertEqual(self.raw[-1].data["cleanup"], "released")
            record(legacy_rejection=label, consumed=1, saved=0, reserved=0)

    def test_E11_E12_E13_E18(self):
        source = """import unittest,sys
class Mixed(unittest.TestCase):
    @unittest.skip("method skip")
    def test_a(self): pass
    def test_b(self):
        with self.subTest(i=0): pass
        with self.subTest(i=1): self.skipTest("partial")
    @unittest.expectedFailure
    def test_c(self): self.fail("known")
    def test_d(self): raise ValueError("bad value")
class Block(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise unittest.SkipTest("fixture")
    def test_x(self): pass
    def test_y(self): pass
"""
        many = "import unittest,sys\nclass Large(unittest.TestCase):\n"
        many += "".join(f"    def test_{i:03}(self): pass\n" for i in range(111))
        many += """    def test_111(self):
        for stream in (sys.stdout,sys.stderr):
            stream.write("x"*600000+"Authorization: Bearer synthetic-hidden\\n")
        self.fail("tail difference")
"""
        sha = self.pin({"test_mix.py": source, "test_large.py": many}, "mixed")
        a, task = self.start("mixed", sha)
        names = {self.catalog.lookup("mixed", e.test_id).plan.relative_path: e.test_id for e in task.catalog}
        mix = self.run_group(a, task, names["test_mix.py"], "inconclusive")
        self.assertEqual(mix.tests_run, 4)
        for word in ("异常 1", "未确认 2", "跳过 3", "expectedFailure", "初始化阻断", "部分跳过"):
            self.assertIn(word, mix.summary)
        tail = self.run_group(a, task, names["test_large.py"], "failed")
        self.assertEqual(tail.tests_run, 112)
        self.assertIn("test_111", tail.summary)
        self.assertIn("tail difference", tail.summary)
        self.assertNotIn("synthetic-hidden", tail.stdout + tail.stderr)
        self.assertTrue(tail.truncated)
