"""PR4 offline: real unittest callbacks for trusted test doubles, no checkout imports."""
import base64
import json
import logging
import unittest
from dataclasses import asdict
from unittest.mock import patch
from importlib.util import find_spec
from unittest import SkipTest

if find_spec('agent') is None and find_spec('shared.contracts') is None:
    raise SkipTest('PR4 contract checks require the combined A and B tree')

from environment.results import _texts, convert
from environment.sandbox import ExecutionPlan, RUN_TESTS, SandboxResult
from environment.sandbox.attempt import Attempt
from environment.sandbox.model import Fault
from environment.sandbox.protocol import Transcript, Output
from environment.discovery.groups import Group
from environment.workspace import Manifest
from sandbox_images import worker
from shared import TestResult

from .test_round2 import frame
from .test_sandbox_execution import IMAGES

IMAGE = IMAGES["general"].image_id
OWNER = "1" * 32
SNAPSHOT = Manifest("task", "a" * 32, "b" * 40, ("suite.py",))


def note(**values):
    logging.getLogger("tests.pr4").info(json.dumps(values, ensure_ascii=False))


def callbacks(suite):
    events = []
    def capture(kind, **kw):
        events.append(dict(kind=kind, **kw))
    with patch.object(worker, "report", capture):
        result = worker.Results(True)
        suite.run(result)
        capture("done", error=result.error, clipped=result.clipped, **result.counts)
    return events


def fixture(modes):
    def method(mode):
        def test(self):
            if mode == "skip":
                self.skipTest("fixture skip")
            if mode == "fail":
                self.fail("expected 42 != 7")
            if mode == "error":
                raise ValueError("bad input")
            if mode.startswith("sub"):
                for i in range(3):
                    with self.subTest(i=i):
                        if mode == "subfail":
                            self.fail("not equal")
                        if i or mode == "suball":
                            self.skipTest("one part")
        if mode.startswith("expected"):
            if mode == "expectedFailure":
                test = lambda self: self.fail("known")
            return unittest.expectedFailure(test)
        return test
    cls = type("Checks", (unittest.TestCase,), dict(
        __module__="suite", **{f"test_{i:03}": method(mode) for i, mode in enumerate(modes)}))
    return unittest.defaultTestLoader.loadTestsFromTestCase(cls)


def load(count):
    return dict(kind="loaded", discovered=count, load_issues=[], ids_truncated=count > 100)


def execute(suite, *, status="completed", code=None, modify=None, output=None):
    ids = tuple(case.id() for case in worker.cases(suite))
    plan = ExecutionPlan(("suite",), "repo_001", relative_path="suite.py",
                         selected_case_ids=ids, source_hash="d" * 64)
    group = Group("repo_001", "", "repository", plan, IMAGE, 0, ())
    call = Attempt(SNAPSHOT, group, 5, True, OWNER, True)
    t = Transcript(RUN_TESTS, deadline=5)
    t.arguments(plan, OWNER)
    t.consume(b"B\n", 0)
    events = [load(len(ids)), *callbacks(suite)]
    final = events[-1]
    if code is None:
        code = int(any(final[k] for k in ("errors", "failures", "unexpected_successes")))
    if modify:
        events = modify(events)
    for event in events:
        t.consume(frame(event), 1)
    if status == "completed":
        t.consume(b"X" + base64.b64encode(str(code).encode()) + b"\n", 2)
        try:
            t.verify()
        except Fault as exc:
            t.facts.update(error_code=exc.code)
            status = "error"
    t.facts.update(operation=RUN_TESTS, group_id=group.test_id, task_id="task",
                   workspace_id=SNAPSHOT.workspace_id, commit_id=SNAPSHOT.commit_id,
                   image_id=IMAGE, execution_id=OWNER, modules=list(plan.modules),
                   scope_mismatch=t.scope.mismatch, final_received=t.final, exit_received=t.exited)
    call.seal(SandboxResult(status, t.started, t.exit_code, t.facts, output or t.output.value(), 1))
    return call, t


def check(call, status, outcome, ran):
    answer = convert(call, call.receipt)
    note(controlled=True, result=asdict(answer))
    assert type(answer) is TestResult
    assert (answer.execution_status.value, answer.test_outcome.value, answer.tests_run) == (
        status, outcome, ran), answer
    return answer


class MethodEvidence(unittest.TestCase):
    def test_E11_combinations(self):
        for modes, outcome in [(["ok"] * 5, "passed"), (["ok"] * 4 + ["skip"], "inconclusive"),
                               (["ok"] * 3 + ["skip", "fail"], "failed"),
                               (["skip"] * 5, "inconclusive"), ([], "inconclusive")]:
            with self.subTest(modes=modes):
                call, _ = execute(fixture(modes))
                check(call, "completed", outcome, len(modes))
        call, _ = execute(fixture(["ok"]), modify=lambda e: [load(0), dict(e[-1], ran=0, passed=0)])
        check(call, "error", "inconclusive", 0)

    def test_E12_subtests_exceptions_and_decorators(self):
        call, _ = execute(fixture(["sub", "suball", "subfail", "expectedFailure", "expectedSuccess", "error"]))
        text = check(call, "completed", "failed", 6).summary
        for fact in ("失败 1", "跳过 1", "异常 1", "未确认 3", "expectedFailure", "unexpectedSuccess",
                     "子测试通过 1，跳过 2", "ValueError"):
            self.assertIn(fact, text)
        case = fixture(["fail"])
        def broken(self):
            raise RuntimeError("additional")
        type(list(case)[0]).tearDown = broken
        text = check(execute(case)[0], "completed", "failed", 1).summary
        self.assertIn("additional", text)
        self.assertIn("42 != 7", text)

    def test_E12_fixture_blocked_and_same_method_names(self):
        def skip(cls):
            raise unittest.SkipTest("missing data")
        def broken(cls):
            raise RuntimeError("bad setup")
        suite = unittest.TestSuite()
        for n, setup in enumerate((skip, broken)):
            cls = type(f"Group{n}", (unittest.TestCase,), dict(__module__="suite", setUpClass=classmethod(setup),
                       test_one=lambda self: None, test_two=lambda self: None))
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(cls))
        call, _ = execute(suite)
        text = check(call, "completed", "inconclusive", 0).summary
        for word in ("初始化阻断", "异常 2", "跳过 2", "Group0.test_one", "Group1.test_one", "missing data"):
            self.assertIn(word, text)

    def test_E13_large_and_missing(self):
        call, _ = execute(fixture(["ok"] * 113 + ["fail"]))
        text = check(call, "completed", "failed", 114).summary
        self.assertIn("test_113", text)
        self.assertIn("通过 113", text)
        call, _ = execute(fixture(["fail"] * 20))
        self.assertEqual(len(call.receipt.data["details"]), 16)
        self.assertIn("test_019", check(call, "completed", "failed", 20).summary)
        call, _ = execute(fixture(["ok"]), modify=lambda e: [v for v in e if v["kind"] != "terminal"])
        check(call, "error", "inconclusive", 1)

    def test_E07_E14_conflicting_receipts(self):
        for kind in ("terminal", "start_test"):
            for mode in ("wrong", "repeat", "remove"):
                def change(events):
                    changed = []
                    for e in events:
                        if e["kind"] != kind:
                            changed.append(e)
                        elif mode == "wrong":
                            changed.append(dict(e, test="suite.Other.test_ok"))
                        elif mode == "repeat":
                            changed.extend([e, e])
                    return changed
                with self.subTest(kind=kind, mode=mode):
                    call, _ = execute(fixture(["ok"]), modify=change)
                    self.assertEqual(convert(call, call.receipt).execution_status, "error")
        for code in (1, -9):
            call, _ = execute(fixture(["ok"]), code=code)
            value = check(call, "error", "inconclusive", 1)
            self.assertEqual(value.exit_code, code if code > 0 else None)
        call, _ = execute(fixture(["ok"]), modify=lambda e: e[:-1])
        check(call, "error", "inconclusive", None)
        call, _ = execute(fixture(["ok"]), modify=lambda e: e[:-1]+[dict(e[-1], failures=1)])
        check(call, "error", "inconclusive", 1)

    def test_E15_E25_E26_interruptions(self):
        for mode, expected in (("fail", "failed"), ("ok", "inconclusive"), ("expectedFailure", "inconclusive")):
            for status in ("timed_out", "error"):
                def cut(events):
                    second = [i for i, e in enumerate(events) if e["kind"] == "start_test"][1]
                    return events[:second + 1]
                call, _ = execute(fixture([mode, "ok"]), status=status, modify=cut,
                                  output=dict(stdout="FAILED AssertionError", stderr="", truncated=False))
                value = check(call, status, expected, None)
                self.assertIn("至少启动 2", value.summary)
                self.assertIsNone(value.exit_code)
        for field in ("operation", "task_id", "execution_id", "group_id", "workspace_id", "commit_id",
                      "image_id", "plan_digest"):
            call, _ = execute(fixture(["fail"]), status="error")
            check(call, "error", "failed", 1)
            call.receipt.data[field] = "foreign"
            self.assertNotIn("42 != 7", check(call, "error", "inconclusive", None).summary)

    def test_E26_first_assertion_before_terminal_and_incomplete_or_late(self):
        def early(events):
            return events[:next(i for i,v in enumerate(events) if v["kind"] == "assertion") + 1]
        call, _ = execute(fixture(["fail"]), status="timed_out", modify=early)
        check(call, "timed_out", "failed", None)
        for stamp in (1, 5):
            call, report = execute(fixture(["fail"]), status="timed_out", modify=lambda e: early(e)[:-1])
            item = dict(kind="assertion", test="suite.Checks.test_000", ordinal=1, reason="fake", clipped=False)
            if stamp == 1:
                report.consume(frame(item, b""), stamp)
            else:
                with self.assertRaises(Fault):
                    report.consume(frame(item), stamp)
            check(call, "timed_out", "inconclusive", None)

    def test_E17_exact_character_limits(self):
        for total in (3999, 4000, 4001):
            for key in ("summary", "stdout", "stderr"):
                text = "中\n" + "🙂" * (total - 2)
                values = _texts(text if key == "summary" else "", [], {key: text}, False, 4000)
                self.assertEqual(sum(map(len, values[:3])), min(total, 4000))
                self.assertEqual(values[-1], total > 4000)
                note(source=key, total=total, returned=sum(map(len, values[:3])), clipped=values[-1])
        values = _texts("s", [], {"stderr": "x"*5000, "truncated": True}, False, 120)
        self.assertEqual(len(values[1])+len(values[2]), 119)
        self.assertTrue(values[-1])

    def test_E18_scrub_and_truncate(self):
        output = Output()
        for tag in (b"O", b"E"):
            output.append(tag, b"x" * 600000 + b"Authoriz")
            output.append(tag, b"ation: Bearer fictitious-marker\nok\n")
        case = fixture(["fail"])
        def failure(self):
            self.fail("https://u:fictitious-marker@host/\n通过 C:\\private\\file " + "z"*5000)
        type(list(case)[0]).test_000 = failure
        call, _ = execute(case, output=output.value())
        answer = convert(call, call.receipt)
        self.assertTrue(answer.truncated)
        self.assertNotIn("fictitious-marker", str(answer))
        self.assertNotIn("private", str(answer))
        self.assertNotIn("\n通过", answer.summary)
        self.assertLessEqual(len(answer.summary + answer.stdout + answer.stderr), 4000)
        note(bytes_in=output.received, retained=len(output.err)+len(output.out),
             clipped=answer.truncated, combined=len(answer.summary + answer.stdout + answer.stderr))


    def test_E08_E09_http_and_page_differences_survive(self):
        def http(self):
            self.fail('GET https://catalog.test/items?page=2&page_size=3 -> HTTP 422: {"missing":"limit"}')
        def wrong(self):
            self.assertEqual([1, 2, 3], [4, 5, 6])
        suite = fixture(["fail", "fail"])
        cls = type(list(suite)[0])
        cls.test_000, cls.test_001 = http, wrong
        call, _ = execute(suite)
        text = check(call, "completed", "failed", 2).summary
        for value in ("page=2&page_size=3", "HTTP 422", '"missing":"limit"', "[1, 2, 3] != [4, 5, 6]"):
            self.assertIn(value, text)

    def test_E10_template_identity_only_approved_positions(self):
        from sandbox_images.rules import TEMPLATE_CLASSES, CASES
        from environment.sandbox.model import Binding, validate
        selection = CASES["csv"][:3]
        plan = ExecutionPlan((), "adapter_csv", "builtin_template",
                             Binding("csv", "reader", "parse", (("text", "line"),), definition_line=1),
                             "reader.py", selected_case_ids=selection, source_hash="d"*64)
        validate("task", RUN_TESTS, IMAGE, plan, 1)
        group = Group(plan.group_id, "", "adapter", plan, IMAGE, 0, ())
        for swapped in (False, True):
            call = Attempt(SNAPSHOT, group, 5, True, OWNER, True)
            t = Transcript(RUN_TESTS, deadline=5)
            t.arguments(plan, OWNER)
            t.consume(b"B\n", 0)
            t.consume(frame(load(3)), 1)
            for i, name in enumerate(selection):
                if swapped and i == 2:
                    name = "mixed"
                method = TEMPLATE_CLASSES["csv"] + "." + name
                t.consume(frame(dict(kind="start_test", test=method)), 1)
                t.consume(frame(dict(kind="terminal", test=method, ordinal=i+1, category="passed",
                                     sub_pass=0, sub_skip=0, clipped=False, reason="")), 1)
            t.consume(frame(callbacks(fixture(["ok"]*3))[-1]), 1)
            t.consume(b"XMA==\n", 2)
            if swapped:
                with self.assertRaises(Fault):
                    t.verify()
                continue
            t.verify()
            t.facts.update(operation=RUN_TESTS, group_id=group.test_id, task_id="task",
                           workspace_id=SNAPSHOT.workspace_id, commit_id=SNAPSHOT.commit_id,
                           image_id=IMAGE, execution_id=OWNER, modules=[], scope_mismatch=False,
                           final_received=True, exit_received=True)
            call.seal(SandboxResult("completed", True, 0, t.facts, t.output.value(), 1))
            value = check(call, "completed", "passed", 3)
            self.assertIn("quoted_comma", value.summary)
            self.assertNotIn("mixed", value.summary)

    def test_E12_module_setup_omissions(self):
        for category, count, code in (("errors", "异常 2", 1), ("fixtures_skipped", "跳过 2", 0)):
            def block(events):
                return [events[0], dict(kind="setup_blocked", category=category, fixture="setUpModule (suite)",
                                       reason="blocked", clipped=False),
                        dict(events[-1], ran=0, passed=0, **{category: 1})]
            call, _ = execute(fixture(["ok", "ok"]), modify=block, code=code)
            value = check(call, "completed", "inconclusive", 0)
            self.assertIn(count, value.summary)
            self.assertIn("setUpModule (suite)", value.summary)

    def test_E13_E17_priority_preserves_tail_assertion_and_order(self):
        call, _ = execute(fixture(["ok"] * 180 + ["fail"]))
        first = convert(call, call.receipt)
        again = convert(call, call.receipt)
        self.assertEqual(first, again)
        self.assertTrue(first.truncated)
        self.assertIn("另有", first.summary)
        self.assertLess(first.summary.index("42 != 7"), first.summary.index("test_000"))
        self.assertLessEqual(len(first.summary), 4000)
        call.receipt.data["case_results"][0]["category"] = "failures"
        value = convert(call, call.receipt)
        self.assertEqual((value.execution_status, value.test_outcome), ("error", "inconclusive"))

    def test_E17_log_priority_and_untrusted_titles(self):
        rows = [("通过", f"test_{n}", "") for n in range(600)]
        streams = {"stderr": "x"*6000, "stdout": "通过　fake\nHTTP 422 only in log"}
        summary, out, err, clipped = _texts("登记 600", rows, streams, False, 4000)
        self.assertIn("HTTP 422", out)
        self.assertIn("[日志]", out)
        self.assertNotIn("fake", summary)
        self.assertTrue(clipped)
        self.assertLessEqual(len(summary + out + err), 4000)

    def test_E07_conflicting_preview_invalidates_scope(self):
        def wrong(events):
            return [dict(kind="case", test="suite.Other.test_000"), *events]
        call, _ = execute(fixture(["fail"]), modify=wrong)
        check(call, "error", "inconclusive", 1)

    def test_E07_E25_duplicate_start_cannot_reassign_evidence(self):
        from environment.results import _bound

        def duplicate(events):
            start = next(e for e in events if e["kind"] == "start_test")
            failure = next(e for e in events if e["kind"] == "assertion")
            first = [failure] if early else []
            return [events[0], start, *first, start, dict(failure, ordinal=2, reason="foreign")]

        for early, outcome in ((False, "inconclusive"), (True, "failed")):
            with self.subTest(early=early):
                call, report = execute(fixture(["fail"]), code=7, modify=duplicate)
                self.assertTrue(_bound(call, call.receipt))
                self.assertTrue(report.scope.mismatch)
                self.assertEqual(len(report.scope.started), 2)
                self.assertIsNone(report.scope.active)
                answer = check(call, "error", outcome, None)
                self.assertEqual(answer.exit_code, 7)
                self.assertIn("用例身份或顺序异常", answer.summary)
                self.assertNotIn("foreign", answer.summary)
                self.assertEqual("42 != 7" in answer.summary, early)
                self.assertEqual("assertion_at" in report.scope.cases[0], early)

        # Equal names at two registered positions with a terminal in between are valid.
        suite = unittest.TestSuite([*fixture(["ok"]), *fixture(["fail"])])
        call, report = execute(suite)
        self.assertFalse(report.scope.mismatch)
        answer = check(call, "completed", "failed", 2)
        self.assertIn("通过　#1", answer.summary)
        self.assertIn("失败　#2", answer.summary)

    def test_E18_split_secrets_paths_and_independent_channels(self):
        from sandbox_images.redaction import line
        marker = "ROUND2_FICTION_ONLY"
        key = f"-----BEGIN PRIVATE KEY-----\r\n{marker}\n-----END PRIVATE KEY-----"
        samples = [f"AWS_SECRET_ACCESS_KEY={marker}", f'"AWS_SECRET_ACCESS_KEY" : "{marker}"',
                   f"C:\\Users\\{marker}\\report.txt", f"\\\\host\\{marker}\\share",
                   f"password={marker}", f"https://name:{marker}@host/", key,
                   "secret=" + key.replace("PRIVATE KEY", "RSA PRIVATE KEY")]
        for sample in samples:
            self.assertNotIn(marker, line(sample))
            self.assertNotIn(marker, str(_texts("header", [], {"stderr": sample}, False, 4000)))
            baseline = Output()
            baseline.append(b"O", sample.encode() + b"\nHTTP 422 retained\n")
            expected = baseline.value()["stdout"]
            for split in range(len(sample) + 1):
                output = Output()
                for tag in (b"O", b"E"):
                    output.append(tag, sample[:split].encode())
                for tag in (b"E", b"O"):
                    output.append(tag, sample[split:].encode() + b"\nHTTP 422 retained\n")
                raw = output.value()
                self.assertNotIn(marker, str(raw))
                self.assertFalse(raw["truncated"])
                for name in ("stdout", "stderr"):
                    self.assertIn("HTTP 422 retained", raw[name])
                    self.assertEqual(raw[name], expected)
            call, _ = execute(fixture(["ok"]), output=raw)
            result = convert(call, call.receipt)
            self.assertFalse(result.truncated)
            self.assertNotIn(marker, str(result))
            self.assertIn("HTTP 422 retained", result.stdout)
            self.assertIn("HTTP 422 retained", result.stderr)
        note(samples=len(samples), all_splits=True, marker_visible=False, truncated=False)

    def test_E18_unclosed_keys_and_rolling_limit(self):
        from sandbox_images.redaction import line
        opening = b"-----BEGIN ENCRYPTED PRIVATE KEY-----\n"
        marker = b"ROUND2_FICTION_ONLY"
        self.assertNotIn(marker.decode(), line((opening + marker).decode()))
        for tag, other in ((b"O", b"E"), (b"E", b"O"), (b"o", b"e"), (b"e", b"o")):
            output = Output(128)
            for byte in opening:
                output.append(tag, bytes([byte]))
            output.append(other, b"HTTP 422 retained\n")
            output.append(tag, marker + b"\n" + b"x" * 4096 + b"\n" + marker)
            raw = output.value()
            self.assertTrue(raw["truncated"])
            self.assertNotIn(marker.decode(), str(raw))
            self.assertIn("HTTP 422 retained", raw["stderr" if other.upper() == b"E" else "stdout"])
            self.assertLessEqual(len(raw["stdout"].encode()) + len(raw["stderr"].encode()), 128)
        for extra in (-1, 0, 1):
            output = Output()
            total = (1 << 20) + extra
            output.append(b"O", b"x" * (total - len(opening) - len(marker)))
            output.append(b"E", opening + marker)
            raw = output.value()
            self.assertEqual(raw["truncated"], extra > 0)
            self.assertNotIn(marker.decode(), str(raw))
            self.assertLessEqual(len(raw["stdout"].encode()) + len(raw["stderr"].encode()), 1 << 20)
            note(raw_bytes=total, truncated=raw["truncated"], marker_visible=False)
