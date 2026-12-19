"""Local regression controls. Fixtures are bytes for static analysis, never host imports."""
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from environment.discovery import scan
from environment.discovery.events import validate_item
from environment.discovery.structure import extract
from environment.sandbox import DISCOVER, RUN_TESTS, ExecutionPlan, docker
from environment.sandbox.model import Binding, Deadline, Fault, validate
from environment.sandbox.protocol import Transcript
from sandbox_images.rules import CASES, PaginationSpec, eligibility

from .catalog_support import GOOD, csv_source, issue, pagination_source
from .support import note
from .test_discovery_contract import OPEN, OWNER, discovery_plan


def frame(item, tail=b"\n"):
    return b"F" + base64.b64encode(json.dumps(item).encode("ascii") + tail) + b"\n"


def completion():
    events = [OPEN]
    for index, branch in enumerate(("repository", "adapter"), 2):
        events.append(dict(seq=index, owner=OWNER, kind="branch_end", at_us=index, branch=branch, pending=0))
    events.append(dict(seq=4, owner=OWNER, kind="done", at_us=4))
    return events


def ready_report():
    report = Transcript(DISCOVER, deadline=3.6)
    report.arguments(discovery_plan([]), OWNER)
    report.consume(b"B\n", 0.1)
    for event in completion()[:3]:
        report.consume(frame(event), 1.1)
    return report


class ReceiptTests(unittest.TestCase):
    def test_R5_zero_exit_does_not_repair_missing_or_inconsistent_evidence(self):
        observed = {}
        for kind in ("missing", "half", "no_exit", "bad_exit", "out_of_order", "nonzero", "late_done", "late_exit"):
            report = ready_report()
            done = completion()[-1]
            with self.subTest(kind=kind), self.assertRaises((Fault, ValueError)) as error:
                if kind == "out_of_order":
                    done["seq"] += 1
                if kind != "missing":
                    report.consume(frame(done, b"" if kind == "half" else b"\n"), 3.61 if kind == "late_done" else 3.44)
                if kind != "no_exit":
                    block = {"bad_exit": b" +0", "nonzero": b"1"}.get(kind, b"0")
                    report.consume(b"X" + base64.b64encode(block) + b"\n", 3.61 if kind == "late_exit" else 3.45)
                report.verify()
            observed[kind] = getattr(error.exception, "code", "INVALID_REPORT")
            if kind.startswith("late"):
                self.assertEqual(observed[kind], "TIME_LIMIT")
            if kind == "out_of_order":
                self.assertTrue(report.events.invalid)
            if kind in ("missing", "half", "no_exit", "nonzero"):
                self.assertEqual(observed[kind], "RESULT_INCOMPLETE")
        note(controlled_receipts=observed, deadline_ms=3600)

    def test_R5_attachment_timestamp_precedes_slow_consumption(self):
        # Delay the consumer only after the reader enqueues the final X.
        now = [0.0]
        clock = lambda: now[0]
        complete = threading.Event()
        report = Transcript(DISCOVER, deadline=3.6)
        report.arguments(discovery_plan([]), OWNER)
        events = b"".join(json.dumps(e).encode() + b"\n" for e in completion())
        stream = io.BytesIO(b"R\nB\nF" + base64.b64encode(events) + b"\nXMA==\n")
        process = SimpleNamespace(stdout=stream, stdin=io.BytesIO(), poll=lambda: 0)
        original = docker._Receipts.put

        def put(receipts, line, **options):
            original(receipts, line, **options)
            if line.startswith(b"X"):
                complete.set()

        def on_start():
            self.assertTrue(complete.wait(2))
            now[0] = 3.625

        @contextmanager
        def fake(*_):
            now[0] = 3.453
            yield process

        report.on_start = on_start
        limit = Deadline(3.6, clock)
        with patch.object(docker, "_process", fake), patch.object(docker._Receipts, "put", put):
            docker.DockerEngine().start("a" * 64, report, limit, limit)
        report.verify()
        self.assertEqual((report.final_at, report.exited_at, report.exit_code), (3.453, 3.453, 0))
        self.assertGreater(now[0], limit.end)
        note(controlled=True, done=report.final_at, exit=report.exited_at, consumed=now[0], deadline=limit.end)

    def test_R1_missing_starts_and_unrelated_fixture_cannot_validate_a_group(self):
        plan = ExecutionPlan(("test_main",), "repo_001", relative_path="test_main.py",
                             selected_case_ids=("test_main.A.test_ok",), source_hash="1" * 64)
        for missed in ("no_event", "wrong_class", "different_id", "teardown"):
            report = Transcript(RUN_TESTS)
            report.arguments(plan, OWNER)
            report.consume(b"B\n", 0)
            report.consume(frame(dict(kind="loaded", discovered=1, load_issues=[], ids_truncated=False)), 0.1)
            ran = int(missed == "different_id")
            if ran:
                report.consume(frame(dict(kind="start_test", test="test_main.B.test_ok")), 0.2)
            if missed in ("wrong_class", "teardown"):
                fixture = "setUpClass (test_main.B)" if missed == "wrong_class" else "tearDownClass (test_main.A)"
                report.consume(frame(dict(kind="setup_blocked", fixture=fixture, category="fixtures_skipped")), 0.2)
            report.consume(frame(dict(kind="done", error=None, ran=ran, passed=ran, failures=0, errors=0,
                                      skipped=0, expected_failures=0, unexpected_successes=0,
                                      fixtures_skipped=int(missed in ("wrong_class", "teardown")))), 0.3)
            report.consume(b"XMA==\n", 0.31)
            with self.assertRaises(Fault) as error:
                report.verify()
            self.assertEqual(error.exception.code, "SCOPE_CHANGED")
            self.assertFalse(report.facts["scope_verified"])
            note(controlled=missed, reason=error.exception.code, facts=report.facts)


class EvidenceTests(unittest.TestCase):
    def test_R2_approved_shapes_only_and_no_implementation_based_selection(self):
        code = pagination_source()
        for raw in (code, code.replace('"limit": page_size', '"bad": page_size'),
                    code.split("    response =")[0] + "    raise RuntimeError\n"):
            target, = extract(raw.encode())["functions"]
            self.assertEqual(eligibility({}, target), ("pagination", list(CASES["pagination"]), None))
        shape = PaginationSpec("ids")
        binding = Binding("pagination", "pagination", "fetch_page",
                          (("client", "client"), ("page", "page"), ("size", "page_size")), shape,
                          definition_line=target["line"])
        plan = ExecutionPlan((), "adapter_pagination", execution_type="builtin_template", binding=binding,
                             relative_path="pagination.py", selected_case_ids=CASES["pagination"], source_hash="1" * 64)
        image = "sha256:" + "1" * 64
        self.assertEqual(validate("demo", RUN_TESTS, image, plan, 15), 15)
        bad = (None, PaginationSpec("body"), replace(shape, sort="desc"),
               replace(shape, origin="https://wrong.test/path"), replace(shape, origin="file:///tmp"))
        for spec in bad:
            with self.assertRaises(Fault):
                validate("demo", RUN_TESTS, image, replace(plan, binding=replace(binding, pagination=spec)), 15)
        note(rejected_specs=len(bad), implementations_with_same_selection=3, selection=plan.selected_case_ids)

    def test_R2_weaker_or_unrelated_evidence_cannot_commit_a_contract(self):
        weak = ("Don't preserve leading zeros.", "May preserve leading zeroes.", "可能保留前导零。")
        for clause in weak:
            source = csv_source().replace("Preserve Unicode and leading zeroes.", "Preserve Unicode. " + clause)
            target, = extract(source.encode())["functions"]
            self.assertEqual(eligibility({}, target), ("csv", list(CASES["csv"][:4]), None))
        path = pagination_source().replace("GET /items.", "GET /items/v2.")
        target, = extract(path.encode())["functions"]
        self.assertEqual(eligibility({}, target), ("pagination", [], "PAGE_CONVENTION_UNVERIFIED"))
        service = Path("cases/pagination/repo/catalog_service.py").read_bytes()
        actual, = extract(service)["functions"]
        self.assertIn("catalog_v2", actual["clues"])
        other = service.replace(b'json={"ids": items[', b'json={"meta": "ids", "results": items[')
        different, = extract(other)["functions"]
        self.assertNotIn("catalog_v2", different["clues"])
        note(weak_csv_promises=len(weak), rejected_path="/items/v2", catalog=actual["clues"],
             incompatible_catalog=different["clues"])

    def test_R2_discovery_may_not_add_unsupported_scenarios(self):
        code = csv_source().replace("Preserve Unicode and leading zeroes.", "Preserve Unicode. Strip leading zeroes.")
        target, = extract(code.encode())["functions"]
        job = dict(path="csv_reader.py", name="csv_reader", sha256="a" * 64)
        forged = dict(path=job["path"], function=target["name"], line=target["line"], status="ready",
                      stage="complete", template="csv", cases=list(CASES["csv"]), count=5, sha256=job["sha256"],
                      omitted={}, mapping={"text": "line"})
        with self.assertRaises(ValueError):
            validate_item(forged, job, "adapter", target)
        note(forged_mixed_rejected=True, clues=target["clues"])

    def test_R6_async_alias_and_indirect_bases_require_no_import_traversal(self):
        sources = {"async_test.py": "from unittest import IsolatedAsyncioTestCase as AsyncCase\n"
                   + GOOD.replace("unittest.TestCase", "AsyncCase").replace("def test_", "async def test_"),
                   "payments_tests.py": "from accounting import BaseCase\n" + GOOD.replace("unittest.TestCase", "BaseCase"),
                   "accounting.py": "raise AssertionError('not a candidate')\n",
                   "no_tests.py": "class NoTests(object): pass\n"}
        result = static_scan(self, sources)
        self.assertEqual(result.candidates["async_test.py"].framework_hint, "unittest")
        self.assertEqual(result.candidates["payments_tests.py"].framework_hint, "unconfirmed_base")
        self.assertNotIn("accounting.py", result.candidates)
        self.assertEqual(result.stats["parsed"], 3)
        self.assertEqual({m["path"] for r in result.discovery_roots for m in r["modules"]},
                         {"async_test.py", "payments_tests.py"})
        note(metrics=result.stats, roots=result.discovery_roots)


# Fault injection lives in the trusted test process and its isolated helper.
# No extra environment variables or hook options exist in the production reader.
DELAY_IO = r"""
import runpy, sys, time
from pathlib import Path
script, name, stage, seconds, trace = sys.argv[1:]
old_open, old_stat = Path.open, Path.lstat

def pause():
    Path(trace).write_text(stage)
    time.sleep(float(seconds))
    Path(trace).write_text("resumed")

def checked_stat(self, *args, **kwargs):
    if self.name == name and stage == "stat":
        pause()
    return old_stat(self, *args, **kwargs)

def delayed_open(self, *args, **kwargs):
    if self.name != name or args != ("rb",):
        return old_open(self, *args, **kwargs)
    if stage == "open":
        pause()
    stream = old_open(self, *args, **kwargs)
    read = stream.read
    def delayed_read(*inner):
        pause()
        return read(*inner)
    if stage == "read":
        stream.read = delayed_read
    return stream

Path.lstat = checked_stat
Path.open = delayed_open
runpy.run_path(script, run_name="__main__")
"""


def static_scan(test, sources, **kwargs):
    root = Path(test.enterContext(tempfile.TemporaryDirectory())).resolve()
    for name, content in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())
    snapshot = SimpleNamespace(task_id="scan", workspace_id="1" * 32, commit_id="2" * 40, files=tuple(sources))
    return scan.prescan(root, snapshot, issue(), **kwargs)


class ReaderTests(unittest.TestCase):
    def slow(self, files, name, stage, delay, usable=1.0):
        marker = Path(self.enterContext(tempfile.TemporaryDirectory())) / "observed"
        original = subprocess.Popen
        children = []

        def launch(args, **kwargs):
            self.assertEqual(args[1:4], ["-I", "-B", "-S"])
            self.assertNotIn(name, args)
            if args[-1].endswith("reader.py"):
                args = [sys.executable, "-I", "-B", "-S", "-c", DELAY_IO,
                        args[-1], name, stage, str(delay), str(marker)]
            child = original(args, **kwargs)
            children.append(child)
            return child

        with patch.object(scan.subprocess, "Popen", launch):
            result = static_scan(self, files, usable=usable, clock=time.perf_counter)
        self.assertTrue(marker.exists(), (name, stage, result.stats, result.warnings))
        self.assertEqual(marker.read_text(), stage)
        self.assertTrue(all(c.poll() is not None for c in children))
        self.assertTrue(any(c.returncode for c in children))
        self.assertLessEqual(result.stats["scan_ms"], usable * 1000)
        self.assertLessEqual(result.stats["ast_ms"], min(500, usable * 1000))
        self.assertEqual(result.status, "partial")
        note(slow=name, injected=stage, delay_ms=delay * 1000, budget_ms=usable * 1000, stats=result.stats,
             warnings=result.warnings, roots=result.discovery_roots, have_plan=result.plan is not None,
             stopped=[dict(pid=p.pid, exit=p.returncode) for p in children], resumed=False)
        return result

    def test_R4_original_650_and_1150_ms_reads_terminate(self):
        source = "import unittest\nclass Report(unittest.TestCase):\n    def test_ok(self): pass\n"
        source = source.replace("\n", "\r\n")
        self.assertEqual(len(source.encode()), 80)
        for delay in (0.65, 1.15):
            result = self.slow({"check_report.py": source}, "check_report.py", "read", delay)
            self.assertEqual(result.candidates["check_report.py"].ast_status, "AST_TIMEOUT")
            self.assertEqual(result.stats["ast_bytes"], 0)
            self.assertIsNotNone(result.plan)
            self.assertEqual(result.discovery_roots[0]["modules"][0]["method"], "explicit")

    def test_R4_unsafe_names_and_linked_files_are_not_read(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for bad in ("../check_bad.py", "tests//check.py", "a:b.py", "/abs.py", "tests\\check_bad.py"):
            with self.assertRaises(ValueError):
                scan.source_path(root, bad)
        path = root / "check_bad.py"
        path.write_text(GOOD, encoding="utf-8")
        os.link(path, root / "alias.py")
        snapshot = SimpleNamespace(task_id="links", workspace_id="1" * 32, commit_id="2" * 40,
                                   files=(path.name,))
        result = scan.prescan(root, snapshot, issue())
        self.assertEqual(result.candidates[path.name].ast_status, "SOURCE_UNSAFE")
        self.assertEqual(result.stats["ast_bytes"], 0)
        self.assertFalse(result.structures)
        note(rejected_names=5, hardlink="rejected", warnings=result.warnings, metrics=result.stats)

    def test_R4_slow_path_open_and_read_keep_prior_facts(self):
        for stage in ("stat", "open", "read"):
            result = self.slow({"check_a.py": GOOD, "check_b.py": GOOD}, "check_b.py", stage, 0.65)
            self.assertEqual(list(result.structures), ["check_a.py"])
            self.assertEqual(result.stats["ast_bytes"], len(GOOD.encode()))
            self.assertEqual(result.candidates["check_b.py"].ast_status, "AST_TIMEOUT")
            self.assertEqual(len(result.discovery_roots[0]["modules"]), 2)

    def test_R4_slow_metadata_and_standard_prefix_have_a_deadline(self):
        for name, stage in (("requirements.txt", "read"), ("pyproject.toml", "open"), ("test_api.py", "read")):
            text = "import flask\n" + GOOD if name.endswith(".py") else "flask\n"
            result = self.slow({name: text, "check_ok.py": GOOD}, name, stage, 1.15)
            self.assertIn(dict(path=name, code="DEPENDENCY_TIMEOUT"), result.warnings)
            self.assertNotIn("flask", result.dependencies)
            self.assertEqual(result.stats["hints_unchecked"], 1)
            self.assertEqual(result.candidates["check_ok.py"].ast_status, "parsed")
            self.assertIsNotNone(result.plan)

    def test_R4_completed_line_survives_delayed_reader_shutdown(self):
        # Hold the pipe reader after the first response. Even after the child
        # exits, the caller must get a frozen copy of the completed facts.
        original = subprocess.Popen
        release, held, done = threading.Event(), threading.Event(), threading.Event()
        children = []

        def launch(args, **kwargs):
            child = original(args, **kwargs)
            children.append(child)
            wait = child.wait

            def pause(*args, **kwargs):
                code = wait(*args, **kwargs)
                if threading.current_thread() is not threading.main_thread() and not held.is_set():
                    held.set()
                    release.wait(2)
                    done.set()
                return code

            child.wait = pause
            return child

        try:
            with patch.object(scan.subprocess, "Popen", launch):
                result = static_scan(self, {"check_first.py": GOOD}, clock=time.perf_counter)
            self.assertTrue(held.is_set())
            self.assertEqual(children[0].poll(), 0)
            self.assertEqual(list(result.structures), ["check_first.py"])
            self.assertLessEqual(result.stats["ast_ms"], 500)
            snapshot = result.plan, list(result.warnings), dict(result.structures)
        finally:
            release.set()
        self.assertTrue(done.wait(2))
        self.assertEqual((result.plan, result.warnings, result.structures), snapshot)
        note(held_after_exit=True, parsed=result.stats["parsed"], frozen=True, stats=result.stats)

    def test_R4_short_task_and_blocked_launch_do_not_grant_paths_after_release(self):
        with patch.object(scan.subprocess, "Popen", side_effect=AssertionError) as launch:
            tiny = static_scan(self, {"check_x.py": GOOD, "requirements.txt": "flask\n"}, usable=0.005)
            launch.assert_not_called()
        self.assertEqual(tiny.status, "partial")
        self.assertEqual(tiny.stats["parsed"], 0)
        self.slow({"check_x.py": GOOD}, "check_x.py", "read", 1.15, usable=0.39)

        release, stopped = threading.Event(), threading.Event()
        child = MagicMock()
        child.__enter__.return_value = child
        child.kill.side_effect = stopped.set

        def pending(args, **kwargs):
            self.assertNotIn("check_x.py", str(args))
            release.wait(2)
            return child

        try:
            with patch.object(scan.subprocess, "Popen", pending):
                result = static_scan(self, {"check_x.py": GOOD}, usable=0.2)
            snapshot = (result.plan, list(result.warnings), dict(result.structures))
        finally:
            release.set()
        self.assertTrue(stopped.wait(2))
        child.communicate.assert_not_called()
        child.stdin.write.assert_not_called()
        self.assertEqual((result.plan, result.warnings, result.structures), snapshot)
        note(tiny=tiny.stats, tiny_warnings=tiny.warnings, late=result.stats, late_launch_killed=True,
             bytes_granted=0, unchanged=True)
