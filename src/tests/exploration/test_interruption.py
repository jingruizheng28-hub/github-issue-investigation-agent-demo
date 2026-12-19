"""Run the dedicated suite's real case classes with closed, offline doubles."""
from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from environment.sandbox import docker, images
from environment.sandbox.model import Fault

from . import __main__ as command, boundaries, docker as scenarios, support


class Interruption(unittest.TestCase):
    # Use the actual order around the two interrupted tests. The last item
    # represents selection of the separate regression modules by --suite all.
    methods = (
        (scenarios.ReaderChecks, "test_R6_10_prior_image_roles"),
        (scenarios.ReaderChecks, "test_R6_11_cancel_deadline_and_contention"),
        (boundaries.BoundaryChecks, "test_R6_01_live_proof"),
        (boundaries.PureReadChecks, "test_R6_10_no_catalog_or_discovery"),
    )

    def exercise(self, failure=None, *, cli=False):
        events = []
        fake = {r: images.Image(r, "sha256:" + "a" * 64, "3.12.10") for r in images.ROLES}

        def vacancy():
            events.append("vacant")
            if failure == "preflight" and events.count("vacant") == 1:
                raise Fault("TIME_LIMIT", "simulated")
            if failure == "occupied":
                return False
            return True

        def probe(engine, role, deadline):
            events.append("probe." + role)
            if failure == "image":
                raise Fault("TIME_LIMIT", "simulated")
            if failure == "mismatch":
                return images.Image(role, error_code="IMAGE_MISMATCH")
            return fake[role]

        real_manager = support.WorkspaceManager

        def manager(*args, **kwargs):
            events.append("manager")
            if failure == "manager":
                raise RuntimeError("private setup text")
            return real_manager(*args, **kwargs)

        @support.scenario
        async def body(case):
            events.append("body")
            if failure == "body":
                raise RuntimeError("private body text")
            if failure == "interrupt":
                raise KeyboardInterrupt
            if failure == "assertion":
                case.fail("private assertion")
            if failure in ("cleanup", "both"):
                case.addCleanup(raise_cleanup)
                if failure == "both":
                    raise Fault("ENGINE_OFFLINE", "private body text")
            if failure in ("pending", "creating", "vanished", None):
                # Even a later empty lookup must not replace the first evidence.
                row = dict.fromkeys(("execution_id", "task_id", "workspace_id", "commit_id",
                                     "image_id", "operation", "container_id", "registered_at",
                                     "finished_at", "status", "started", "failure_stage",
                                     "error_code", "verification", "released_at"))
                row.update(execution_id="mock-execution", operation="EXPLORE",
                           create_pending=0, cleanup_error=None)
                if failure == "pending":
                    row.update(phase="finished", operation="RUN_TESTS", create_pending=0,
                               cleanup_error="TIME_LIMIT")
                elif failure == "creating":
                    row.update(phase="creating", create_pending=1)
                else:
                    row.update(phase="running", started=1)
                after = [] if failure else [dict(row, phase="finished", released_at="confirmed")]
                lookups = iter(([row], after))
                case.ledger = lambda: next(lookups)

        def raise_cleanup():
            events.append("cleanup_error")
            raise Fault("TIME_LIMIT", "private cleanup text")

        def regression():
            events.append("regression")

        with ExitStack() as stack:
            # Scope the stop state to this synthetic nested run only. The
            # operator-facing runner never resets it after a failure.
            stack.enter_context(patch.object(support, "_STOP", None, create=True))
            stack.enter_context(patch.object(support, "OBSERVATIONS", []))
            stack.enter_context(patch.object(docker, "_binary", side_effect=AssertionError))
            stack.enter_context(patch.object(docker.DockerEngine, "identity", return_value="1" * 40))
            stack.enter_context(patch.object(images, "_check", probe))
            stack.enter_context(patch.object(support, "vacant", vacancy))
            stack.enter_context(patch.object(support, "WorkspaceManager", manager))
            stack.enter_context(patch.object(tempfile, "tempdir", tempfile.tempdir))
            root = Path.cwd()
            dirs = [stack.enter_context(tempfile.TemporaryDirectory(prefix="pr6-unit-", dir=root))
                    for _ in self.methods]
            original = tempfile.mkdtemp

            def temporary(*args, **kwargs):
                if kwargs.get("prefix") == "pr6-":
                    return dirs.pop()
                return original(*args, **kwargs)

            stack.enter_context(patch.object(tempfile, "mkdtemp", temporary))
            cases = []
            for cls in {cls for cls, _ in self.methods}:
                stack.enter_context(patch.object(cls, "_checked", False))
                stack.enter_context(patch.object(cls, "images", fake, create=True))
            for cls, name in self.methods:
                stack.enter_context(patch.object(cls, name, body))
                cases.append(cls(name))
            cases.append(unittest.FunctionTestCase(regression))
            planned = [case.id() for case in cases]
            suite = unittest.TestSuite(unittest.TestSuite(group)
                                       for group in (cases[:2], cases[2:4], cases[4:]))
            report = None
            if cli:
                folder = stack.enter_context(tempfile.TemporaryDirectory(dir=root))
                target = Path(folder) / "case.json"
                # Replace only selection. Use the production command's real
                # Result, dispatch loop, evidence writer and exit status.
                stack.enter_context(patch.object(unittest.TestLoader, "loadTestsFromNames",
                                                 return_value=suite))
                stack.enter_context(patch.object(sys, "argv", ["pr6", "--suite", "docker",
                                                               "--evidence", str(target)]))
                stack.enter_context(redirect_stdout(StringIO()))
                try:
                    status = command.main()
                except KeyboardInterrupt:
                    self.fail("The command lost the interrupted run report")
                data = target.read_text(encoding="utf-8")
                self.assertNotIn("private ", data)
                report = json.loads(data)
            else:
                result = unittest.TestResult()
                suite.run(result)
                status = int(not result.wasSuccessful())
                self.assertEqual(result.shouldStop, failure is not None)
                if failure:
                    # A new result in the same process cannot reopen the slot.
                    before = list(events)
                    second = unittest.TestResult()
                    unittest.TestSuite([boundaries.BoundaryChecks(self.methods[2][1])]).run(second)
                    self.assertFalse(second.wasSuccessful())
                    self.assertTrue(second.shouldStop)
                    self.assertEqual(events, before)
        facts = {k: report[k] for k in ("first_failure", "unexecuted")} if report else {}
        support.note(mode=failure or "normal", entry="command" if cli else "unittest",
                     events=events, exit_code=status, **facts)
        return events, status, report, planned

    def test_R6_11_unittest_stops_across_classes(self):
        for failure in ("pending", "creating", "vanished", "cleanup", "manager", "body", "assertion"):
            with self.subTest(failure=failure):
                events, status, _, _ = self.exercise(failure)
                self.assertEqual(status, 1)
                self.assertEqual(events.count("manager"), 1)
                self.assertEqual(events.count("body"), int(failure != "manager"))
                self.assertEqual(sum(e.startswith("probe.") for e in events), 3)
                self.assertNotIn("regression", events)
                if failure in ("pending", "creating", "vanished"):
                    self.assertEqual(events.count("vacant"), 1)

    def test_R6_11_preflight_stops_before_next_probe(self):
        for failure in ("preflight", "occupied", "image", "mismatch"):
            with self.subTest(failure=failure):
                events, status, _, _ = self.exercise(failure)
                self.assertEqual(status, 1)
                self.assertEqual(events, ["vacant"] + (["probe.general"] if failure in
                                                        ("image", "mismatch") else []))

    def test_R6_11_command_preserves_first_failure_and_range(self):
        for failure in ("pending", "creating", "vanished", "manager", "preflight", "image", "body",
                        "cleanup", "both", "interrupt"):
            with self.subTest(failure=failure):
                events, status, report, planned = self.exercise(failure, cli=True)
                self.assertNotIn("regression", events)
                self.assertEqual(status, 130 if failure == "interrupt" else 1)
                self.assertEqual(report["exit_code"], status)
                self.assertEqual(report["first_failure"]["name"], planned[0])
                self.assertEqual(report["unexecuted"], planned[int("body" in events):])
                self.assertTrue(report["summary"]["stopped"])
                self.assertFalse(report["summary"]["ok"])
                if failure == "both":
                    self.assertEqual(report["first_failure"]["code"], "ENGINE_OFFLINE")
                    self.assertEqual([(r["phase"], r["code"]) for r in report["tests"]],
                                     [("execution", "ENGINE_OFFLINE"), ("cleanup", "TIME_LIMIT")])
                if failure in ("pending", "creating"):
                    prior = [row for fact in report["tests"][0]["observations"]
                             for row in fact.get("unconfirmed_before_cleanup", ())]
                    self.assertEqual(len(prior), 1)
                    self.assertEqual(prior[0]["create_pending"], int(failure == "creating"))

    def test_R6_10_confirmed_cleanup_allows_next_case(self):
        for cli in (True, False):
            events, status, report, _ = self.exercise(cli=cli)
            self.assertEqual(status, 0)
            self.assertEqual(events.count("manager"), 4)
            self.assertEqual(events.count("body"), 4)
            self.assertEqual(events.count("probe.general"), 3)
            self.assertEqual(events[-1], "regression")
            if cli:
                self.assertEqual(report["unexecuted"], [])
                self.assertIsNone(report["first_failure"])
                self.assertTrue(report["summary"]["ok"])

    def test_R6_11_stock_interruptions(self):
        for stage in ("between", "setup", "body", "cleanup"):
            class First(unittest.TestCase):
                def test_first(self):
                    pass

            class Next(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    if stage == "between":
                        raise KeyboardInterrupt

                def setUp(self):
                    if stage == "setup":
                        raise KeyboardInterrupt

                def test_next(self):
                    if stage == "body":
                        raise KeyboardInterrupt

                def tearDown(self):
                    if stage == "cleanup":
                        raise KeyboardInterrupt

            first, second = First("test_first"), Next("test_next")
            with self.subTest(stage=stage), tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
                target = Path(tmp) / "stock.json"
                with patch.object(unittest.TestLoader, "loadTestsFromNames",
                                  return_value=unittest.TestSuite([first, second])), redirect_stdout(StringIO()), \
                        patch.object(sys, "argv", ["pr6", "--evidence", str(target)]):
                    self.assertEqual(command.main(), 130)
                data = json.loads(target.read_text())
                self.assertEqual(data["first_failure"]["name"], "suite" if stage == "between" else second.id())
                self.assertEqual(data["unexecuted"], [second.id()] if stage in ("between", "setup") else [])
                self.assertEqual(data["tests"][0]["status"], "passed")
