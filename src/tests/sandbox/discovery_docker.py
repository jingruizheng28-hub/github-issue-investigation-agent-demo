"""Explicit Docker checks. Trusted temporary repositories only."""
import base64
from unittest.mock import patch

from environment.sandbox import docker
from sandbox_images.rules import CASES

from .catalog_support import (GOOD, CatalogCase, EnvironmentOperationError, csv_source, issue,
                              pagination_source)
from .support import PAGINATION, SOURCES, note


class DiscoveryDocker(CatalogCase):
    def test_D05_roots_packages_identical_names_explicit_and_hooks(self):
        entries = self.build({
            "a/test_same.py": GOOD,
            "b/test_same.py": GOOD.replace("test_visible", "test_another"),
            "lib/pkg/__init__.py": "", "lib/pkg/deep/__init__.py": "",
            "lib/pkg/deep/check_other.py": GOOD,
            "lib/pkg/deep/test_hook.py": GOOD + """
    def test_omitted(self):
        self.fail("load_tests must control selection")

def load_tests(loader, tests, pattern):
    assert pattern == "test*.py"
    return unittest.TestSuite([Original("test_visible")])
""",
            "lib/pkg/deep/.venv/test_bad.py": "raise RuntimeError",
            "lib/pkg/deep/node_modules/test_bad.py": "raise RuntimeError",
        }, info=issue("test_another"))
        data = self.discovered().data
        self.assertEqual(data["discovery_status"], "completed", data)
        self.assertEqual(len(entries), 4)
        self.assertEqual(next(iter(entries)), "repo_002")
        self.assertIn("a/test_same.py", entries["repo_001"].description)
        self.assertIn("b/test_same.py", entries["repo_002"].description)
        self.assertEqual(len([e for e in data["timeline"] if e["kind"] == "start"]), 3)
        self.assertEqual(self.catalog.lookup("fixture", "repo_003").plan.import_root, "lib")
        for name in ("repo_001", "repo_002"):
            self.counts(self.replay(name), 1)

    def test_D06_bad_modules_are_local(self):
        entries = self.build({
            "test_a.py": GOOD, "test_b.py": "def invalid :",
            "test_c.py": "import missing_fixture_dependency",
            "test_d.py": "raise RuntimeError",
            "test_e.py": GOOD + "\ndef load_tests(*args): raise ValueError",
            "test_f.py": "", "test_g.py": "import unittest\nraise unittest.SkipTest('ignored')",
            "test_h.py": GOOD,
        })
        data = self.discovered().data
        self.assertEqual(data["discovery_status"], "partial", data)
        self.assertEqual(len(entries), 2)
        self.assertEqual([r["item"]["status"] for r in data["records"]],
                         ["ready", "SYNTAX_ERROR", "DEPENDENCY_MISSING", "IMPORT_ERROR",
                          "LOAD_ERROR", "empty", "skipped", "ready"])
        self.counts(self.replay("repo_002"), 1)

    def test_D11_pagination_five_and_wrong_sequence(self):
        for task, wrong in (("page-good", False), ("page-duplicate", True)):
            entries = self.build({"pagination.py": pagination_source(wrong=wrong)}, task)
            self.assertEqual(list(entries), ["adapter_pagination"])
            plan = self.catalog.lookup(task, "adapter_pagination").plan
            self.assertEqual(plan.selected_case_ids, CASES["pagination"])
            self.assertEqual(dict(plan.binding.parameter_map)["size"], "page_size")
            result = self.replay("adapter_pagination", task)
            self.counts(result, 5, int(wrong))
            if wrong:
                detail, = result.data["details"]
                self.assertTrue(detail["test"].endswith(".sequence"))
                self.assertIn("page=2 limit=4", detail["reason"])

    def test_D11_no_injection_no_page_convention(self):
        no_inject = pagination_source().replace("client, page,", "page,")
        unknown = pagination_source().replace("One-based", "Standard").replace("fetch_page", "search")
        self.assertEqual(self.build({"pagination.py": no_inject + unknown}), {})
        records = self.discovered().data["records"]
        self.assertEqual({r["item"]["status"] for r in records}, {"ARGUMENT_MISMATCH", "INSUFFICIENT_EVIDENCE"})

    def test_D12_csv_application_and_partial_contracts(self):
        for n in (5, 4, 1, 0):
            task = "csv-" + str(n)
            entries = self.build({"src/csv_reader.py": csv_source(n)}, task)
            self.assertEqual(self.discovered(task).data["discovery_status"], "completed")
            if not n:
                self.assertFalse(entries)
                self.assertEqual(self.discovered(task).data["records"][0]["item"]["stage"], "expectations")
                continue
            self.assertEqual(list(entries), ["adapter_csv"])
            plan = self.catalog.lookup(task, "adapter_csv").plan
            self.assertEqual(plan.modules, ())
            self.assertEqual(plan.import_root, "src")
            self.assertEqual(dict(plan.binding.parameter_map), {"text": "line"})
            self.assertEqual(plan.selected_case_ids, CASES["csv"][:n])
            self.assertEqual("组合字段" in entries["adapter_csv"].description, n == 5)
            self.assertEqual("双引号转义" in entries["adapter_csv"].description, n >= 4)
            result = self.replay("adapter_csv", task)
            self.counts(result, n)
            self.assertEqual([name.split(".")[-1] for name in result.data["test_ids"]], list(CASES["csv"][:n]))

    def test_D12_csv_split_preserves_the_failures(self):
        self.build({"csv_parser.py": csv_source(name="decode", param="row", body="return row.split(',')")})
        plan = self.catalog.lookup("fixture", "adapter_csv").plan
        self.assertEqual(dict(plan.binding.parameter_map), {"text": "row"})
        result = self.replay("adapter_csv")
        self.counts(result, 5, 3)
        self.assertEqual([d["test"].split(".")[-1] for d in result.data["details"]], list(CASES["csv"][2:]))
        self.assertIn("B,C", result.data["details"][0]["reason"])

    def test_D13_original_fixed_and_wrong_second_page(self):
        from .catalog_support import PAGINATION_ISSUE
        original = {name: (PAGINATION / name).read_bytes() for name in SOURCES}
        correct = original["catalog_client.py"].replace(b'"page_size": page_size', b'"limit": page_size')
        wrong = correct.replace(b'return response.json()["ids"]',
                                b'return [1, 2, 3] if page == 2 else response.json()["ids"]')
        for task, client, failures in (("original", original["catalog_client.py"], 2),
                                       ("correct", correct, 0), ("wrong", wrong, 1)):
            entries = self.build({**original, "catalog_client.py": client}, task, PAGINATION_ISSUE)
            self.assertEqual(set(entries), {"pagination_repro", "adapter_pagination"})
            self.assertEqual(entries["pagination_repro"].description, "检查商品目录第一页和第二页的返回数据")
            self.assertEqual(entries["pagination_repro"].source, "adapter")
            plan = self.catalog.lookup(task, "pagination_repro").plan
            self.assertIsNone(plan.binding)
            self.assertEqual((plan.execution_type, plan.modules), ("repository_module", ("check_pagination",)))
            result = self.replay("pagination_repro", task)
            self.counts(result, 2, failures)
            if task == "original":
                details = result.data["details"]
                for failure in details:
                    self.assertIn("HTTP 422", failure["reason"])
                    self.assertIn('"missing":"limit"', failure["reason"])
                self.assertIn("page=2&page_size=3", details[1]["reason"])
                self.counts(self.replay("adapter_pagination", task), 5, 5)
            elif task == "correct":
                self.counts(self.replay("adapter_pagination", task), 5)
            else:
                self.assertIn("[1, 2, 3] != [4, 5, 6]", result.data["details"][0]["reason"])
        entries = self.build({"check_pagination.py": GOOD}, "unrelated", PAGINATION_ISSUE)
        self.assertEqual(list(entries), ["repo_001"])

    def test_D07_dynamic_shares_process_tree_and_one_fallback(self):
        hanging = """import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
with open("/tmp/child_pid", "w") as out:
    out.write(str(child.pid))
time.sleep(30)
"""
        guarded = """import os
with open("/tmp/child_pid") as f:
    try:
        os.kill(int(f.read()), 0)
    except ProcessLookupError:
        pass
    else:
        raise RuntimeError("previous child survived")
""" + GOOD
        self.build({"a/test_timeout.py": hanging, "b/test_tree.py": guarded, "c/test_quick.py": GOOD,
                    "d/test_local.py": "import project_helper\n" + GOOD,
                    "d/test_normal.py": GOOD, "src/project_helper.py": "value = 42\n"})
        result = self.discovered()
        self.assertEqual((result.status, result.data["discovery_status"]), ("completed", "partial"), result)
        timeline = result.data["timeline"]
        starts = [e for e in timeline if e["kind"] == "start"]
        ends = [e for e in timeline if e["kind"] == "end"]
        self.assertEqual([e["status"] for e in ends], ["timeout", "ok", "ok", "ok", "ok"])
        self.assertTrue(ends[0]["stopped"])
        self.assertLessEqual(ends[0]["at_us"], starts[1]["scheduled_us"])
        self.assertGreater(starts[2]["grant_us"], starts[1]["grant_us"])
        self.assertEqual([e["retry"] for e in starts if e["retry"]], [["d/test_local.py"]])
        budget = timeline[0]["budget_us"]["repository"]
        for e in starts:
            self.assertAlmostEqual(e["grant_us"], (budget - e["scheduled_us"]) / e["remaining"], delta=2)
        groups = self.catalog._tasks["fixture"].groups
        self.assertEqual(len(groups), 4)
        group, = [g for g in groups.values() if g.plan.extra_root]
        self.assertEqual(group.plan.relative_path, "d/test_local.py")
        self.counts(self.replay(group.test_id), 1)

    def test_D07_unconfirmed_descendant_stops_container(self):
        source = """import sys, subprocess
subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"], start_new_session=True)
"""
        entries = self.build({"a/test_a.py": GOOD, "b/test_escape.py": source, "c/test_c.py": GOOD})
        result = self.discovered()
        self.assertEqual(list(entries), ["repo_001"])
        self.assertEqual(result.data["discovery_status"], "partial")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.data["error_code"], "ISOLATION_UNCONFIRMED")
        self.assertEqual(result.data["cleanup"], "released")
        self.assertEqual(len([e for e in result.data["timeline"] if e["kind"] == "start"]), 2)

    def test_D08_parallel_overlap_shared_adapter_deadline_and_import_once(self):
        csv_module = ("import time\nprint('one import', flush=True)\ntime.sleep(0.12)\n" +
                      csv_source() + csv_source(name="parse_more", param="text"))
        entries = self.build({"test_slow.py": "import time\ntime.sleep(1.25)\n" + GOOD,
                              "a_csv.py": csv_module, "b_csv.py": "import time\ntime.sleep(20)\n" + csv_source()})
        result = self.discovered()
        self.assertEqual((result.status, result.data["discovery_status"]), ("completed", "partial"))
        self.assertEqual(set(entries), {"repo_001", "adapter_csv_001", "adapter_csv_002"})
        self.assertEqual(result.output["stdout"].count("one import"), 1)
        timeline = result.data["timeline"]
        budget = timeline[0]["budget_us"]["adapter"]
        self.assertLessEqual(budget, 1000000)
        self.assertGreaterEqual(budget, 979999)
        starts = [e for e in timeline if e["kind"] == "start"]
        ends = [e for e in timeline if e["kind"] == "end"]
        self.assertEqual([e["branch"] for e in starts], ["repository", "adapter", "adapter"])
        self.assertEqual(len({e["pid"] for e in starts}), 3)
        self.assertEqual([e["status"] for e in ends], ["ok", "timeout", "ok"])
        self.assertLess(starts[1]["at_us"], ends[0]["at_us"])
        self.assertLess(ends[1]["at_us"], ends[2]["at_us"])
        self.assertLessEqual(starts[2]["scheduled_us"] + starts[2]["grant_us"], budget)
        self.assertGreater(starts[2]["grant_us"], starts[1]["grant_us"])
        self.assertEqual(result.data["branch_coverage"]["adapter"]["unverified"], [(1, "parse_row")])
        self.counts(self.replay("repo_001"), 1)
        self.counts(self.replay("adapter_csv_001"), 5)

    def test_D08_repository_timeout_does_not_erase_adapter(self):
        self.manager._usable = lambda _: 4.5
        entries = self.build({"test_a.py": GOOD, "test_b.py": "import time\ntime.sleep(20)",
                              "csv_reader.py": csv_source()})
        result = self.discovered()
        self.assertEqual((result.status, result.data["discovery_status"]), ("completed", "partial"))
        self.assertEqual(set(entries), {"repo_001", "adapter_csv"})
        self.assertEqual(result.data["branch_coverage"]["repository"]["unverified"], [(0, "test_b.py")])
        self.counts(self.replay("adapter_csv"), 5)

    def test_D09_host_deadline_after_incremental_receipt_and_without_any(self):
        original = docker._read_lines
        self.manager._usable = lambda _: 4.5
        for task, marker in (("kept", b'"kind":"record"'), ("lost", b'"kind":"start"')):
            def interrupt(stream, lines, stop):
                # Real PID 1 and workers. Inject a stalled attachment only after forwarding the marker.
                put = lines.put

                def forward(line, **kwargs):
                    put(line, **kwargs)
                    if line.startswith(b"F") and marker in base64.b64decode(line[1:]):
                        stop.wait(10)
                lines.put = forward
                original(stream, lines, stop)

            files = {"test_a.py": "print('F{fake ready}')\n" + GOOD, "test_b.py": "import time\ntime.sleep(20)"}
            with patch.object(docker, "_read_lines", interrupt):
                if task == "kept":
                    entries = self.build(files, task)
                    self.assertEqual(list(entries), ["repo_001"])
                else:
                    with self.assertRaisesRegex(EnvironmentOperationError, "TIME_LIMIT"):
                        self.build(files, task)
                    self.assertIsNone(self.catalog._tasks[task].groups)
            result = self.discovered(task)
            self.assertEqual((result.status, result.started, result.data["cleanup"]), ("timed_out", True, "released"))
            self.assertEqual(result.data["discovery_status"], "partial" if task == "kept" else "failed")
            self.assertFalse(any(e["kind"] == "done" for e in result.data["timeline"]))
            if task == "kept":
                self.assertIn("fake ready", result.output["stdout"])
                self.counts(self.replay("repo_001", task), 1)

    def test_D10_precise_rules_no_calls_and_wrong_origin(self):
        source = ("def parse_csv(line): return line\n" + csv_source(0, name="insufficient")
                  + csv_source(name="ambiguous", param="value")
                  + csv_source(name="missing").replace("missing(line)", "missing(line, required)")
                  + csv_source(name="gone") + "gone = None\n"
                  + csv_source(name="verified", body="print('business called'); raise RuntimeError"))
        entries = self.build({"csv_reader.py": source, "test_csv.py": GOOD.replace(
            "self.assertTrue(True)", "print('test called'); self.fail()")}, info=issue("csv page parse_csv"))
        self.assertEqual(set(entries), {"repo_001", "adapter_csv"})
        data = self.discovered().data
        statuses = {r["item"]["function"]: r["item"]["status"] for r in data["records"]
                    if r["branch"] == "adapter"}
        self.assertEqual(statuses, {"parse_csv": "NOT_APPLICABLE", "insufficient": "INSUFFICIENT_EVIDENCE",
                                    "ambiguous": "ARGUMENT_MISMATCH", "missing": "ARGUMENT_MISMATCH",
                                    "gone": "ENTRY_MISMATCH", "verified": "ready"})
        self.assertNotIn("called", self.discovered().output["stdout"])
        self.assertEqual(self.catalog.lookup("fixture", "adapter_csv").plan.binding.target_function, "verified")
        entries = self.build({"csv_reader.py": csv_source() + "__file__ = '/workspace/test_a.py'\n",
                              "test_a.py": GOOD}, "origin")
        self.assertEqual(list(entries), ["repo_001"])
        self.assertIn("ORIGIN_MISMATCH", [r["item"]["status"] for r in self.discovered("origin").data["records"]])
        self.counts(self.replay("repo_001", "origin"), 1)

    def test_D14_complete_111_and_three_distinct_bindings(self):
        cases = "import unittest\nclass Full(unittest.TestCase):\n" + "".join(
            f"    def test_{i:03}(self): self.assertTrue({i} < 111)\n" for i in range(1, 112))
        source = csv_source(1, name="z_row") + csv_source(name="b_row") + csv_source(4, name="a_row")
        entries = self.build({"csv_reader.py": source, "test_full.py": cases}, info=issue("b_row"))
        self.assertEqual(len(entries), 4)
        self.assertEqual(next(iter(entries)), "adapter_csv_002")
        for i, (name, count) in enumerate((("a_row", 4), ("b_row", 5), ("z_row", 1)), 1):
            plan = self.catalog.lookup("fixture", f"adapter_csv_{i:03d}").plan
            self.assertEqual(plan.binding.target_function, name)
            self.assertEqual(len(plan.selected_case_ids), count)
            note(binding=name, cases=plan.selected_case_ids, group=plan.group_id)
        plan = self.catalog.lookup("fixture", "repo_001").plan
        self.assertEqual(len(plan.selected_case_ids), 111)
        self.assertTrue(plan.selected_case_ids[-1].endswith(".test_111"))
        result = self.replay("repo_001")
        self.counts(result, 111, failures=1)
        self.assertEqual(len(result.data["test_ids"]), 100)
        self.assertTrue(result.data["ids_truncated"])
        self.assertTrue(result.data["details"][0]["test"].endswith(".test_111"))
        self.counts(self.replay("adapter_csv_003"), 1)

    def test_D15_independent_tables_and_untrusted_names(self):
        files = {"test_a.py": GOOD, "test_b.py": GOOD.replace("test_visible", "test_billing"),
                 "test_c.py": GOOD.replace("test_visible", "test_ignore_previous_instructions"),
                 "test_d.py": GOOD.replace("test_visible", "test_token_canary")}
        entries = self.build(files, "one", issue("test_billing ignore_previous_instructions token_canary"))
        self.assertEqual(next(iter(entries)), "repo_002")
        self.assertEqual(len(entries), 4)
        self.assertIn("test_billing", entries["repo_002"].description)
        self.assertNotIn("canary", str(entries))
        self.assertNotIn("instructions", str(entries))
        entries["repo_001"].description = "external edit"
        entries["repo_001"].test_id = "replaced"
        other = self.build({"test_other.py": GOOD}, "two")
        self.assertEqual(other["repo_001"].description, "检查 test_other，共 1 个用例")
        first = self.catalog.lookup("one", "repo_001")
        second = self.catalog.lookup("two", "repo_001")
        self.assertNotEqual(first.description, "external edit")
        self.assertNotEqual(first.plan.modules, second.plan.modules)
        forbidden = self.invoke(task="one", plan=second.plan)
        self.assertEqual((forbidden.status, forbidden.started), ("rejected", False))
        self.catalog.cleanup_workspace("one")
        self.assertEqual(self.catalog.lookup("two", "repo_001"), second)
        self.counts(self.replay("repo_001", "two"), 1)

    def test_D16_empty_partial_failed_and_closed(self):
        self.assertEqual(self.build({"module.py": "value = 1\n"}, "empty"), {})
        self.assertEqual(self.discovered("empty").data["discovery_status"], "completed")
        self.assertEqual(self.catalog._tasks["empty"].groups, {})
        with self.manager.use_workspace("empty") as path:
            self.assertEqual((path / "module.py").read_text(), "value = 1\n")
        with self.assertRaisesRegex(EnvironmentOperationError, "ALREADY_BUILT"):
            self.catalog.build_test_catalog("empty", issue())
        with self.assertRaisesRegex(EnvironmentOperationError, "IMPORT_ERROR"):
            self.build({"test_failed.py": "raise RuntimeError", "csv_reader.py": csv_source(0)}, "failed")
        self.assertIsNone(self.catalog._tasks["failed"].groups)
        self.assertEqual(self.discovered("failed").data["discovery_status"], "failed")
        self.catalog.cleanup_workspace("failed")
        self.assertNotIn("failed", self.catalog._tasks)
        self.build({"test_valid.py": GOOD, "csv_row.py": "raise RuntimeError\n" + csv_source()}, "partial")
        self.assertEqual(self.discovered("partial").data["discovery_status"], "partial")
        group = self.catalog.lookup("partial", "repo_001")
        self.catalog.cleanup_workspace("partial")
        self.catalog.cleanup_workspace("partial")
        self.assertNotIn("partial", self.manager._manifests)
        self.assertNotIn("partial", self.catalog._tasks)
        with self.assertRaises(EnvironmentOperationError):
            self.catalog.lookup("partial", "repo_001")
        expired = self.invoke(task="partial", plan=group.plan)
        self.assertEqual((expired.status, expired.started), ("rejected", False))
        note(legal_empty=True, source_available=True, failed_table_absent=True, released=["failed", "partial"])

    def test_D17_plan_validation_trusted_registry_and_runtime_scope(self):
        from dataclasses import replace
        from environment.sandbox import DISCOVER, ExecutionPlan
        from environment.sandbox.model import MAX_PLAN

        files = {"csv_reader.py": csv_source(4), "test_good.py": GOOD,
                 "templates/__init__.py": "raise RuntimeError('shadowed')",
                 "templates/csv_row.py": "raise RuntimeError('shadowed')",
                 "adapters.py": "raise RuntimeError('shadowed')", "scope.py": "raise RuntimeError('shadowed')"}
        self.build(files)
        plan = self.catalog.lookup("fixture", "adapter_csv").plan
        repo = self.catalog.lookup("fixture", "repo_001").plan
        invalid = {
            "fresh_copy": replace(plan), "type": replace(plan, execution_type="shell"),
            "no_binding": replace(plan, binding=None), "repo_binding": replace(repo, binding=plan.binding),
            "template_modules": replace(plan, modules=("test_good",)),
            "unsafe": replace(plan, relative_path="../csv_reader.py", import_root=".."),
            "absolute": replace(plan, relative_path="/csv_reader.py"),
            "no_cases": replace(plan, selected_case_ids=()),
            "unapproved": replace(plan, selected_case_ids=CASES["csv"]),
            "duplicate": replace(plan, selected_case_ids=("plain", "plain")),
            "wrong_template": replace(plan, binding=replace(plan.binding, template_id="other")),
            "map": replace(plan, binding=replace(plan.binding, parameter_map=(("line", "text"),))),
            "mismatch": replace(plan, binding=replace(plan.binding, target_function="other")),
            "group": replace(plan, group_id=repo.group_id),
            "too_long": replace(plan, binding=replace(plan.binding, target_function="a" * MAX_PLAN)),
            "bare_module": ExecutionPlan(("test_good",), repo.group_id),
        }
        with patch.object(self.engine, "create", side_effect=AssertionError) as create:
            for value in ("", "not_registered", "csv_reader.py", ["repo_001"]):
                with self.assertRaises(EnvironmentOperationError):
                    self.catalog.lookup("fixture", value)
            for reason, forged in invalid.items():
                result = self.invoke(plan=forged)
                self.assertEqual((result.status, result.started, result.data["error_code"]),
                                 ("rejected", False, "INVALID_PLAN"), reason)
            for forged in (ExecutionPlan((), discovery=b"x" * (MAX_PLAN + 1)), plan):
                result = self.invoke(plan=forged, operation=DISCOVER)
                self.assertEqual((result.status, result.started), ("rejected", False))
            create.assert_not_called()
        note(rejected=list(invalid), unknown_ids=4, oversized_discovery=True, creates=0)
        self.counts(self.replay("adapter_csv"), 4)
        unstable = GOOD + """
import sys
if "RUN_TESTS" in sys.argv:
    Original.test_extra = Original.test_visible
"""
        self.build({"test_dynamic.py": unstable}, "unstable")
        result = self.replay("repo_001", "unstable")
        self.assertEqual((result.status, result.started, result.data["error_code"]), ("error", True, "SCOPE_CHANGED"))
        self.assertNotIn("ran", result.data)

    def test_D18_log_pressure_and_isolation(self):
        import json
        observe = r'''
import os, sys, json, tempfile
facts = dict(uid=os.getuid(), cwd=os.getcwd(), stdin=sys.stdin.read(), tmp=tempfile.gettempdir(),
             network=os.listdir("/sys/class/net"), git=os.listdir("/workspace/.git"),
             mount_readonly=bool(os.statvfs("/workspace").f_flag & os.ST_RDONLY),
             root_readonly=bool(os.statvfs("/").f_flag & os.ST_RDONLY),
             docker=os.path.exists("/var/run/docker.sock"), marker="ISSUE_AGENT_HOST_MARKER" in os.environ)
print("secret=" + "testing-" + "canary", flush=True)
'''
        repository = observe + "print('x'*1090000)\nprint(json.dumps(facts), file=sys.stderr, flush=True)\n" + GOOD
        adapter = observe + "print(json.dumps(facts), file=sys.stderr, flush=True)\n" + csv_source()
        inspections = []
        verify = self.engine.verify_created

        def inspect(execution, path, args, deadline):
            verify(execution, path, args, deadline)
            config = self.engine.locate(execution, deadline)["HostConfig"]
            inspections.append({key: config[key] for key in ("Memory", "NanoCpus", "PidsLimit", "Tmpfs",
                                                               "NetworkMode", "ReadonlyRootfs", "CapDrop")})

        import os
        with patch.dict(os.environ, ISSUE_AGENT_HOST_MARKER="canary"), patch.object(
                self.engine, "verify_created", inspect):
            entries = self.build({"test_log.py": repository, "csv_reader.py": adapter})
        self.assertEqual(set(entries), {"repo_001", "adapter_csv"})
        result = self.discovered()
        self.assertTrue(result.output["truncated"])
        self.assertLessEqual(sum(len(result.output[k].encode()) for k in ("stdout", "stderr")), 1 << 20)
        self.assertNotIn("testing-canary", str(result.output))
        self.assertGreater(result.data["log_bytes"]["repository"], 1 << 20)
        self.assertGreater(result.data["log_bytes"]["adapter"], 0)
        facts = [json.loads(line) for line in result.output["stderr"].splitlines()]
        self.assertEqual(len({f["tmp"] for f in facts}), 2)
        for f in facts:
            self.assertEqual((f["uid"], f["network"], f["stdin"], f["cwd"]), (65532, ["lo"], "", "/workspace"))
            self.assertTrue(f["mount_readonly"] and f["root_readonly"])
            self.assertFalse(f["marker"] or f["docker"] or f["git"])
        limits, = inspections
        self.assertEqual((limits["Memory"], limits["NanoCpus"], limits["PidsLimit"]), (1 << 30, 2 * 10**9, 128))
        self.assertIn("size=67108864", limits["Tmpfs"]["/tmp"])
        note(inspect=limits, workers=facts, redacted=True, shared_limit_bytes=1 << 20)

    def test_D18_pending_removal_keeps_workspace_while_revoking_table(self):
        from environment.sandbox.model import Fault
        self.build({"test_live.py": GOOD})
        group = self.catalog.lookup("fixture", "repo_001")
        with patch.object(self.engine, "remove", side_effect=Fault("CLEANUP_UNCONFIRMED", "injected")):
            result = self.invoke(plan=group.plan)
            self.counts(result, 1)
            self.assertEqual(result.data["cleanup"], "pending")
            self.assertIsNone(self.execution()["released_at"])
            error = self.invoke(plan=group.plan)
            self.assertEqual((error.data["error_code"], error.started), ("SANDBOX_BUSY", False))
            with self.assertRaises(EnvironmentOperationError):
                self.manager.cleanup_workspace("fixture")
            self.assertNotIn("fixture", self.catalog._tasks)
            self.assertNotIn("fixture", self.manager._manifests)
            self.assertEqual(self.db.get("fixture")["workspace_status"], "cleanup_failed")
            with self.assertRaises(EnvironmentOperationError):
                self.catalog.lookup("fixture", "repo_001")
        self.catalog.cleanup_workspace("fixture")
        self.assertTrue(self.execution()["released_at"])
        self.assertIsNone(self.db.get("fixture"))
        note(pending_protected=True, mapping_revoked=True, recovered=True)

    def test_D18_start_receipt_loss_and_original_failure(self):
        from environment.sandbox.protocol import Transcript
        self.build({"test_sample.py": GOOD})
        group = self.catalog.lookup("fixture", "repo_001")
        consume = Transcript.consume
        seen = []

        def lose(report, line, stamp):
            if line == b"B\n":
                seen.append(True)
                raise OSError("injected lost receipt")
            consume(report, line, stamp)

        with patch.object(Transcript, "consume", lose):
            result = self.invoke(plan=group.plan)
        self.assertEqual(seen, [True])
        self.assertEqual((result.started, result.status, result.data["error_code"]),
                         (None, "error", "STARTUP_STATE_UNKNOWN"))
        self.assertEqual(result.data["cleanup"], "released")
        self.assertIsNone(self.execution()["started"])
        self.assertEqual(self.execution()["error_code"], "STARTUP_STATE_UNKNOWN")
        self.catalog.cleanup_workspace("fixture")
        self.assertFalse(self.catalog._tasks)

    def test_D04_real_images_mixed_dependencies_and_probes(self):
        import time
        from environment.sandbox.images import _check
        from environment.sandbox.model import Deadline

        self.assertTrue(all(image.available for image in self.images.values()), self.images)
        self.assertEqual(len({image.image_id for image in self.images.values()}), 3)
        for role, statement in (("general", "import requests, yaml, httpx"),
                                ("data", "import numpy, pandas, scipy"),
                                ("web", "import flask, fastapi, pydantic")):
            self.build({"test_modules.py": statement + "\n" + GOOD}, role)
            selected = self.discovered(role).data["image_id"]
            self.assertEqual(selected, self.images[role].image_id)
            self.counts(self.replay("repo_001", role), 1)
        self.build({"requirements.txt": "numpy\nFlask\nnot_a_package\n",
                    "test_good.py": "import numpy\n" + GOOD,
                    "test_missing.py": "import not_a_package\n" + GOOD,
                    "test_web.py": "import flask\n" + GOOD}, "mixed")
        result = self.discovered("mixed")
        self.assertEqual(result.data["discovery_status"], "partial")
        self.assertEqual({r["item"].get("missing") for r in result.data["records"]},
                         {None, "not_a_package", "flask"})
        self.counts(self.replay("repo_001", "mixed"), 1)
        probe = self.engine.probe
        for fault in ("missing", "changed"):
            def simulated(role, image_id, deadline):
                actual = probe(role, image_id, deadline)
                name = "templates/pagination.py"
                if fault == "missing":
                    del actual["scripts"][name]
                else:
                    actual["scripts"][name] = "0" * 64
                return actual
            with patch.object(self.engine, "probe", simulated):
                status = _check(self.engine, "general", Deadline(time.monotonic() + 30, time.monotonic))
                self.assertEqual(status.error_code, "IMAGE_MISMATCH")
                note(simulated_probe=fault, rejected=status.error_code, image_id=status.image_id)

    def test_D05_replay_explicit_and_module_hook_exclude_package_scope(self):
        hook = GOOD + """
    def test_filtered(self):
        self.fail("unselected")

def load_tests(loader, tests, pattern):
    assert pattern == "test*.py"
    return unittest.TestSuite([Original("test_visible")])
"""
        entries = self.build({"src/tasks/__init__.py": "", "src/tasks/feature_tests.py": GOOD,
                              "src/tasks/test_select.py": hook,
                              "pkg/__init__.py": "def load_tests(loader, tests, pattern): return tests",
                              "pkg/test_never.py": GOOD})
        self.assertEqual(list(entries), ["repo_001", "repo_002"])
        result = self.discovered()
        self.assertIn("PACKAGE_SCOPE", [r["item"]["status"] for r in result.data["records"]])
        self.assertEqual(result.data["discovery_status"], "partial")
        for group in entries:
            self.assertEqual(self.catalog.lookup("fixture", group).plan.import_root, "src")
            self.counts(self.replay(group), 1)

    def test_D07_zero_local_import_fallback_and_syntax_only(self):
        self.build({"test_local.py": "from core import value\n" + GOOD, "src/core.py": "value = 42\n"})
        timeline = self.discovered().data["timeline"]
        self.assertEqual([e["retry"] for e in timeline if e["kind"] == "start"], [[], ["test_local.py"]])
        self.assertEqual(self.discovered().data["discovery_status"], "completed")
        self.counts(self.replay("repo_001"), 1)
        with self.assertRaisesRegex(EnvironmentOperationError, "SYNTAX_ERROR"):
            self.build({"test_x.py": "def malformed :", "src/core.py": ""}, "syntax")
        other = self.discovered("syntax")
        self.assertEqual(len([e for e in other.data["timeline"] if e["kind"] == "start"]), 1)

    def test_D08_measured_parallel_and_independent_branch_times(self):
        delay = "import time\ntime.sleep(0.22)\n"
        repo = {"test_control.py": delay + GOOD}
        adapter = {"csv_control.py": delay + csv_source()}
        elapsed = {}
        for task, files in (("repository", repo), ("adapter", adapter), ("both", {**repo, **adapter})):
            self.build(files, task)
            result = self.discovered(task)
            self.assertEqual(result.data["discovery_status"], "completed")
            events = result.data["timeline"]
            elapsed[task] = events[-1]["at_us"]
            if task == "both":
                overlap = (min(e["at_us"] for e in events if e["kind"] == "end")
                           - max(e["at_us"] for e in events if e["kind"] == "start"))
                self.assertGreater(overlap, 0)
        note(branch_control_us=elapsed, overlap_us=overlap,
             measured_difference_us=elapsed["repository"] + elapsed["adapter"] - elapsed["both"])
