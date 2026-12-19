import unittest
from types import SimpleNamespace

from agent.context import display_issue, sanitize
from environment.exploration.reader import visible_lines
from phase2_runtime.verification import _check, _settlement, _timeout_proof, verified_settlement
from shared.display import Fields, diagnostic, streams


class Offline(unittest.TestCase):
    def sample(self, status):
        ids = dict(task_id="task", commit_id="commit", test_id="group")
        a = dict(ids, identity_ok=True, started=True, execution_status=status,
                 test_outcome="failed", tests_run=None, exit_code=None, duration_ms=1,
                 truncated=False, text_chars=0, summary="", citation_summary="",
                 rejected_because=False, reason_supplied=False)
        t = dict(request_index=1, execution_id="a"*32, test_id="group",
                 environment_entered=True, dispatched=True, release_confirmed=True,
                 charge=1, test_result_index=0, runtime_outcome="returned", saved=a,
                 b_result=a.copy(), before=dict(consumed=0, saved=0, reserved=0),
                 after=dict(consumed=1, saved=1, reserved=0))
        s = dict(ids, request_index=1, execution_id=t["execution_id"], status=status,
                 operation="RUN_TESTS", returned=True, started=True, attributed=True,
                 supervisor_start=True, released=True, final_cases=None, confirmed_cases=2,
                 ran=["a", "b"], plan=dict(selected=["a", "b"]), assertions=1,
                 cases=[dict(test="a", category="failures", assertion_at=1.5),
                        dict(test="b", category="running")])
        return (dict(task_id="task", commit_id="commit", usage=dict(test_runs=1)),
                dict(tests=[t], sandbox=[s], saved_count=1), t, s)

    def test_layers(self):
        for status in ("timed_out", "error"):
            run, audit, t, s = self.sample(status)
            self.assertEqual(_timeout_proof(t, s, t["saved"]), status == "timed_out")
            self.assertIs(_settlement(run, audit), True)
            self.assertIsNone(verified_settlement(run, audit))
            s.update(timeout_seconds=1, assertion_window=[1., 2.])
            self.assertIs(verified_settlement(run, audit), True)
            self.assertIsNone(t["saved"]["tests_run"])
            for bad in ([1., 1.5], [1.6, 2.], [1., 3.], [True, 2.],
                        [float("nan"), 2.], [1., float("inf")], [2., 1.], []):
                self.assertIsNot(_check(verified_settlement, run, audit | dict(
                    sandbox=[s | dict(assertion_window=bad)])), True)
            for key in ("returned", "attributed", "started", "released", "supervisor_start"):
                self.assertIsNot(_check(verified_settlement, run, audit | dict(
                    sandbox=[s | {key: False}])), True)

    def test_cases(self):
        for status in ("timed_out", "error"):
            run, audit, t, s = self.sample(status)
            f, r = s["cases"]
            p = r | dict(category="passed", terminal_at=1.8)
            for change in (dict(ran=["b", "a"], cases=[p | dict(terminal_at=1.), f]),
                           dict(cases=[r | dict(test="a"), f | dict(test="b")]),
                           dict(cases=[f, r | dict(category="invalid")]),
                           dict(cases=[f | dict(fixture="setup"), r]),
                           dict(cases=[f, p | dict(terminal_at=1.)]),
                           dict(cases=[f | dict(test="x"), r]),
                           dict(plan=dict(selected=["a", "a", "b"])),
                           dict(cases=[]), dict(commit_id="other"), dict(status="completed")):
                self.assertIsNot(_check(_settlement, run, audit | dict(sandbox=[s | change])), True)
            s.update(timeout_seconds=1, assertion_window=[1., 2.],
                     cases=[f, r | dict(category="failures", assertion_at=2.)], assertions=2)
            self.assertIs(_settlement(run, audit), True)
            self.assertIsNone(verified_settlement(run, audit))
            s.update(cases=[f, r], assertions=1, final_cases=2)
            for key in ("saved", "b_result"):
                t[key]["tests_run"] = 2
            self.assertIsNot(_check(_settlement, run, audit), True)

    def test_markup(self):
        for mark in ("*", "**", "***", "_", "__", "___", chr(96)):
            for name in ("cookie", "auth", "session_id"):
                label = mark + name + mark + ":"
                block = label + " |\n  synthetic\nnext"
                self.assertTrue(Fields().mask(label + " synthetic"))
                self.assertEqual(diagnostic(block), "[redacted]")
                self.assertEqual(streams(block), "**\n**\nnext")
                self.assertEqual(sanitize(block), "[redacted]\n[redacted]\nnext")
                self.assertEqual(display_issue(SimpleNamespace(title=label+" |", body="  synthetic\nnext")),
                                 ("[redacted]", "[redacted]\nnext"))
                self.assertEqual(list(visible_lines(label + " synthetic\nnext")), [None, "next"])
                self.assertEqual(list(visible_lines("ok\n"*4095 + block))[-3:], [None, None, "next"])
        source = "total = left * right + __offset__"
        self.assertEqual(sanitize(source), source)
        self.assertEqual(list(visible_lines(source)), [source])
