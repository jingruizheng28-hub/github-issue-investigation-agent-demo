"""Bounded contract extraction and internal plan checks, without importing targets."""
from dataclasses import replace
import unittest

from .catalog_support import CSV_CONTRACT, csv_source, pagination_source
from .support import note
from environment.discovery.events import adapter_binding, validate_item
from environment.discovery.structure import extract
from environment.sandbox.model import ExecutionPlan, Fault, RUN_TESTS, validate
from sandbox_images.rules import CASES, eligibility


def facts(source):
    target, = extract(source.encode())["functions"]
    return target


class ContractChecks(unittest.TestCase):
    def test_S2_line_requires_verified_source_and_exact_integer(self):
        target = facts(csv_source())
        job = dict(path="records.py", name="records", sha256="a" * 64)
        item = dict(path=job["path"], function=target["name"], line=target["line"], status="ready",
                    stage="complete", template="csv", cases=list(CASES["csv"]), count=5, sha256=job["sha256"],
                    omitted={}, mapping={"text": "line"})
        validate_item(item, job, "adapter", target)
        binding = adapter_binding(item, job, target)
        plan = ExecutionPlan((), "adapter_csv", "builtin_template", binding, relative_path=job["path"],
                             selected_case_ids=CASES["csv"], source_hash=job["sha256"])
        image = "sha256:" + "1" * 64
        self.assertEqual(validate("a", RUN_TESTS, image, plan, 15), 15)
        for value in (None, True, 0, -1, 2.0, "2", 2 ** 31):
            with self.assertRaises(Fault) as error:
                validate("a", RUN_TESTS, image, replace(plan, binding=replace(binding, definition_line=value)), 15)
            self.assertTrue(error.exception.rejected)
            with self.assertRaises(ValueError):
                validate_item(dict(item, line=value), job, "adapter", dict(target, line=value))
        for override in (dict(line=3), dict(sha256="b" * 64), dict(path="other.py"), dict(function="other")):
            with self.assertRaises(ValueError):
                adapter_binding(dict(item, **override), job, target)
        note(valid_line=binding.definition_line, invalid_types_or_ranges=7, mismatched=4)

    def test_S3_conflicts_do_not_depend_on_promise_order(self):
        for phrase, removed in (
            ("Quoted commas are not supported.", {"quoted_comma", "mixed"}),
            ("拒绝引号内的逗号。", {"quoted_comma", "mixed"}),
            ("ASCII-only.", {"mixed"}), ("不支持中文。", {"mixed"}),
            ("Reject escaped double quotes.", {"escaped_quote", "mixed"}),
            ("Discard trailing empty fields.", {"mixed"}),
            ("Do not preserve middle empty fields.", {"empty"}),
        ):
            for doc in (phrase + " " + CSV_CONTRACT, CSV_CONTRACT + " " + phrase):
                target = facts(csv_source().replace(CSV_CONTRACT, doc))
                expected = [x for x in CASES["csv"] if x not in removed]
                self.assertEqual(eligibility({}, target), ("csv", expected, None), doc)
                note(doc=doc, clues=target["clues"], selected=expected)

    def test_S3_mentions_and_partial_documents_are_not_promises(self):
        for phrase in ("Quoted commas?", "Example of quoted commas", "May support quoted commas",
                       "Detect quoted commas and report errors"):
            target = facts(csv_source().replace("Quoted commas", phrase))
            self.assertEqual(eligibility({}, target)[1], ["plain", "empty", "escaped_quote"])
        for text in ("Support quoted commas", "允许引号内的逗号"):
            self.assertEqual(eligibility({}, facts(csv_source().replace("Quoted commas", text)))[1],
                             list(CASES["csv"]))
        for size in (4096, 4097):
            target = facts(csv_source().replace(CSV_CONTRACT, CSV_CONTRACT.ljust(size)))
            self.assertEqual(bool(eligibility({}, target)[1]), size == 4096)
            note(size=size, clues=target["clues"])

    def test_S3_output_shape_independent_of_wire_format(self):
        source = pagination_source()
        for clause in ("Returns IDs as a tuple.", "Returns IDs. Output is a tuple.", "返回整数元组。",
                       "Returns IDs. Does not return a list.", "Yields IDs.", "Returns IDs or None."):
            target = facts(source.replace("Returns IDs.", clause))
            self.assertIn("response_ids", target["clues"])
            self.assertEqual(eligibility({}, target), ("pagination", [], "RETURN_UNVERIFIED"))
            note(clause=clause, clues=target["clues"])
        for form in ("tuple[int, ...]", "list[str]", "'Tuple[int, ...]'"):
            target = facts(source.replace("page_size):", "page_size) -> " + form + ":"))
            self.assertEqual(eligibility({}, target)[2], "RETURN_UNVERIFIED")
        for clause in ("Returns IDs.", "Returns a list of integer IDs.", "返回商品 ID 列表。"):
            target = facts(source.replace("Returns IDs.", clause))
            self.assertEqual(eligibility({}, target)[1], list(CASES["pagination"]))
        for contrary in ("Zero-based.", "Descending IDs.", "Reject limit.", "No JSON response."):
            target = facts(source.replace("Returns IDs.", "Returns IDs. " + contrary))
            self.assertEqual(eligibility({}, target)[1], [])
