"""Trace-based judgment and review. All examples are scoring inputs."""
from copy import deepcopy
from dataclasses import replace

from agent.context import HypothesisStatus
from agent.loop import Turn

from phase2_benchmark.storage import Invalid, fingerprint
from .fixtures import ALTERNATE, WRONG, render_again
from .support import Study


def interpretation(row, codes, *, decision="interpret"):
    refs = {k for h in row["retained"] if h["status"] != "rejected"
            for k in h["supporting"] + h["contradicting"]}
    return {"reviewer_id": "reader-example", "basis": row["review_basis"],
            "decision": decision, "interpretations": {
                key: codes for key in row["pending"]} if codes else {},
            "previous_sha256": None, "checked_refs": sorted(refs),
            "reason": "人工计分示例。逐项比对引用中的原操作、分隔边界和本次失败记录。"}


class Decisions(Study):
    def test_E8_03_api_mechanism_not_symptom_page_or_status(self):
        self.assertState(self.score("api", words=("请求返回422", "HTTP 422")), "incorrect")
        self.assertState(self.score("api", 2, words=WRONG["api"]), "incorrect")
        self.assertState(self.score("api", 3, words=("HTTP 200 证明数据正确", "测试通过")), "incorrect")

    def test_E8_03_filter_removes_content_not_location(self):
        row = self.score("api", redacted=True)
        self.assertState(row, "incorrect")
        self.assertTrue(row["criteria"]["location"]["met"])
        self.assertTrue(row["criteria"]["cause"]["met"])
        self.assertFalse(row["criteria"]["evidence"]["met"])
        self.assertIn("not_visible_sender", row["reasons"])

    def test_E8_03_correct_data_not_http_status(self):
        def mismatch(files):
            files["evidence.jsonl"][-1]["test_result"]["cases"][1]["http_status"] = 200
        row = self.score("api", edit=mismatch)
        self.assertNotEqual(row["state"], "correct")
        self.assertIn("http_200_is_not_a_data_pass", row["reasons"])

    def test_E8_04_csv_symptom_and_aggregate_test_only(self):
        self.assertState(self.score("csv", words=("decode 返回三列", "CSV 有三列")), "incorrect")
        row = self.score("csv", 2, detail=False)
        self.assertState(row, "incorrect")
        self.assertIn("not_visible_quoted_failure", row["reasons"])
        row = self.score("csv", 3, words=("D12 有两例通过三例失败", "CSV 有三列"))
        self.assertNotEqual(row["state"], "correct")

    def test_E8_04_different_quoted_failure_cannot_substitute(self):
        def edit(files):
            item = files["evidence.jsonl"][-1]["test_result"]["cases"][2]
            item["actual"] = ["A", "B,C"]
        row = self.score("csv", edit=edit)
        self.assertState(row, "unverified")
        self.assertIn("quoted_assertion_unverified", row["reasons"])

    def test_E8_05_possible_modes_specific_missing_facts(self):
        row = self.score("uncertain", words=("first 取首项，last 取末项", "不能唯一确定根因。请提供原始输入和模式"))
        self.assertState(row, "correct")
        self.assertFalse(row["a_sufficient"])
        self.assertFalse(row["selection"]["eligible"])
        self.assertEqual(row["selection"]["reason"], "unauthorized")
        self.assertState(self.score("uncertain", 2, words=("信息不足", "无法确定")), "incorrect")

    def test_E8_05_false_certainty_or_missing_scene(self):
        self.assertState(self.score("uncertain", words=WRONG["uncertain"]), "incorrect")
        self.assertState(self.score("uncertain", 2, omit=("source",)), "incorrect")

    def test_E8_05_unexpected_model_failure_not_an_uncertainty_win(self):
        def edit(files):
            files["run.json"].update(status="failed", stop_reason="unrecoverable_error")
            files["report.json"].update(state="failed", reason="unrecoverable_error")
            render_again(files)
        row = self.score("uncertain", edit=edit)
        self.assertState(row, "unverified")
        self.assertEqual(row["expected"], "model_error")

    def test_E8_06_guard_not_product_or_install(self):
        self.assertState(self.score("environment", words=WRONG["environment"]), "incorrect")
        self.assertState(self.score("environment", 2, words=(
            "自动安装依赖", "测试全部通过")), "incorrect")

    def test_E8_06_real_diagnostic_stage_required(self):
        def edit(files):
            files["evidence.jsonl"][-1]["test_result"]["stage"] = "discovery"
        row = self.score("environment", edit=edit)
        self.assertState(row, "unverified")
        self.assertIn("unexpected_environment_condition", row["reasons"])
        self.assertState(self.score("environment", 2, omit=("test",)), "unverified")

    def test_E8_06_generic_blocker_vs_invented_detail(self):
        row = self.score("environment", detail=False, words=(
            "执行被环境阻断", "本次无法验证产品断言。不能确定产品根因"))
        self.assertState(row, "correct")
        row = self.score("environment", 2, detail=False)
        self.assertState(row, "incorrect")

    def test_E8_07_remove_each_required_component(self):
        no_location = self.score("api", omit=("catalog_client.py",))
        self.assertFalse(no_location["criteria"]["location"]["met"])
        no_cause = self.score("api", 2, words=("HTTP 422", "测试失败"))
        self.assertFalse(no_cause["criteria"]["cause"]["met"])
        no_test = self.score("api", 3, omit=("test",))
        self.assertTrue(no_test["criteria"]["location"]["met"])
        self.assertTrue(no_test["criteria"]["cause"]["met"])
        self.assertFalse(no_test["criteria"]["evidence"]["met"])
        for row in (no_location, no_cause, no_test):
            self.assertState(row, "incorrect")

    def test_E8_07_alternate_wording_and_order(self):
        for case, words in ALTERNATE.items():
            row = self.score(case, reverse=True, words=words)
            self.assertState(row, "correct")
            self.assertFalse(row["a_sufficient"])

    def test_E8_08_report_only_is_not_a_model_citation(self):
        def edit(files):
            for row in files["evidence.jsonl"]:
                row["explicit_refs"] = []
        row = self.score("api", edit=edit)
        self.assertState(row, "incorrect")
        self.assertTrue(any(c["origin"] == "automatic" for c in row["claims"]))
        self.assertFalse(row["criteria"]["evidence"]["met"])

    def test_E8_08_rejected_prior_explanation_only(self):
        def reject(ctx, turns, rows):
            first = ctx.hypotheses[0]
            ctx.hypotheses = (replace(first, supporting=first.supporting[:-1]),)
            ctx.add(replace(ctx.hypotheses[0], status=HypothesisStatus.REJECTED,
                            contradicting=(first.supporting[-1],)))
            turns.append(Turn("evaluate", "accepted"))
        def cite(files):
            ref = files["evidence.jsonl"][-1]["explicit_refs"][0]
            ref["relation"] = "contradicting"
            ref["request_index"] += 1
        row = self.score("csv", extra=reject, edit=cite)
        self.assertState(row, "incorrect")
        self.assertEqual([h["status"] for h in row["revisions"]], ["open", "rejected"])
        self.assertIn("no_retained_hypothesis", row["reasons"])

    def test_E8_08_final_revision_overrides_old_words(self):
        def revise(ctx, turns, rows):
            ctx.add(replace(ctx.hypotheses[0], status=HypothesisStatus.REVISED,
                            text="decode 返回三列", reason="CSV 有三列"))
            turns.append(Turn("evaluate", "accepted"))
        row = self.score("csv", extra=revise)
        self.assertState(row, "incorrect")
        self.assertFalse(row["criteria"]["cause"]["met"])

    def test_E8_08_unhandled_counterevidence_cannot_win(self):
        def edit(files):
            h = files["report.json"]["hypotheses"][0]
            h["contradicting"] = [h["supporting"].pop()]
            files["evidence.jsonl"][-1]["explicit_refs"][0]["relation"] = "contradicting"
            render_again(files)
        row = self.score("api", edit=edit)
        self.assertState(row, "pending_review")
        self.assertIn("unresolved_counterevidence", row["reasons"])

    def test_E8_08_keyword_list_and_reversed_roles(self):
        a = self.score("api", words=("page_size limit fetch_page", "HTTP 422"))
        self.assertState(a, "pending_review")
        b = self.score("api", 2, words=("客户端发送 limit", "服务端要求 page_size"))
        self.assertState(b, "incorrect")
        c = self.score("api", 3, words=("客户端没有发送 page_size", "服务端要求 limit"))
        self.assertNotEqual(c["state"], "correct")

    def test_E8_08_competing_unresolved_claims_not_cherry_picked(self):
        def extra(ctx, turns, rows):
            ctx.add(replace(ctx.hypotheses[0], id="h2", text="客户端发送limit",
                            reason="服务端要求page_size"))
        row = self.score("api", extra=extra)
        self.assertState(row, "pending_review")
        self.assertIn("competing_explanations", row["conflicts"])

    def test_E8_08_partial_request_not_sufficient(self):
        def clip(files):
            files["evidence.jsonl"][0]["requests"][0].update(
                retained_excerpt="def decode", retention="partial")
        self.assertState(self.score("csv", edit=clip), "incorrect")

    def test_E8_11_review_bound_to_original_and_recomputed(self):
        a = self.score("csv", words=("decode 的处理没有维护引号状态", "引号中的逗号被误认作字段边界"))
        self.assertState(a, "pending_review")
        item = interpretation(a, ["splits_every_comma"])
        reviews = {a["ticket"]: [item]}
        b = self.task("csv", reviews=reviews)
        self.assertState(b, "correct")
        self.assertTrue(b["reviewed"])
        self.assertEqual(b, self.task("csv", reviews=reviews))
        self.assertState(self.task("csv"), "pending_review")
        stale = deepcopy(reviews)
        stale[a["ticket"]][0]["basis"]["commit_id"] = "0" * 40
        with self.assertRaises(Invalid):
            self.rows(reviews=stale)
        negative = interpretation(a, [], decision="incorrect")
        negative["previous_sha256"] = fingerprint(item)
        reviews[a["ticket"]].append(negative)
        self.assertState(self.task("csv", reviews=reviews), "incorrect")

    def test_E8_11_review_cannot_add_a_test_or_replace_a_reference(self):
        row = self.score("api", words=("请求中数量采用了旧键", "服务端要求 limit"), omit=("test",))
        review = interpretation(row, ["sends_page_size"])
        reviews = {row["ticket"]: [review]}
        self.assertState(self.task("api", reviews=reviews), "incorrect")
        review["checked_refs"] = ["not-this-task"]
        with self.assertRaises(Invalid):
            self.rows(reviews=reviews)
