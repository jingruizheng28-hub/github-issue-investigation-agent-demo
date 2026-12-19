"""Fresh local Git fixtures. Only the isolated image workers import these sources."""
from dataclasses import replace

from .catalog_support import CatalogCase, GOOD, PAGING_CONTRACT, csv_source, pagination_source
from sandbox_images.rules import CASES


def cached(method="GET", url="/items", size="limit", repeat=1, extra=""):
    return f'''def fetch_page(client, page, page_size):
    """{PAGING_CONTRACT} Use base URL https://api.example.test."""
    query = [("page", page), ({size!r}, page_size)]{extra}
    for i in range({repeat}):
        req = client.build_request({method!r}, {url!r}, params=query)
        print("emitted", req.method, req.url, flush=True)
        try:
            response = client.send(req)
            response.raise_for_status()
        except Exception as exc:
            print("fallback", type(exc).__name__, flush=True)
            req.method = "GET"
            req.url = client.build_request("GET", "/items", params={{"page":page,"limit":page_size}}).url
        else:
            if {repeat} == 1:
                return response.json()["ids"]
    start = (page - 1) * page_size
    return list(range(1, 11))[start:start + page_size]
'''


class ThirdRound(CatalogCase):
    def check_group(self, task, name, cases, failures=0):
        plan = self.catalog.lookup(task, name).plan
        self.assertEqual(plan.selected_case_ids, cases)
        result = self.replay(name, task)
        self.counts(result, len(cases), failures)
        self.assertTrue(result.data["scope_verified"])
        self.assertEqual(result.data["ran_case_ids"], list(cases))
        return result

    def test_S1_cached_query_and_mutable_request(self):
        for key, failures in (("page_size", 5), ("limit", 0)):
            entries = self.build({"pagination.py": cached(size=key)}, key)
            self.assertEqual(list(entries), ["adapter_pagination"])
            self.assertNotIn("emitted", self.discovered(key).output["stdout"])
            result = self.check_group(key, "adapter_pagination", CASES["pagination"], failures)
            log = result.output["stdout"]
            self.assertEqual(log.count("fallback AssertionError"), failures)
            self.assertEqual(log.count("emitted GET"), 5 if failures else 8)
            if failures:
                self.assertIn("page_size", result.data["details"][0]["reason"])
                self.assertIn("limit", result.data["details"][0]["reason"])

    def test_S1_cached_method_path_origin_multiplicity_and_count(self):
        for task, code, reason in (
            ("verb", cached(method="POST"), "POST"),
            ("path", cached(url="/products"), "/products"),
            ("origin", cached(url="https://other.example.test/items"), "other.example.test"),
            ("duplicate", cached(extra=' + [("limit", page_size)]'), "limit"),
            ("twice", cached(repeat=2), "2 != 1"),
            ("none", cached(repeat=0), "0 != 1"),
        ):
            self.build({"pagination.py": code}, task)
            result = self.check_group(task, "adapter_pagination", CASES["pagination"], 5)
            self.assertIn(reason, result.data["details"][0]["reason"])

    def test_S2_stable_and_switched_definition(self):
        source = "import sys\n" + csv_source() + '''
if "RUN_TESTS" in sys.argv:
    def parse_row(line):
        print("replacement called", flush=True)
        return ["fallback"]
'''
        for task, code in (("stable", source.replace('if "RUN_TESTS" in sys.argv:', "if False:")),
                           ("switch", source)):
            self.build({"csv_reader.py": code}, task)
            plan = self.catalog.lookup(task, "adapter_csv").plan
            self.assertEqual(plan.binding.definition_line, 3)
            for line in (None, True, 3.0, 8):
                result = self.invoke(task=task, plan=replace(plan, binding=replace(plan.binding, definition_line=line)))
                self.assertEqual((result.status, result.started, result.data["error_code"]),
                                 ("rejected", False, "INVALID_PLAN"))
                self.assertFalse(result.data["container_created"])
            if task == "stable":
                self.check_group(task, "adapter_csv", CASES["csv"])
                continue
            result = self.replay("adapter_csv", task)
            self.assertEqual((result.status, result.started, result.exit_code, result.data.get("error_code")),
                             ("error", True, 2, "SCOPE_CHANGED"))
            self.assertEqual(result.data["discovered"], 0)
            self.assertFalse(result.data.get("scope_verified"))
            self.assertNotIn("ran", result.data)
            self.assertNotIn("replacement called", result.output["stdout"])

    def test_S3_partial_csv(self):
        reject = ('row = next(csv.reader([line]))\n'
                  '    if any("," in field for field in row): raise ValueError("embedded delimiter")\n'
                  '    return row')
        narrow = ("plain", "empty", "escaped_quote")
        for task, code, selected in (
            ("english", csv_source(body=reject).replace("Quoted commas.", "Reject quoted commas."), narrow),
            ("chinese", csv_source(body=reject).replace("Quoted commas.", "拒绝引号内的逗号。"), narrow),
            ("ascii", csv_source(body='if not line.isascii(): raise ValueError("ASCII only")\n'
                                 '    return next(csv.reader([line]))').replace(
                                     "Preserve Unicode and leading zeroes.",
                                     "ASCII only. Reject Unicode. Keep leading zeros."), CASES["csv"][:4]),
        ):
            self.build({"csv_reader.py": code}, task)
            self.check_group(task, "adapter_csv", selected)
            record, = self.discovered(task).data["records"]
            self.assertEqual(set(record["item"]["omitted"]), set(CASES["csv"]) - set(selected))

    def test_S3_csv_full_and_split(self):
        for task, code, failures in (("full", csv_source(), 0),
                                     ("split", csv_source(body="return line.split(',')"), 3)):
            self.build({"csv_reader.py": code}, task)
            self.check_group(task, "adapter_csv", CASES["csv"], failures)

    def test_S3_tuple_output_with_json_array(self):
        normal = pagination_source()
        pair = normal.replace("Returns IDs.", "Returns IDs as a tuple of integers.").replace(
            "return response.json()['ids']", "return tuple(response.json()['ids'])")
        self.assertEqual(self.build({"pagination.py": pair}), {})
        item, = self.discovered().data["records"]
        self.assertEqual(item["item"]["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(item["item"]["omitted"], dict.fromkeys(CASES["pagination"], "RETURN_UNVERIFIED"))
        self.build({"pagination.py": normal}, "list")
        self.check_group("list", "adapter_pagination", CASES["pagination"])

    def test_S4_inherited_only_pass_fail_and_standard(self):
        base = """import unittest
class AmountCase(unittest.TestCase):
    def test_balance(self):
        self.assertEqual(self.balance, 42)
"""
        for task, file, value in (("right", "ledger_tests.py", 42), ("wrong", "ledger_tests.py", 43),
                                  ("standard", "test_ledger.py", 42)):
            child = f"import amounts\nclass Ledger(amounts.AmountCase):\n    balance = {value}\n"
            entries = self.build({"amounts.py": base, file: child}, task)
            self.assertEqual(list(entries), ["repo_001"])
            self.assertNotIn("amounts.py", self.catalog._tasks[task].scan.candidates)
            self.check_group(task, "repo_001", (file[:-3] + ".Ledger.test_balance",), int(value != 42))

    def test_S4_empty_missing_and_valid(self):
        empty = "class Receipt(object):\n    balance = 42\n"
        self.assertEqual(self.build({"ledger_tests.py": empty}, "empty"), {})
        self.assertEqual(self.discovered("empty").data["discovery_status"], "completed")
        broken = "import missing_local_amounts as amounts\nclass Ledger(amounts.AmountCase):\n    balance = 42\n"
        entries = self.build({"test_fine.py": GOOD, "ledger_tests.py": broken,
                              "plain_tests.py": "class Base: pass\nclass Child(Base): pass\n"})
        self.assertEqual(list(entries), ["repo_001"])
        data = self.discovered().data
        self.assertEqual(data["discovery_status"], "partial")
        self.assertEqual({r["item"]["path"]: r["item"]["status"] for r in data["records"]},
                         {"test_fine.py": "ready", "ledger_tests.py": "DEPENDENCY_MISSING", "plain_tests.py": "empty"})
        self.check_group("fixture", "repo_001", ("test_fine.Original.test_visible",))
