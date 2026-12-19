"""Import boundaries. These tests never create or dispatch a real investigation."""
from phase2_benchmark.engine import blocks_successor
from phase2_benchmark.plan import prepare
from phase2_benchmark.report import build, publish_local
from phase2_benchmark.samples import export_sample
from phase2_benchmark.storage import Invalid, read

from .fixtures import batch_at, config, insert, position, render_again
from .support import Study


class Provenance(Study):
    def test_E8_01_exported_repository_cannot_receive_a_private_plan_or_result(self):
        exported = self.root / "opaque"
        export_sample("csv", exported)
        for target in (exported / "labels", exported / "repo" / "notes"):
            with self.assertRaises(Invalid):
                prepare(target)
            with self.assertRaises(Invalid):
                publish_local(self.batch, target)
            self.assertFalse(target.exists())

    def test_E8_02_unknown_status_is_not_proof_of_start(self):
        for i, status in enumerate((None, "unknown"), 1):
            def edit(files):
                files["run.json"]["status"] = status
            row = self.score("api", i, edit=edit)
            self.assertState(row, "unverified")
            self.assertIsNone(row["actual"])
        summary = self.data()["summary"]["overall"]
        self.assertEqual(summary["actual"], 0)
        self.assertEqual(summary["start_unknown"], 2)

    def test_E8_02_cannot_deny_start_after_usage(self):
        def edit(files):
            files["run.json"].update(status="not_started", stop_reason=None)
        row = self.score("api", edit=edit)
        self.assertState(row, "unverified")
        self.assertIsNone(row["actual"])
        self.assertIn("start_usage_conflict", row["reasons"])

    def test_E8_02_duplicate_chain_cannot_restore_disputed_id(self):
        self.add("api", 1, task_id="first", run_id="one")
        self.add("api", 2, task_id="first", run_id="two")
        self.add("api", 3, task_id="third", run_id="two")
        outcomes = self.data()["summary"]["cases"]["api"]
        self.assertEqual(outcomes["actual"], 1)
        self.assertEqual(outcomes["unverified"], 2)

    def test_E8_03_pr3_qualified_cases_are_preserved_at_both_ends(self):
        cfg = config()
        path = self.root / "qualified"
        for case, prefix in (("api", "check_pagination.CatalogPaginationTests."),
                             ("environment", "test_exporter.ExportTests.")):
            reg = cfg["targets"][case]["catalog"][0]
            reg["cases"] = [prefix + k for k in reg["cases"]]
        plan = batch_at(path, cfg)
        for name in ("api", "environment"):
            selected = cfg["targets"][name]["catalog"][0]["cases"]
            def edit(files):
                line = files["evidence.jsonl"][-1]
                detail = line["test_result"]
                for case_id, actual in zip(selected, detail["cases"], strict=True):
                    actual["id"] = case_id
                    detail["summary"] = detail["summary"].replace(
                        case_id.rsplit(".", 1)[-1], case_id)
                line["requests"][0]["retained_diagnostic"] = detail["summary"]
                files["report.json"]["tests"][0]["summary"] = detail["summary"]
                from .fixtures import refresh_test_fixture
                refresh_test_fixture(files)
                render_again(files)
            insert(path, plan, position(plan, name), edit=edit)
            row = next(r for r in build(path)["tasks"] if r["case"] == name)
            self.assertState(row, "correct")
            test = next(piece["test"] for piece in row["pieces"].values() if "test" in piece)
            self.assertEqual(set(test["cases"]), set(selected))

    def test_E8_03_untrusted_class_and_ambiguous_case_alias_block_plan(self):
        for index, ids in enumerate((
                ["other.Test.test_first_page", "test_second_page"],
                ["test_first_page", "check_pagination.CatalogPaginationTests.test_first_page",
                 "test_second_page"])):
            cfg = config()
            cfg["targets"]["api"]["catalog"][0]["cases"] = ids
            p = batch_at(self.root / str(index), cfg)
            self.assertIn("case_not_registered", position(p, "api")["preflight_gaps"])

    def test_E8_08_exchanged_turn_tool_does_not_bind(self):
        def edit(files):
            files["report.json"]["timeline"][1]["action"] = "get_test_catalog"
            render_again(files)
        row = self.score("csv", edit=edit)
        self.assertState(row, "unverified")
        self.assertIn("turn_tool_mismatch", row["reasons"])

    def test_E8_08_missing_observation_level_differs_from_known_absence(self):
        def unknown(files):
            files["evidence.jsonl"][0]["requests"][0]["level"] = "unknown"
        def absent(files):
            files["evidence.jsonl"][0]["requests"] = []
        row = self.score("csv", edit=unknown)
        self.assertState(row, "unverified")
        self.assertIn("unknown_visibility", row["reasons"])
        self.assertState(self.score("csv", 2, edit=absent), "incorrect")

    def test_E8_08_impossible_model_request_cannot_support_reference(self):
        def edit(files):
            files["run.json"]["usage"].update(model_calls=1, model_requests=1, model_responses=1)
            files["report.json"]["model_calls"] = 1
            for line in files["evidence.jsonl"]:
                line["requests"] = []
            render_again(files)
        row = self.score("api", edit=edit)
        self.assertState(row, "unverified")

    def test_E8_11_unknown_live_validator_holds_next_real_dispatch(self):
        def edit(files):
            files["verification.json"]["report_valid"] = None
        r = self.score("api", edit=edit)
        self.assertTrue(blocks_successor(r))
        self.assertState(r, "unverified")

    def test_E8_12_matching_version_is_not_provenance(self):
        def edit(files):
            files["verification.json"]["checks"]["source_verified"] = None
        row = self.score("csv", edit=edit)
        self.assertTrue(row["source_matched"])
        self.assertFalse(row["source_verified"])
        self.assertIn("source_verified", row["reasons"])
        self.assertEqual(self.data()["real_sources"], 0)

    def test_E8_12_empty_real_report_discloses_measurement_gap(self):
        batch, report = self.root / "draft", self.root / "analysis"
        prepare(batch)
        data = publish_local(batch, report)
        text = read(report / "REPORT.md").decode()
        self.assertIn("真实表现未测", text)
        self.assertIn("已核对来源 0/10", text)
        self.assertIn("暂不达标", text)
        self.assertEqual(data["summary"]["overall"]["not_run"], 10)
        self.assertEqual(data["real_performance"], "not_measured")
        for r in data["tasks"]:
            self.assertIn(r["record_ref"], text)
