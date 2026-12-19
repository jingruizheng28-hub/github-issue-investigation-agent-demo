import unittest

from agent.context import project_source, sanitize
from phase2_runtime.lifecycle import consistent
from phase2_runtime.verification import _timeout_proof, _settlement, _check


class Offline(unittest.TestCase):
    def test_block(self):
        for fn in (sanitize, project_source):
            for head in ("private_key:", "Traceback (", "Bearer", "-----BEGIN"):
                raw = head + "\r\n隐藏内容\r\n正常行"
                self.assertEqual(fn(raw), "[redacted]\n\n")

    def test_nested(self):
        for fn in (sanitize, project_source):
            self.assertNotIn("隐藏", fn("令牌:\n隐藏"))
            for scheme in ("Basic", "Bearer"):
                prefix = "Token:\n" + scheme + "\n"
                tail = "\nHTTP 422 first\nHTTP 422 second\nCSV delimiter"
                self.assertEqual(fn(prefix + "example_only" + tail), "[redacted]\n\n" + tail)
                for value in ('"open', 'unfinished\\', "one\ntwo", "one\n  two", "{open", ""):
                    self.assertEqual(fn(prefix + value + tail).strip(), "[redacted]")

    def test_proof(self):
        t = dict(request_index=1, execution_id="a"*32)
        a = dict(task_id="task", commit_id="commit", test_id="group", tests_run=None, exit_code=None)
        failure = dict(test="a", category="failures", assertion_at=1.5)
        running = dict(test="b", category="running")
        s = dict(t, task_id="task", commit_id="commit", test_id="group", status="timed_out",
                 started=True, attributed=True, operation="RUN_TESTS",
                 supervisor_start=True, released=True, final_cases=None, confirmed_cases=2,
                 ran=["a", "b"], plan=dict(selected=["a", "b"]), assertions=1, cases=[failure, running])
        self.assertTrue(_timeout_proof(t, s, a))
        for change in (dict(assertions=True), dict(task_id="other"), dict(plan=dict(selected=["b"])),
                       dict(cases=[]), dict(ran=[]), dict(status="error"), dict(supervisor_start=False)):
            self.assertFalse(_timeout_proof(t, s | change, a))
        for change in (dict(category="errors"), dict(terminal_at=1.0), dict(assertion_at=True),
                       dict(assertion_at=float("nan")), dict(assertion_at=None)):
            self.assertFalse(_timeout_proof(t, s | dict(cases=[failure | change, running]), a))

        a.update(identity_ok=True, started=True, execution_status="timed_out", test_outcome="failed",
                 duration_ms=1, truncated=False, text_chars=0, summary="", citation_summary="",
                 rejected_because=False, reason_supplied=False)
        t.update(environment_entered=True, dispatched=True, release_confirmed=True, charge=1,
                 test_result_index=0, runtime_outcome="returned", test_id="group", saved=a, b_result=a,
                 before=dict(consumed=0, saved=0, reserved=0), after=dict(consumed=1, saved=1, reserved=0))
        run = dict(task_id="task", commit_id="commit", usage=dict(test_runs=1))
        audit = dict(tests=[t], sandbox=[s], saved_count=1)
        self.assertIsNone(consistent(a))
        self.assertIs(_settlement(run, audit), True)
        self.assertIsNone(a["tests_run"])
        for change in (dict(attributed=False), dict(execution_id="b"*32), dict(commit_id="other"),
                       dict(test_id="other"), dict(request_index=2), dict(released=False),
                       dict(assertions=2), dict(cases=[]), dict(confirmed_cases=True)):
            self.assertIsNot(_check(_settlement, run, audit | dict(sandbox=[s | change])), True)
        a.update(execution_status="error")
        self.assertIs(_settlement(run, audit | dict(sandbox=[s | dict(status="error")])), True)
