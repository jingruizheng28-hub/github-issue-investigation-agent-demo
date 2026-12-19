import json
import unittest
from types import SimpleNamespace as NS

from phase2_runtime import verification as v
from phase2_runtime.resources import _project_cases
from phase2_benchmark.native import check_execution, _native_diagnostic
from phase2_benchmark.storage import Invalid


class Offline(unittest.TestCase):
    def setUp(self):
        self.names = ["test_first_page", "test_second_page"]
        self.group = "pagination_repro"
        self.run = dict(task_id="one", commit_id="a"*40, usage=dict(test_runs=0))
        b = dict(task_id="one", commit_id="a"*40, test_id=self.group, identity_ok=True,
                 started=False, tests_run=0, execution_status="error", test_outcome="inconclusive",
                 rejected_because=False, reason_supplied=False, duration_ms=1, exit_code=None,
                 truncated=False, summary="error", citation_summary="error", summary_chars=5,
                 stdout_chars=0, stderr_chars=0, text_chars=5)
        before = dict(consumed=0, saved=0, reserved=0)
        link = dict(test_id=self.group, request_index=1, execution_id="a"*32)
        self.t = dict(link, b_result=b, saved=b.copy(), before=before, after=dict(before, saved=1),
                      dispatched=True, release_confirmed=True, environment_entered=True, charge=0,
                      runtime_outcome="returned", test_result_index=0)
        self.r = dict(link, operation="RUN_TESTS", task_id="one", commit_id="a"*40,
                      attributed=True, started=False, supervisor_start=False, ran=[], cases=[],
                      assertions=0, confirmed_cases=0, final_cases=None, status="error",
                      exit_code=None, plan=dict(selected=self.names))

    def settle(self, r):
        return v._settlement(self.run, dict(tests=[self.t], sandbox=[r], saved_count=1))

    def native(self, r):
        return check_execution(self.t, r, dict(cases=self.names))

    def test_pr7(self):
        for n in (None, 0):
            self.assertIs(self.settle(dict(self.r, final_cases=n)), True)

    def test_pr8(self):
        for n in (None, 0):
            self.assertEqual(self.native(dict(self.r, final_cases=n)), {})

    def test_conflicts(self):
        for key, value in dict(started=None, supervisor_start=True, ran=self.names,
                               cases=[dict(test=self.names[0])], assertions=False, confirmed_cases=False,
                               final_cases=False, task_id="other", status="rejected", attributed=False,
                               request_index=2, exit_code=0).items():
            r = dict(self.r, final_cases=0) | {key: value}
            self.assertIsNot(v._check(self.settle, r), True)
            with self.assertRaises(Invalid):
                self.native(r)

    def test_started_counts(self):
        r = dict(self.r, started=True, supervisor_start=True, confirmed_cases=1,
                 final_cases=1, ran=self.names[:1])
        self.run["usage"]["test_runs"] = 1
        self.t["charge"] = self.t["after"]["consumed"] = 1
        for result in (self.t["saved"], self.t["b_result"]):
            result.update(started=True, tests_run=1)
        self.assertIs(self.settle(r), True)
        self.assertEqual(self.native(r), {})
        for change in (dict(final_cases=None), dict(final_cases=True), dict(ran=[])):
            self.assertIsNot(v._check(self.settle, r | change), True)
            with self.assertRaises(Invalid):
                self.native(r | change)

    def test_pages(self):
        names = self.names
        rows = [dict(test=k, category="failures", assertion_at=1) for k in names]
        r = dict(self.r, cases=rows, started=True, supervisor_start=True, ran=names,
                 diagnostics_truncated=False, scope_verified=True, final_cases=2,
                 confirmed_cases=2, assertions=2, status="completed", exit_code=1)
        card = dict(registration=dict(entry="check_pagination", id=self.group, required=names))
        groups = {self.group: dict(entry="check_pagination", cases=names)}
        t = NS(test_id=self.group, started=True, execution_status=NS(value="completed"),
               test_outcome=NS(value="failed"), citation_truncated=False, tests_run=2)
        body = f"{self.group}　completed / failed　登记 2 例，运行 2 例。失败 2，异常 0，跳过 0，未确认 0，通过 0。"
        raw = {}
        for i, row in enumerate(rows):
            reason = (f"test check_pagination.py:24 GET https://catalog.test/items?page={i+1}&page_size={i+2}"
                      ' -> HTTP 422: {"missing":"limit"}')
            raw[i] = dict(row, terminal_at=2, reason=reason)
            body += f"\n失败　#{i+1} {names[i]} {reason}"
        _project_cases(r, raw)

        def facts(text=body, event=r):
            return _native_diagnostic("api", card, groups, t, event, json.dumps(dict(text=text)))

        self.assertEqual(facts(), {"two_422"})
        self.assertTrue(all("reason" not in row for row in rows))
        for old, new in (("异常 0", "异常 1"), ("#2", "#1"), ("page=2", "page=1"),
                         ("check_pagination", "other"), ("limit", "limit "), ("失败　", "异常　")):
            self.assertFalse(facts(body.replace(old, new)))
        self.assertFalse(facts(body + " extra"))
        for k in ("started", "diagnostics_truncated", "final_cases", "plan"):
            self.assertFalse(facts(event={a: b for a, b in r.items() if a != k}))
        for k, value in dict(scope_verified=False, confirmed_cases=True, assertions=1).items():
            self.assertFalse(facts(event=r | {k: value}))
        t.citation_truncated = True
        self.assertFalse(facts())
