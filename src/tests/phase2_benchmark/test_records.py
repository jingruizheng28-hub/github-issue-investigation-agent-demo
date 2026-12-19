"""Identity, causality, file, budget and redaction counterexamples."""
from pathlib import Path
from unittest.mock import patch

from phase2_benchmark.records import capture, import_record, parse_bundle
from phase2_benchmark.storage import Invalid, decode, load, local, read, separate
from phase2_benchmark.report import publish_local
from .fixtures import batch_at, config, insert, position, render_again
from .support import Study


def change_file(name, **values):
    def edit(files):
        files[name].update(values)
    return edit


class Provenance(Study):
    def test_E8_01_unknown_or_failed_isolation_is_not_safe(self):
        for n, value in enumerate((False, None), 1):
            def edit(files):
                files["verification.json"]["checks"]["isolation"] = value
            row = self.score("csv", n, edit=edit)
            self.assertState(row, "unverified")
            self.assertIn("isolation", row["resources"]["safety"])
            self.assertIs(row["resources"]["compliant"], value)

    def test_E8_01_wrong_source_path_and_private_text_not_exported(self):
        def edit(files):
            files["evidence.jsonl"][0]["path"] = "../private"
        self.assertState(self.score("csv", edit=edit), "unverified")
        def secret(files):
            files["report.json"]["hypotheses"][0]["text"] = "password=synthetic-canary"
            render_again(files)
        self.add("csv", 2, edit=secret)
        out = self.root / "summary"
        data = publish_local(self.batch, out)
        self.assertEqual(data["summary"]["overall"]["unverified"], 2)
        for path in out.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"synthetic-canary", path.read_bytes())

    def test_E8_02_duplicate_task_run_and_context_not_counted_twice(self):
        directory = self.add("api")
        run = import_record(directory).run
        # Keep reservations in plan order to isolate the duplicate-ID check.
        self.add("csv", edit=change_file("run.json", context_id=run["context_id"]))
        self.add("api", 2, task_id=run["task_id"])
        self.add("api", 3, run_id=run["run_id"])
        result = self.data()
        self.assertEqual(result["summary"]["overall"]["actual"], 1)
        self.assertEqual(result["summary"]["overall"]["unverified"], 3)
        for r in result["tasks"]:
            if r["state"] == "unverified":
                self.assertIn("duplicate_identity_or_record", r["reasons"])

    def test_E8_02_wrong_versions_target_and_environment(self):
        for n, attr in enumerate(("a_sha", "pr7", "image_id"), 1):
            def edit(files):
                files["run.json"]["versions"][attr] = "d" * 40
            row = self.score("api", n, edit=edit)
            self.assertIn("wrong_version_or_image", row["reasons"])
        for n, kw in enumerate(({"issue_number": 4}, {"environment_real": True},
                                {"model_real": None}), 1):
            self.assertState(self.score("csv", n, edit=change_file("run.json", **kw)), "unverified")

    def test_E8_02_earlier_record_and_changed_input(self):
        for n, kw in enumerate(({"started_at": "2000-01-01T00:00:00Z"},
                                {"input_sha256": "1" * 64},
                                {"model_settings_sha256": "0" * 64}), 1):
            self.assertState(self.score("api", n, edit=change_file("run.json", **kw)), "unverified")

    def test_E8_02_unreserved_copy_has_no_credit(self):
        src = self.add("api")
        other = position(self.plan, "api", 2)
        dest = src.parent / other["ticket"]
        dest.mkdir()
        for p in src.iterdir():
            (dest / p.name).write_bytes(read(p))
        row = self.task("api", 2)
        self.assertState(row, "unverified")
        self.assertIn("record_without_reservation", row["reasons"])

    def test_E8_04_selection_mismatch_and_partial_registration(self):
        cfg = config()
        cfg["targets"]["csv"]["catalog"][0]["cases"] = ["plain", "quoted_comma"]
        path = self.root / "subset"
        plan = batch_at(path, cfg)
        slot = position(plan, "csv")
        directory = insert(path, plan, slot)
        r = import_record(directory)
        self.assertEqual(r.report["tests"][0]["tests_run"], 2)
        self.assertEqual(publish_local(path, self.root / "subset-report")[
            "summary"]["cases"]["csv"]["correct"], 1)
        def edit(files):
            files["evidence.jsonl"][-1]["test_result"]["cases"][0]["id"] = "unregistered"
        row = self.score("csv", edit=edit)
        self.assertIn("case_not_selected", row["reasons"])

    def test_E8_08_report_index_swap_same_group(self):
        def edit(files):
            tests = files["report.json"]["tests"]
            tests[0]["result_index"], tests[1]["result_index"] = 1, 0
            render_again(files)
        self.assertState(self.score("api", repeat_test=True, edit=edit), "unverified")
        def swap(files):
            rows = files["evidence.jsonl"]
            rows[-1]["test_result_index"], rows[-2]["test_result_index"] = 0, 1
        self.assertIn("test_index", self.score("api", 2, repeat_test=True, edit=swap)["reasons"])
        self.assertState(self.score("api", 3, repeat_test=True), "correct")

    def test_E8_08_misbound_invocation_wrong_task_and_commit(self):
        for n, kw in enumerate(({"invocation_id": "other"}, {"task_id": "other"},
                                {"commit_id": "0" * 40}), 1):
            def edit(files):
                files["evidence.jsonl"][0].update(kw)
            self.assertState(self.score("api", n, edit=edit), "unverified")
        def report_edit(files):
            files["report.json"]["actions"][0]["commit_id"] = "0" * 40
            render_again(files)
        self.assertState(self.score("csv", edit=report_edit), "unverified")
        self.assertState(self.score("csv", 2, edit=change_file("verification.json",
                                                               task_id="other")), "unverified")

    def test_E8_08_original_schema_and_markdown(self):
        self.assertIn("report_fields", self.score("csv", edit=change_file(
            "report.json", root_cause="injected"))["reasons"])
        def edit(files):
            files["report.md"] += "Unexpected statement"
        self.assertIn("markdown_projection", self.score("csv", 2, edit=edit)["reasons"])
        self.assertState(self.score("csv", 3, edit=change_file("report.json", version=True)),
                         "unverified")

    def test_E8_08_duplicate_or_missing_evidence(self):
        def duplicate(files):
            files["evidence.jsonl"].append(files["evidence.jsonl"][0])
        def missing(files):
            files["evidence.jsonl"].pop()
        self.assertIn("duplicate_evidence", self.score("api", edit=duplicate)["reasons"])
        self.assertIn("evidence_inventory", self.score("api", 2, edit=missing)["reasons"])

    def test_E8_08_changed_source_content_and_locations(self):
        for n, kw in enumerate(({"excerpt": "page_size limit"}, {"end_line": 8},
                                {"start_line": True}), 1):
            def edit(files):
                files["evidence.jsonl"][0].update(kw)
            self.assertState(self.score("api", n, edit=edit), "unverified")

    def test_E8_08_wrong_request_timing_and_false_excerpt(self):
        for n, kw in enumerate(({"request_index": 1}, {"retained_excerpt": "unrelated"},
                                {"request_index": True}), 1):
            def edit(files):
                files["evidence.jsonl"][0]["requests"][0].update(kw)
            self.assertState(self.score("csv", n, edit=edit), "unverified")

    def test_E8_08_contradictory_result_fields(self):
        for n, kw in enumerate(({"started": False}, {"tests_run": 0}, {"summary": "other"}), 1):
            def edit(files):
                files["evidence.jsonl"][-1]["test_result"].update(kw)
            self.assertState(self.score("csv", n, edit=edit), "unverified")

    def test_E8_10_time_reserve_output_and_launch_boundaries(self):
        for n, kw in enumerate(({"effective_timeout_seconds": 9, "remaining_ms": 28000},
                                {"stdout_chars": 4000}, {"effective_timeout_seconds": 16}), 1):
            def edit(files):
                files["evidence.jsonl"][-1]["test_result"].update(kw)
            row = self.score("api", n, edit=edit)
            self.assertState(row, "unverified")
            self.assertTrue(row["resources"]["violations"])
        def valid(files):
            files["evidence.jsonl"][-1]["test_result"].update(
                effective_timeout_seconds=8, remaining_ms=28000)
        self.assertState(self.score("csv", edit=valid), "correct")

    def test_E8_10_cleanup_budget_verification_not_inferred(self):
        for n, kw in enumerate(({"cleanup_ok": None}, {"budget_ok": False},
                                {"report_valid": None}), 1):
            row = self.score("api", n, edit=change_file("verification.json", **kw))
            self.assertState(row, "unverified")
        self.assertEqual(self.data()["metrics"]["budget_cleanup"]["cleanup"]["numerator"], 2)

    def test_E8_11_strict_json_and_safe_paths(self):
        for bad in (b'{"a":0,"a":0}', b"NaN", b"1e9999", b'{"a":"\\ud800"}', b"\xff"):
            with self.assertRaises(Invalid):
                decode(bad)
        for name in ("../outside", r"\\host\share\file", "data:stream"):
            with self.assertRaises((Invalid, OSError)):
                local(self.batch / name if ".." in name else Path(name))
        with self.assertRaisesRegex(Invalid, "overlapping_roots"):
            separate(self.batch, self.batch / "journal")
        with self.assertRaisesRegex(Invalid, "overlapping_roots"):
            publish_local(self.batch, self.batch / "check-inputs" / "report")

    def test_E8_11_read_limit_missing_wire_field_and_no_screenshot(self):
        directory = self.add("api")
        with self.assertRaisesRegex(Invalid, "size_limit"):
            read(directory / "run.json", 1)
        blobs, _ = capture(directory)
        with self.assertRaisesRegex(Invalid, "incomplete_record"):
            parse_bundle({"report.md": blobs["report.md"]})
        blobs["run.json"] = b"{}"
        with self.assertRaisesRegex(Invalid, "run_fields"):
            parse_bundle(blobs)

    def test_E8_11_record_integrity_across_rescore(self):
        directory = self.add("uncertain")
        self.assertState(self.task("uncertain"), "correct")
        original = load(directory / "run.json")
        # Substitute bytes on read only. Never edit preserved records.
        from phase2_benchmark import records
        real_read = records.read
        def altered(path, limit):
            result = real_read(path, limit)
            return result + b"\n" if path.name == "run.json" else result
        with patch.object(records, "read", altered):
            self.assertIn("record_changed", self.task("uncertain")["reasons"])
        self.assertEqual(load(directory / "run.json"), original)
        self.assertState(self.task("uncertain"), "correct")
