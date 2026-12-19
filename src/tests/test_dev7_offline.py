import ast
import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from agent import runtime as rt
from agent.budget import BudgetState
from agent.orchestrator import _remember
from agent.loop import AgentLoop, StepStatus, HypothesisStatus
from agent.decisions import Action, parse_decision
from environment.exploration import channel, reader
from phase2_benchmark.storage import Invalid, integer, require
from phase2_benchmark.native import _native_diagnostic, _linked_detail
from phase2_runtime import admission as adm
from phase2_runtime.resources import _project_cases, _case_facts


class Controls(unittest.TestCase):
    def test_reader(self):
        channel.reader_command()
        for mark in ("**", chr(96)):
            for suffix in ("|", ">-", "|2 # comment"):
                lines = list(reader.visible_lines(
                    f"{mark}client_key{mark}: {suffix}\n  first\n  second\nreturn 42"))
                self.assertTrue(lines == [None, None, None, "return 42"])

    def test_position(self):
        tree = ast.parse(Path(adm.ROOT, "phase2_benchmark/projection.py").read_text("utf8"))
        guards = [n for n in ast.walk(tree) if isinstance(n, ast.If)]
        position, = [n for n in guards if ast.unparse(n.test) == "'position' in args"]
        allowed, = [n for n in guards if ast.unparse(n.test) == "a.status == 'ok'"
                    and isinstance(n.body[0], ast.Assign)
                    and ast.unparse(n.body[0].targets[0]) == "allowed"]
        guard = compile(ast.Module([position, allowed], []), "argument_guard", "exec")
        for tool in ("search_code", "list_repository_files", "read_file", "run_registered_test"):
            args = {"query": "[withheld]"} if tool == "search_code" else {}

            def check(status="ok"):
                exec(guard, dict(a=NS(tool=tool, status=status), args=args,
                                 require=require, integer=integer))
            check()
            for value in (None, "", "cursor", "[redacted]", "[withheld] ", 1, [], "[withheld]"):
                args["position"] = value
                if tool in ("search_code", "list_repository_files") and value == "[withheld]":
                    check()
                else:
                    for status in ("ok", "error"):
                        with self.assertRaises(Invalid):
                            check(status)

    def test_provider(self):
        def versions():
            return dict(sdk=adm.SDK_VERSION, httpx="1", jsonschema="1", provider=adm.PROVIDER)
        control = adm.Control("a/b", 1, "a"*40, "b"*64, "deepseek-flash", (), False,
                              "c"*64, "d"*64, provider="deepseek")
        with patch.object(adm, "versions", versions), patch.object(
                adm, "check_sources", side_effect=lambda *a: versions()) as sources, patch.object(
                adm, "dependency_files", return_value={}) as deps:
            def run(c):
                result = adm.preflight("b", "6", "7", c)
                self.assertEqual(result["step_4b_external"], "closed")
                return result["versions"]["provider"], bool(result["gaps"])
            self.assertEqual(run(None), (adm.PROVIDER, False))
            self.assertEqual(run(control), ("deepseek", False))
            deps.side_effect = ValueError()
            self.assertEqual(run(control), (adm.PROVIDER, True))
            sources.side_effect = adm.Blocked("source_mismatch")
            self.assertEqual(run(control), (adm.PROVIDER, True))

    def test_F15(self):
        for started, charge in ((True, 1), (False, 0), (None, 1)):
            with self.subTest(started=started):
                b = BudgetState(clock=lambda: 0)
                issue = NS(title="title", body="body", repository_full_name="a/b", issue_number=1)
                ws = rt.WorkspaceResult("one", ".", "a"*40, "main")
                t = rt.TaskSession("one", NS(task_id="one"), issue, b, ws, status=rt.TaskStatus.READY)
                t.catalog.append(rt.TestCatalogEntry("repo_001", "check", "repository"))
                b._clock = lambda: b.deadline_monotonic - 21
                before = b.available_test_slots
                receipt = rt.TestResult("one", "repo_001", ws.commit_id,
                    rt.ExecutionStatus.ERROR, rt.TestOutcome.INCONCLUSIVE, None, 1,
                    "error", "", "", False, started, None if started is None else 0)
                env = NS(run_tests=Mock(return_value=receipt))
                self.assertIs(rt.TaskRuntime(env, None).run_registered_test(t, "repo_001"), receipt)
                env.run_tests.assert_called_once_with("one", "repo_001", 1)
                self.assertEqual((b.reserved_test_slots, before-b.available_test_slots), (0, charge))

    def test_reference_history(self):
        text = "x" * 450
        record = NS(source_type="file", excerpt=text, invocation_id="i")
        ctx = NS(plan=NS(steps=[NS(status=StepStatus.DONE)]), history=[], hypotheses=[],
                 evidence={"a": record, "b": record})
        loop = NS(context=ctx, evaluated={"h"})
        def decide(key):
            h = dict(id="h", text="possible cause", status=HypothesisStatus.OPEN.value, reason="review",
                     supporting=[key], contradicting=[], questions=[])
            response = NS(tool_calls=(), text=json.dumps(dict(action=Action.EVALUATE.value, hypotheses=[h])))
            return parse_decision(response, ctx, set(), None)
        for length, sufficient in [(64, False), (450, True), (64, True)]:
            data = dict(evidence=[dict(ids=["a"], excerpt=text[:length])])
            _remember(ctx, NS(included_ids=("a",), messages=[NS(role="user", content=json.dumps(data))]))
            with self.assertRaises(ValueError):
                decide("b")
            ctx.hypotheses = decide("a").hypotheses
            self.assertEqual(AgentLoop._sufficient(loop), sufficient)

    def test_projection(self):
        names = ["test_first_page", "test_second_page"]
        group = "pagination_repro"
        card = dict(registration=dict(entry="check_pagination", id=group, required=names))
        groups = {group: dict(entry="check_pagination", cases=names)}
        test = NS(test_id=group, started=True, execution_status=NS(value="completed"),
                  test_outcome=NS(value="failed"))
        rows = [dict(test=k, category="failures", assertion_at=1) for k in names]
        event = dict(test_id=group, attributed=True, scope_verified=True, started=True,
                     diagnostics_truncated=False, status="completed", ran=names, cases=rows,
                     final_cases=2, plan=dict(selected=names))
        reason = "test HTTP 422 missing limit."
        cases = {i: dict(row, terminal_at=2, reason=reason) for i, row in enumerate(rows)}
        body = f"{group}　completed / failed　登记 2 例，运行 2 例。" + "".join(
            f"\n失败　#{i+1} {name} {reason}" for i, name in enumerate(names))

        def facts(text=body, **changes):
            return _native_diagnostic("api", card, groups, test, event | changes,
                                      json.dumps(dict(text=text)))
        self.assertFalse(facts())
        _project_cases(event, cases)
        self.assertEqual(facts(), {"two_422"})
        self.assertFalse(any("reason" in row for row in rows))
        self.assertFalse(facts(test_id="other"))
        self.assertFalse(facts(scope_verified=False))
        self.assertFalse(facts(diagnostics_truncated=True))
        self.assertFalse(facts(body[:-1]))
        self.assertFalse(facts(body.replace(names[0], names[1])))
        self.assertFalse(facts(body.replace(" missing limit", "")))
        self.assertFalse(facts(cases=[dict(rows[0], category="errors"), rows[1]]))
        rows[0].pop("missing")
        self.assertFalse(facts())
        for detail in ("HTTP 422", "Issue " + reason, reason + " extra", "test produced three fields."):
            self.assertFalse(_case_facts(dict(rows[0], reason=detail)))

    def test_wrong_call(self):
        q = dict(level="sdk_input", source_matches=True, visibility="retained",
                 detail="full", status_retained=True, request_index=4)
        ref = dict(kind="supporting", request_index=3)
        self.assertFalse(_linked_detail([q], ref))
        self.assertFalse(_linked_detail([dict(q, request_index=2, detail="partial")], ref))
        self.assertFalse(_linked_detail([dict(q, request_index=2)], dict(ref, kind="contradicting")))
