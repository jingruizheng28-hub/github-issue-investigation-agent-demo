"""Real local Docker checks for first-review counterexamples and their positive controls."""
import time
from unittest.mock import patch

from sandbox_images.rules import CASES

from .catalog_support import (GOOD, CatalogCase, EnvironmentOperationError, csv_source,
                              pagination_source, scan)
from .support import note


TWO = GOOD + """    def test_other(self):
        self.fail("outside the smoke subset")
"""
TRIM = "return [str(int(v)) if v.isdigit() else v for v in next(csv.reader([line]))]"
WIRE = "Response JSON: ids array."


class ReviewDocker(CatalogCase):
    def checked(self, task, group, count, failures=0):
        plan = self.catalog.lookup(task, group).plan
        result = self.replay(group, task)
        self.counts(result, count, failures)
        self.assertTrue(result.data["scope_verified"])
        self.assertEqual(result.data["ran_case_ids"], list(plan.selected_case_ids))
        return result

    def test_R1_custom_and_nested_suites_excluded_locally(self):
        smoke = TWO + """
class SmokeSuite(unittest.TestSuite):
    def run(self, result, debug=False):
        selected = [case for case in self if case._testMethodName == "test_visible"]
        return unittest.TestSuite(selected).run(result, debug)

def load_tests(loader, tests, pattern):
    return SmokeSuite(loader.loadTestsFromTestCase(Original))
"""
        swap = smoke.replace('case for case in self if case._testMethodName == "test_visible"',
                             'Original("test_other")').replace("SmokeSuite(loader.loadTestsFromTestCase(Original))",
                                                               'SmokeSuite([Original("test_visible")])')
        normal = TWO + """
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([unittest.TestSuite([Original("test_visible"), Original("test_visible")])])
"""
        entries = self.build({"test_smoke.py": smoke, "test_change.py": swap,
                              "test_nested.py": swap.replace("return SmokeSuite(", "return unittest.TestSuite([SmokeSuite(")
                              .rstrip() + "])\n", "test_default.py": TWO, "test_hook.py": normal})
        result = self.discovered()
        self.assertEqual(result.data["discovery_status"], "partial")
        rejected = {r["item"]["path"]: r["item"]["status"] for r in result.data["records"]
                    if r["item"]["status"] != "ready"}
        self.assertEqual(rejected, dict.fromkeys(("test_smoke.py", "test_change.py", "test_nested.py"),
                                                  "SCOPE_ERROR"))
        self.assertEqual(set(entries), {"repo_001", "repo_002"})
        self.checked("fixture", "repo_001", 2, 1)
        self.checked("fixture", "repo_002", 2)

    def test_R1_runtime_identity_and_multiplicity_are_not_load_counts(self):
        # The wrapper is standard. Only startTest reveals a different execution.
        for task, body, selected, actual, exit_code in (
            ("short", "return result if self._testMethodName == 'test_other' else super().run(result)",
             ("test_visible", "test_other"), ["test_visible"], 0),
            ("swap", "return unittest.TestCase.run(Original('test_other'), result)",
             ("test_visible",), ["test_other"], 1),
            ("twice", "super().run(result)\n        return super().run(result)",
             ("test_visible",), ["test_visible", "test_visible"], 0),
        ):
            src = TWO + f"""
    def run(self, result=None):
        {body}

def load_tests(loader, tests, pattern):
    return unittest.TestSuite(Original(name) for name in {selected!r})
"""
            self.build({"test_change.py": src}, task)
            result = self.replay("repo_001", task)
            self.assertEqual((result.status, result.started, result.exit_code, result.data.get("error_code")),
                             ("error", True, exit_code, "SCOPE_CHANGED"), result)
            self.assertFalse(result.data["scope_verified"])
            self.assertEqual(result.data["discovered"], len(selected))
            self.assertEqual(result.data["ran"], len(actual))
            self.assertEqual(result.data["ran_case_ids"], ["test_change.Original." + n for n in actual])
            if task == "swap":
                self.assertIn("outside the smoke subset", result.data["details"][0]["reason"])

    def test_R1_custom_replay_cannot_change_execution(self):
        code = GOOD + """
import sys
class Changed(unittest.TestSuite):
    def run(self, result, debug=False):
        raise AssertionError("must not run")

def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Changed(tests)]) if "RUN_TESTS" in sys.argv else tests
"""
        self.build({"test_change.py": code})
        result = self.replay("repo_001")
        self.assertEqual((result.status, result.started, result.data.get("error_code")),
                         ("error", True, "SCOPE_CHANGED"))
        self.assertNotIn("ran", result.data)

    def test_R1_setup_failures_and_subtests_have_separate_scope(self):
        code = """import unittest
class A(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise unittest.SkipTest("class setup")
    def test_a(self): pass
    def test_b(self): pass

class B(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise RuntimeError("class setup")
    def test_c(self): pass

@unittest.skip("class decorator")
class C(unittest.TestCase):
    def test_d(self): pass

class D(unittest.TestCase):
    def test_e(self):
        with self.subTest(i=0): self.assertTrue(True)
        with self.subTest(i=1): self.skipTest("one part")
"""
        self.build({"test_fixtures.py": code})
        result = self.replay("repo_001")
        data = result.data
        self.assertEqual((result.status, result.exit_code, data["discovered"], data["ran"]),
                         ("completed", 1, 5, 2), result)
        self.assertTrue(data["scope_verified"])
        self.assertEqual([(e["category"], e["start"], e["count"]) for e in data["fixture_omissions"]],
                         [("fixtures_skipped", 0, 2), ("errors", 2, 1)])
        self.assertEqual((data["fixtures_skipped"], data["errors"], data["skipped"], data["partial"],
                          data["subtests_skipped"], data["subtests_passed"]), (1, 1, 1, 1, 1, 1))
        for task, exc, code in (("module-skip", "unittest.SkipTest", 0), ("module-error", "ValueError", 1)):
            self.build({"test_fixture.py": TWO + f"\ndef setUpModule(): raise {exc}('setup')\n"}, task)
            result = self.replay("repo_001", task)
            self.assertEqual((result.status, result.exit_code, result.data["ran"]), ("completed", code, 0))
            self.assertTrue(result.data["scope_verified"])
            self.assertEqual(result.data["fixture_omissions"][0]["count"], 2)
            if not code:
                self.assertEqual(result.data["reason"], "ALL_SKIPPED")

    def test_R1_same_count_changed_after_the_preview(self):
        case = "import unittest\nclass Full(unittest.TestCase):\n" + "".join(
            f"    def test_{i:03}(self): pass\n" for i in range(1, 112))
        case += """
    def run(self, result=None):
        if self._testMethodName == 'test_111':
            return unittest.TestCase.run(Full('test_110'), result)
        return super().run(result)
"""
        self.build({"test_full.py": case})
        result = self.replay("repo_001")
        self.assertEqual((result.status, result.exit_code, result.data["error_code"]), ("error", 0, "SCOPE_CHANGED"))
        self.assertEqual((result.data["discovered"], result.data["ran"], len(result.data["test_ids"])), (111, 111, 100))
        self.assertEqual(result.data["ran_case_ids"][-2:], ["test_full.Full.test_110"] * 2)

    def test_R2_supported_origin_sort_results_and_mandatory_limit(self):
        default = pagination_source()
        host = default.replace('"/items"', '"https://api.example.test/items"').replace(
            "Short last page.", "Short last page. Use base URL https://api.example.test.")
        sort = default.replace('"limit": page_size', '"limit": page_size, "sort": "asc"').replace(
            "Query: page, limit.", "Query: page, limit, sort. Always request sort=asc.")
        objects = default.replace(" " + WIRE, "").replace(
            "Returns IDs.", "Response contains results as objects with id. Returns IDs.").replace(
            "response.json()['ids']", "[row['id'] for row in response.json()['results']]")
        for task, code, failures in (
            ("host", host, 0), ("sort", sort, 0), ("objects", objects, 0),
            ("missing", host.replace('"limit": page_size', '"page_size": page_size'), 5),
            ("bad-sort", sort.replace('"sort": "asc"', '"sort": "desc"'), 5),
        ):
            entries = self.build({"pagination.py": code}, task)
            self.assertEqual(list(entries), ["adapter_pagination"])
            spec = self.catalog.lookup(task, "adapter_pagination").plan.binding.pagination
            self.assertEqual(spec.response, "results" if task == "objects" else "ids")
            self.assertEqual(spec.sort, "asc" if task in ("sort", "bad-sort") else "")
            self.assertEqual(spec.origin, "https://api.example.test" if task in ("host", "missing") else "")
            result = self.checked(task, "adapter_pagination", 5, failures)
            if failures:
                self.assertIn("limit" if task == "missing" else "desc", result.data["details"][0]["reason"])

    def test_R2_absent_or_incompatible_wire_contracts_are_explained(self):
        # The round-one docstring specifies the function output only.
        source = pagination_source()
        old = source.replace(" " + WIRE, "")
        variants = {
            "plain": (old, "RESPONSE_UNVERIFIED"),
            "host": (old.replace('"/items"', '"https://api.example.test/items"').replace(
                "Short last page.", "Short last page. Use base URL https://api.example.test."), "RESPONSE_UNVERIFIED"),
            "sort": (old.replace('"limit": page_size', '"limit": page_size, "sort": "asc"').replace(
                "Query: page, limit.", "Query: page, limit, sort. Always request sort=asc."), "RESPONSE_UNVERIFIED"),
            "unknown": (source.replace(WIRE, "Response JSON: objects."), "RESPONSE_UNVERIFIED"),
            "conflict": (source.replace(WIRE, WIRE + " Response contains results as objects with id."),
                         "RESPONSE_UNVERIFIED"),
            "cursor": (source.replace("page, limit.", "page, limit, cursor."), "QUERY_UNVERIFIED"),
            "unspecified": (source.replace("page, limit.", "page, limit, sort."), "SORT_UNVERIFIED"),
        }
        module = "".join(code.replace("fetch_page", name) for name, (code, _) in variants.items())
        self.assertEqual(self.build({"pagination.py": "raise RuntimeError('no viable entry')\n" + module}), {})
        data = self.discovered().data
        self.assertEqual(data["discovery_status"], "completed")
        self.assertEqual(len(data["records"]), len(variants))
        for record in data["records"]:
            item = record["item"]
            self.assertEqual(item["status"], "INSUFFICIENT_EVIDENCE")
            self.assertEqual(item["omitted"], dict.fromkeys(CASES["pagination"], variants[item["function"]][1]))

    def test_R2_leading_zero_removal_is_not_preservation(self):
        for task, clause in (("cn", "保留中文。去掉前导零。"), ("en", "Preserve Unicode. Strip leading zeroes from numeric fields."),
                             ("noun", "Preserve Unicode. Leading zeroes."), ("unknown", "Preserve Unicode."),
                             ("conflict", "Preserve Unicode and leading zeros. Remove leading zeros.")):
            code = csv_source(body=TRIM).replace("Preserve Unicode and leading zeroes.", clause)
            self.build({"csv_reader.py": code}, task)
            plan = self.catalog.lookup(task, "adapter_csv").plan
            self.assertEqual(plan.selected_case_ids, CASES["csv"][:4])
            record, = self.discovered(task).data["records"]
            self.assertEqual(record["item"]["omitted"], {"mixed": "INSUFFICIENT_EVIDENCE"})
            self.checked(task, "adapter_csv", 4)
        for task, clause in (("keep", "保留中文。保留前导零。"), ("lie", "Preserve Unicode and leading zeroes.")):
            code = csv_source(body=TRIM if task == "lie" else None).replace("Preserve Unicode and leading zeroes.", clause)
            self.build({"csv_reader.py": code}, task)
            self.checked(task, "adapter_csv", 5, int(task == "lie"))

    def test_R3_real_imports_have_separate_owners(self):
        imports = """import templates, scope, adapters, rules
from templates import DEFAULT_DELIMITER
from scope import region
for mod in (templates, scope, adapters, rules):
    assert mod.__file__.startswith("/workspace/"), mod.__file__
    print(mod.__file__, flush=True)
assert (region(), adapters.name, rules.name) == ('cn', 'adapter', 'rule')
"""
        files = {"templates/__init__.py": 'DEFAULT_DELIMITER = ","\n',
                 "templates/csv_row.py": "raise RuntimeError('untrusted template')",
                 "_issue_agent_runtime/__init__.py": "raise RuntimeError('shadow runtime')",
                 "scope.py": "def region(): return 'cn'\n",
                 "adapters.py": "name='adapter'\n", "rules.py": "name='rule'\n",
                 "csv_reader.py": imports + csv_source(body="return next(csv.reader([line], delimiter=DEFAULT_DELIMITER))"),
                 "test_region.py": imports + GOOD.replace("self.assertTrue(True)", "self.assertEqual(region(), 'cn')")}
        entries = self.build(files)
        self.assertEqual(set(entries), {"adapter_csv", "repo_001"})
        discovered = self.discovered()
        for name in ("templates/__init__.py", "scope.py", "adapters.py", "rules.py"):
            self.assertEqual(discovered.output["stdout"].count("/workspace/" + name), 2)
        for group, count in (("repo_001", 1), ("adapter_csv", 5)):
            result = self.checked("fixture", group, count)
            for name in ("templates/__init__.py", "scope.py", "adapters.py", "rules.py"):
                self.assertIn("/workspace/" + name, result.output["stdout"])
            if group == "adapter_csv":
                self.assertTrue(all(s.startswith("_issue_agent_runtime.templates.csv_row.Csv.")
                                    for s in result.data["test_ids"]))

    def test_R5_timely_receipt_survives_slow_client_teardown(self):
        self.manager._usable = lambda _: 4.5
        real = self.engine.start
        times = {}

        def slow_teardown(cid, report, startup, end):
            real(cid, report, startup, end)
            self.assertTrue(report.final and report.exited and report.events.final)
            self.assertLessEqual(report.final_at, report.exited_at)
            self.assertLess(report.exited_at, end.end)
            delay = max(0.09, end.end + 0.09 - end.clock())
            times.update(receipt_margin_ms=round((end.end - report.exited_at) * 1000, 3),
                         injected_after_return_ms=round(delay * 1000, 3))
            time.sleep(delay)
            times.update(client_past_deadline_ms=round((end.clock() - end.end) * 1000, 3))

        files = {"test_a.py": GOOD, "test_b.py": "import time\ntime.sleep(20)", "csv_reader.py": csv_source()}
        with patch.object(self.engine, "start", slow_teardown):
            entries = self.build(files)
        result = self.discovered()
        note(injected="delay only after Docker.start and both receipts", **times)
        self.assertEqual((result.status, result.data["discovery_status"], result.exit_code),
                         ("completed", "partial", 0), result)
        self.assertEqual(set(entries), {"repo_001", "adapter_csv"})
        self.assertGreater(times["client_past_deadline_ms"], 0)
        self.assertLess(result.data["receipt_ms"]["exit"], 3600)
        self.assertGreater(result.data["timings_ms"]["client_teardown"], 0)
        self.assertEqual(result.data["cleanup"], "released")
        self.checked("fixture", "adapter_csv", 5)

    def test_R6_explicit_async_external_and_controlled_empty(self):
        async_case = GOOD.replace("unittest.TestCase", "unittest.IsolatedAsyncioTestCase").replace(
            "def test_visible", "async def test_visible")
        external = "import api_base\n" + GOOD.replace("unittest.TestCase", "api_base.BaseCase")
        base = "import unittest\nclass BaseCase(unittest.TestCase): pass\n"
        files = {"payment_tests.py": async_case, "invoice_test.py": external, "api_base.py": base,
                 "test_payment.py": async_case, "nothing_tests.py": "class Plain(object):\n    def test_no(self): pass\n",
                 "broken_test.py": "import not_a_fixture_dependency\n" + external}
        entries = self.build(files)
        self.assertEqual(set(entries), {"repo_001", "repo_002", "repo_003"})
        discovered = self.discovered()
        self.assertEqual(discovered.data["discovery_status"], "partial")
        records = {r["item"]["path"]: r["item"]["status"] for r in discovered.data["records"]}
        self.assertEqual(records, {"payment_tests.py": "ready", "invoice_test.py": "ready",
                                   "test_payment.py": "ready", "nothing_tests.py": "empty",
                                   "broken_test.py": "DEPENDENCY_MISSING"})
        self.assertNotIn("api_base.py", self.catalog._tasks["fixture"].scan.candidates)
        for group in entries:
            self.checked("fixture", group, 1)
        self.assertEqual(self.build({"nothing_tests.py": files["nothing_tests.py"]}, "empty-base"), {})
        self.assertEqual(self.discovered("empty-base").data["discovery_status"], "completed")
        with self.assertRaisesRegex(EnvironmentOperationError, "DEPENDENCY_MISSING"):
            self.build({"broken_test.py": files["broken_test.py"]}, "bad-base")
        self.assertEqual(self.discovered("bad-base").data["discovery_status"], "failed")

    def test_observation_D05_unicode_and_ascii_controls(self):
        source = GOOD + "    def test_分页(self):\n        self.assertTrue(True)\n"
        with self.assertRaisesRegex(EnvironmentOperationError, "SCOPE_ERROR"):
            self.build({"test_billing.py": source}, "unicode")
        self.assertEqual(self.discovered("unicode").data["discovery_status"], "failed")
        self.build({"test_billing.py": source.replace("分页", "paging")}, "ascii")
        self.checked("ascii", "repo_001", 2)

    def test_observation_D04_prefix_before_199_and_201_ms(self):
        files = {"test_api.py": "import flask\n" + GOOD, "csv_util.py": "VALUE=1\n"}
        original, parse = scan.prescan, scan.parse_batch
        for ms in (199, 201):
            now = [0.0]

            def clocked(*args, **kwargs):
                return original(*args, **{**kwargs, "clock": lambda: now[0]})

            def step(*args, **kwargs):
                facts = parse(*args, **kwargs)
                now[0] = ms / 1000
                return facts

            task = "clock-" + str(ms)
            with patch.dict(self.catalog._build.__globals__, prescan=clocked), patch.object(scan, "parse_batch", step):
                self.build(files, task)
            record = self.catalog._tasks[task].scan
            self.assertEqual(record.stats["ast_ms"], ms)
            self.assertEqual(record.stats["image_role"], "web")
            self.assertEqual(record.dependencies.get("flask"), "test_api.py")
            self.checked(task, "repo_001", 1)
