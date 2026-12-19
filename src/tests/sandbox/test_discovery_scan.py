"""Host-only static analysis and PR1 handoff checks. Do not import repository files."""
import tempfile
import tomllib
import unittest
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from environment.checkout import Checkout
from environment.diagnostics import Failure
from environment.discovery import scan
from environment.sandbox.images import Image, ROLES
from shared.config import DEFAULTS, _DEFAULTS, _parse

from .catalog_support import GOOD, EnvironmentOperationError, csv_source, issue
from .support import SandboxCase, WorkspaceManager, note


class ManifestChecks(SandboxCase):
    def test_D01_verification_cancel_failure_restart_and_identity(self):
        files = {"Tests/Sub/Exact_Name.py": GOOD, "Read me.txt": "only-one", "Nested/Title.CSV": "A,C"}
        self.prepare(files, "first")
        self.prepare({**files, "Read me.txt": "only-two"}, "second")
        with patch.object(Checkout, "_run", side_effect=AssertionError), patch(
                "os.scandir", side_effect=AssertionError):
            one = self.manager.manifest("first")
            two = self.manager.manifest("second")
            for state in (one, two):
                self.assertEqual(set(state.files), files.keys())
                self.assertEqual(len(state.files), len(set(state.files)))
                self.assertEqual(len(state.commit_id), 40)
                self.assertIs(self.manager.manifest(state.task_id), state)
            self.assertNotEqual(one.workspace_id, two.workspace_id)
            self.assertNotEqual(one.commit_id, two.commit_id)
        with patch.dict(self.manager._manifests, first=two):
            with self.assertRaises(EnvironmentOperationError):
                self.manager.manifest("first")
        with self.db.transaction() as db:
            schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table'").fetchall()
            self.assertFalse(any(word in row[0] for word in ("manifest", "binding", "catalog", "test_plan")
                                 for row in schema))
        with patch.object(Checkout, "_verify_status", side_effect=Failure("VERSION_ERROR", "injected")):
            with self.assertRaisesRegex(EnvironmentOperationError, "VERSION_ERROR"):
                self.prepare(files, "failed")
        original = Checkout._verify_status

        def cancel(checkout, output):
            original(checkout, output)
            with self.assertRaises(EnvironmentOperationError):
                self.manager.cleanup_workspace("cancelled")

        with patch.object(Checkout, "_verify_status", cancel):
            with self.assertRaisesRegex(EnvironmentOperationError, "cancelled"):
                self.prepare(files, "cancelled")
        self.assertEqual(set(self.manager._manifests), {"first", "second"})
        self.manager.cleanup_workspace("first")
        self.manager.cleanup_workspace("second")
        rebuilt = WorkspaceManager(self.config)
        self.assertFalse(rebuilt._manifests)
        with self.assertRaises(EnvironmentOperationError):
            rebuilt.manifest("first")
        note(snapshots=[asdict(one), asdict(two)], cancellation="ready before publication",
             failed="final status verification", manifest_reused=True, persisted=False, rebuilt_count=0)


class ScanChecks(unittest.TestCase):
    def scan(self, files, title="", **options):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name, raw in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw if type(raw) is bytes else raw.encode())
        input = SimpleNamespace(task_id="controlled", workspace_id="1" * 32, commit_id="2" * 40,
                                files=tuple(files))
        result = scan.prescan(repo, input, issue(title), **options)
        note(status=result.status, metrics=result.stats, warnings=result.warnings, dependencies=result.dependencies,
             candidates=[asdict(c) for c in result.candidates.values()], roots=result.discovery_roots)
        return result

    def test_D02_union_priority_nonstandard_and_no_import_following(self):
        files = {f"tests/test_{i}.py": GOOD for i in range(12)}
        files.update({f"tests/test_csv_{i}.py": GOOD for i in range(3)})
        files.update({"z/check_alpha.py": "import unrelated\n" + GOOD, "unrelated.py": GOOD,
                      "src/x_test.py": GOOD, "verify_beta.py": GOOD, "pkg/tests/test_main.py": GOOD,
                      "docs/feature_spec.py": GOOD, "docs/ignored.py": GOOD, "examples/verify_none.py": GOOD})
        files.update({f"src/csv_reader_{i}.py": csv_source() for i in range(5)})
        files.update({f"a/{folder}/tests/test_csv.py": GOOD for folder in
                      (".git", ".venv", ".cache", "__pycache__", "node_modules")})
        with patch.object(scan, "parse_batch", wraps=scan.parse_batch) as calls:
            result = self.scan(files, "feature_spec.py")
        self.assertEqual(calls.call_count, 1)
        candidates = list(result.candidates.values())
        self.assertEqual(sum(bool({"standard", "explicit"} & set(c.kinds)) for c in candidates), 20)
        self.assertEqual(sum("adapter" in c.kinds for c in candidates), 8)
        self.assertEqual(len(candidates), 25)
        self.assertEqual(result.stats["excluded"], 5)
        self.assertEqual(result.candidates["docs/feature_spec.py"].priority, 3)
        self.assertEqual(result.candidates["docs/feature_spec.py"].relevance, 3)
        self.assertEqual(result.candidates["pkg/tests/test_main.py"].priority, 1)
        self.assertEqual(result.candidates["src/x_test.py"].priority, 2)
        self.assertNotIn("unrelated.py", result.candidates)
        self.assertNotIn("docs/ignored.py", result.candidates)
        self.assertEqual(result.stats["ast_requested"], 12)
        self.assertEqual(result.stats["parsed"], 12)
        self.assertEqual(result.stats["ast_bytes"], sum(len(files[k].encode()) for k in result.structures))
        self.assertEqual(sum(len(r["modules"]) for r in result.discovery_roots), 20)
        self.assertEqual(len(result.adapters), 5)
        self.assertEqual(result.status, "completed")

    def test_D03_exact_byte_boundaries_and_errors(self):
        unit = 256 * 1024
        inputs = {f"check_{i}.py": b"#" * unit for i in range(8)}
        inputs.update({"check_next.py": b"#", "check_oversize.py": b"x" * (unit + 1)})
        result = self.scan(inputs)
        self.assertEqual(result.stats["ast_bytes"], 2 * 1024 * 1024)
        self.assertEqual(result.stats["parsed"], 8)
        self.assertEqual(result.candidates["check_next.py"].ast_status, "TOTAL_LIMIT")
        self.assertEqual(result.candidates["check_oversize.py"].ast_status, "FILE_LIMIT")
        self.assertEqual(result.status, "partial")
        bad = self.scan({"check_bad.py": b"\xff", "check_syntax.py": "def x(:", "test_ok.py": GOOD})
        self.assertEqual({e["code"] for e in bad.warnings}, {"ENCODING_ERROR", "SYNTAX_ERROR"})
        self.assertEqual(len(bad.discovery_roots[0]["modules"]), 3)

    def test_D03_stops_and_partial_parser_output(self):
        class Clock:
            now = 0

            def __call__(self):
                return self.now

        clock = Clock()
        actual = scan.parse_batch

        def late(sources, get_time, end):
            # One actual parse, then an injected expiry before the next result.
            result, _ = actual(list(sources)[:1], get_time, end)
            clock.now = end
            return result, "AST_TIMEOUT"

        with patch.object(scan, "parse_batch", late):
            result = self.scan({"check_a.py": GOOD, "check_b.py": GOOD, "test_c.py": GOOD}, clock=clock)
        self.assertEqual(result.stats["ast_ms"], 500)
        self.assertFalse(result.stats["ast_target_met"])
        self.assertFalse(result.stats["target_met"])
        self.assertEqual(result.stats["parsed"], 1)
        self.assertEqual(result.candidates["check_b.py"].ast_status, "AST_TIMEOUT")
        self.assertEqual(len(result.discovery_roots[0]["modules"]), 3)
        self.assertEqual(result.status, "partial")
        clock.now = 0
        with patch.object(scan, "parse_batch", late):
            limited = self.scan({"check_a.py": GOOD, "check_b.py": GOOD}, clock=clock, usable=0.31)
        self.assertEqual(limited.stats["ast_ms"], 310)
        self.assertIsNone(limited.plan)
        self.assertTrue(any(w["code"] == "SCAN_TIMEOUT" for w in limited.warnings))
        clock.now = 0
        classify = scan.classify

        def slow(path, relevance):
            clock.now += 0.25
            return classify(path, relevance)

        with patch.object(scan, "classify", slow):
            exhausted = self.scan({f"test_{i}.py": GOOD for i in range(10)}, clock=clock)
        self.assertEqual(exhausted.stats["scan_ms"], 1000)
        self.assertEqual(exhausted.stats["unprocessed"], 6)
        self.assertIsNone(exhausted.plan)

    def test_D03_real_short_budget_and_immutable_config(self):
        import time
        start = time.monotonic()
        with patch.object(scan.subprocess, "Popen", side_effect=AssertionError) as launch:
            data, reason = scan.parse_batch([b"import os\n"], time.monotonic, start + 0.005)
            launch.assert_not_called()
        self.assertEqual((data, reason), ({}, "AST_TIMEOUT"))
        note(real_short_deadline_ms=5, launched=False, elapsed_ms=round(1000 * (time.monotonic() - start), 3),
             reason=reason)
        actual = DEFAULTS.prescan
        self.assertEqual(tuple(vars(actual).values()), (200, 1000, 100, 500, 262144, 2097152))
        with self.assertRaises(FrozenInstanceError):
            actual.target_ms = 10
        rejected = []
        for section, field, value in (("prescan", "timeout_ms", 1001), ("prescan", "timeout_ms", 199),
                                      ("prescan", "ast_timeout_ms", 99), ("prescan", "ast_timeout_ms", 501),
                                      ("prescan", "ast_total_bytes", 1024), ("prescan", "ast_file_bytes", 262145),
                                      ("prescan", "target_ms", None), ("prescan", "ast_target_ms", False),
                                      ("discovery", "adapter_timeout_seconds", None),
                                      ("discovery", "adapter_timeout_seconds", 2)):
            raw = tomllib.loads(_DEFAULTS.read_text())
            if value is None:
                del raw[section][field]
            else:
                raw[section][field] = value
            with self.assertRaises(ValueError):
                _parse(raw)
            rejected.append((field, value))
        note(limits=asdict(actual), rejected=rejected)

    def test_D04_dependency_signals_and_unavailable_images(self):
        images = {role: Image(role, "sha256:" + str(i) * 64) for i, role in enumerate(ROLES, 1)}
        for files, role in (({"test_a.py": GOOD}, "general"),
                            ({"test_a.py": "import numpy\n" + GOOD}, "data"),
                            ({"pyproject.toml": '[project]\ndependencies=["Flask>=3"]'}, "web"),
                            ({"x_test.py": "import fastapi\n" + GOOD}, "web"),
                            ({"requirements.txt": "numpy\nflask\nunknown==1"}, "data")):
            result = self.scan(files)
            image = scan.choose_image(result, images)
            self.assertEqual(image.role, role)
            note(dependency_selection=result.stats)
        self.assertEqual(result.stats["unsupported"], ["flask", "unknown"])
        self.assertTrue(result.stats["mixed"])
        for reason in ("IMAGE_MISSING", "ENGINE_OFFLINE", "DEPENDENCY_MISSING", "IMAGE_MISMATCH"):
            result = self.scan({"test_a.py": GOOD})
            scan.choose_image(result, {**images, "general": Image("general", error_code=reason)})
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.stats["image_error"], reason)
            note(refused=reason, selected_role=result.stats["image_role"])

    def test_D03_watchdog_stops_blocked_transport_and_retains_closed_result(self):
        import subprocess
        import sys
        import time
        real = subprocess.Popen

        def stall(*args, **kwargs):
            # A trusted parser double consumes one input, returns one full result and hangs.
            stub = ("import sys,time\nsys.stdin.buffer.readline()\n"
                    "print('[0, {\"imports\": [], \"classes\": [], \"functions\": []}]', flush=True)\n"
                    "time.sleep(10)")
            return real([sys.executable, "-I", "-S", "-B", "-c", stub], **kwargs)

        start = time.monotonic()
        with patch.object(scan.subprocess, "Popen", stall):
            completed, status = scan.parse_batch([b"#", b"x" * (256 * 1024)], time.monotonic, start + 0.5)
        elapsed = (time.monotonic() - start) * 1000
        self.assertEqual(status, "AST_TIMEOUT")
        self.assertEqual(list(completed), [0])
        self.assertLessEqual(round(elapsed), 500)
        note(injected="one result then blocked pipe", stopped=status, closed=len(completed),
             deadline_ms=500, elapsed_ms=round(elapsed, 3))

    def test_D03_blocked_launch_cannot_receive_late_source(self):
        import threading
        import time
        from unittest.mock import MagicMock

        release = threading.Event()
        stopped = threading.Event()
        child = MagicMock()
        child.__enter__.return_value = child
        child.kill.side_effect = stopped.set

        def delayed_launch(*args, **kwargs):
            release.wait(2)
            return child

        start = time.monotonic()
        try:
            with patch.object(scan.subprocess, "Popen", delayed_launch):
                result = scan.parse_batch([b"# late"], time.monotonic, start + 0.5)
            elapsed = round(1000 * (time.monotonic() - start))
            self.assertLessEqual(elapsed, 500)
            self.assertEqual(result, ({}, "AST_TIMEOUT"))
        finally:
            release.set()
        self.assertTrue(stopped.wait(2))
        child.communicate.assert_not_called()
        note(injected="blocked CreateProcess", elapsed_ms=elapsed, sent_bytes=0, terminated=True)
