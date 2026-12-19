from dataclasses import replace
from types import SimpleNamespace
from itertools import combinations
from shutil import copyfile

from .fixtures import config, batch_at
from .test_judgments import interpretation
from phase2_benchmark.audit import choices
from phase2_benchmark.evidence import _execution, _observed_cases
from phase2_benchmark.storage import canonical, digest
from .support import Study
from phase2_benchmark.engine import blocks_successor
from phase2_benchmark.metrics import measure
from phase2_benchmark.claims import parse
from phase2_benchmark.samples import check_destination, check_catalog, cards
from phase2_benchmark.storage import Invalid


class RoundTwo(Study):
    def test_claims(self):
        self.assertTrue(list(parse("api", "测试全部通过。", question=True)))
        self.assertNotEqual(self.score("api", words=("Client sends page_size?", "Server requires limit?"))["state"], "correct")

    def test_foreign(self):
        self.add("api", edit=lambda f: f["run.json"].update(issue_number=2))
        self.add("csv", edit=lambda f: f["verification.json"].update(cleanup_ok=False))
        rows = self.rows()
        self.assertEqual(measure(rows)[1]["budget_cleanup"]["cleanup"]["denominator"], 1)
        self.assertIsNone(rows[0]["usage"])

    def test_stop(self):
        row = self.score("csv", edit=lambda f: f["verification.json"].update(gaps=["test_start_unknown"]))
        self.assertTrue(blocks_successor(row))

    def test_identity_usage(self):
        self.add("api", edit=lambda f: f["run.json"].update(clock_id=f["run.json"]["task_id"]))
        self.add("csv", edit=lambda f: f["run.json"]["usage"].update(sdk_calls=0))
        self.add("uncertain", edit=lambda f: f["evidence.jsonl"][0]["requests"][0].update(retained_chars=0))
        self.add("environment", edit=lambda f: f["run.json"]["usage"].update(model_responses=1))
        self.assertEqual([r["state"] for r in self.rows()[:4]], ["unverified"] * 4)

    def test_isolation(self):
        (self.root / "preferences.py").touch()
        with self.assertRaises(Invalid):
            check_destination(self.root / "private")

    def test_catalog(self):
        card = cards()["cards"]["csv"]
        catalog = self.plan["config"]["targets"]["csv"]["catalog"]
        catalog[0]["cases"].reverse()
        with self.assertRaises(Invalid):
            check_catalog(card, catalog)

    def test_question_review_and_refutation(self):
        def question(value):
            def add(ctx, turns, rows):
                ctx.hypotheses = (replace(ctx.hypotheses[0], questions=(value,)),)
            return add
        self.add("api", extra=question("还有其他限制吗？"))
        self.add("csv", extra=question("All tests passed. Any restrictions?"))
        a, b = self.rows()[:2]
        self.assertState(a, "pending_review")
        self.assertTrue(any(c["status"] == "refuted" for c in b["claims"]))
        self.assertNotEqual(b["state"], "correct")
        reviewed = self.task("api", reviews={a["ticket"]: [interpretation(a, ["open_question"])]})
        self.assertState(reviewed, "correct")

    def test_repetition(self):
        self.add("api")
        self.add("uncertain", words=("first 模式有错", "信息不足"))
        self.add("api", 2, words=("客户端发送 page_size。HTTP 422", "服务端要求 limit"))
        self.add("uncertain", 2, words=("last 模式有错", "信息不足"))
        pairs = measure(self.rows())[1]["repeatability"]["cases"]
        self.assertEqual(pairs["api"]["numerator"], 1)
        self.assertEqual(pairs["uncertain"]["value"], 0)

    def test_native_refusal_and_format(self):
        raw = dict(test_id="unknown", started=False, tests_run=0, summary="", duration_ms=0,
                   execution_status="rejected", test_outcome="inconclusive", exit_code=None,
                   rejection_reason="Unknown test ID", truncated=False, cases=[], stage="admission")
        cite = SimpleNamespace(**(raw | {"summary": raw["rejection_reason"]}))
        self.assertEqual(_execution({"test_result": raw, "test_id": "unknown"}, cite, {})[1], {})
        for name, label, why, field in [
                ("test_first_page", "失败", "HTTP 422 missing limit.", "http_status"),
                ("quoted_comma", "失败", 'A,"B,C" produced three fields.', "field_count"),
                ("test_two_rows", "异常", "ModuleNotFoundError sheet_backend_ext before assertion.",
                 "assertion_reached")]:
            text = f"group　completed / failed　登记 1 例，运行 1 例。\n{label}　#1 {name} {why}"
            self.assertIn(field, _observed_cases(text)[0])

    def test_sealed_sidecars(self):
        def sidecars(f):
            f.update({"started.json": {}, "audit.json": {}})
            def wire(k, v):
                if k == "evidence.jsonl":
                    return b"".join(canonical(r) + b"\n" for r in v)
                if isinstance(v, str):
                    return v.encode()
                import json
                return (json.dumps(v, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()
            f["verification.json"]["files"] = {k: digest(wire(k, v)) for k, v in f.items()
                                                 if k != "verification.json"}
        path = self.add("api", edit=sidecars)
        self.assertState(self.task("api"), "correct")
        copy = self.root / "copy" / path.name
        copy.mkdir(parents=True)
        for file in path.iterdir():
            if file.name not in ("audit.json", "started.json"):
                copyfile(file, copy / file.name)
        self.assertIn("record_changed", self.task("api", source=copy.parent)["reasons"])

    def test_collisions(self):
        for same_commit in (True, False):
            cfg = config()
            a, b = cfg["targets"]["api"], cfg["targets"]["csv"]
            b["repo_url"] = a["repo_url"]
            b["issue_url"] = b["repo_url"] + ("/issues/2" if same_commit else "/issues/1")
            if same_commit:
                b["commit_id"] = a["commit_id"]
            with self.assertRaisesRegex(Invalid, "collision"):
                batch_at(self.root / "collision", cfg)

    def test_csv_subsets(self):
        card = cards()["cards"]["csv"]
        group = self.plan["config"]["targets"]["csv"]["catalog"][0]
        for n in range(1, 6):
            for subset in combinations(group["cases"], n):
                catalog = [dict(group, cases=list(subset))]
                if "quoted_comma" in subset:
                    self.assertTrue(check_catalog(card, catalog))
                else:
                    with self.assertRaises(Invalid):
                        check_catalog(card, catalog)

    def test_related_adapter(self):
        card = cards()["cards"]["api"]
        adapter = dict(test_id="adapter_pagination", entry="catalog_client.fetch_page", cases=["resize"])
        catalog = self.plan["config"]["targets"]["api"]["catalog"] + [adapter]
        action = SimpleNamespace(tool="run_registered_test", invocation_id="a", test_result_index=None,
                                 arguments_json='{"test_id":"adapter_pagination"}')
        for entry, expected in (("catalog_client.fetch_page", True), ("unrelated.fn", False)):
            adapter["entry"] = entry
            result = choices(SimpleNamespace(actions=[action]), card, check_catalog(card, catalog), True)
            self.assertIs(result["hit"], expected)
            self.assertFalse(result["selections"][0]["required_group"])
            self.assertIsNone(result["selections"][0]["started"])

    def test_timing(self):
        from agent.context import HypothesisStatus
        from agent.loop import Turn
        def revise(ctx, turns, rows):
            old = ctx.hypotheses[0]
            ctx.hypotheses = (replace(old, supporting=old.supporting[:-1]),)
            ctx.add(replace(ctx.hypotheses[0], status=HypothesisStatus.REJECTED,
                            contradicting=(rows[-1]["evidence_id"],)))
            ctx.add(replace(old, id="h2"))
            turns.append(Turn("evaluate", "accepted"))
        def amend(f):
            for row in f["evidence.jsonl"]:
                row["explicit_refs"][0]["hypothesis_id"] = "h2"
        def later(f):
            amend(f)
            for row in f["evidence.jsonl"]:
                row["explicit_refs"][0]["request_index"] += 1
        self.add("csv", extra=revise, edit=amend)
        self.add("csv", 2, extra=revise, edit=later)
        self.assertIn("impossible_revision_time", self.task("csv")["reasons"])
        self.assertState(self.task("csv", 2), "correct")

    def test_nonblocking_and_failed_checks(self):
        self.add("api", edit=lambda f: f["verification.json"].update(
            gaps=["service_processing_unobserved", "root_cause_requires_independent_review"]))
        self.add("csv", edit=lambda f: f["verification.json"]["checks"].update(cleanup=False))
        self.add("uncertain", edit=lambda f: f["evidence.jsonl"][0]["requests"][0].update(
            level="adapter_input", visibility="unobserved"))
        a, b, c = self.rows()[:3]
        self.assertState(a, "correct")
        self.assertTrue(blocks_successor(b))
        self.assertState(c, "unverified")

    def test_real_callback_not_trusted(self):
        import asyncio
        from unittest.mock import AsyncMock
        from .test_serial import unopened_config
        from phase2_benchmark.dispatch import dispatch_one, Grant
        from phase2_benchmark.plan import prepare
        from phase2_benchmark.storage import fingerprint
        path = self.root / "disabled"
        plan = prepare(path, unopened_config())
        slot = plan["slots"][0]
        grant = Grant(fingerprint(plan), slot["ticket"], slot["input_sha256"], True, True, True, True)
        entry = AsyncMock()
        with self.assertRaisesRegex(Invalid, "native_archive_verifier_required"):
            asyncio.run(dispatch_one(path, entry, grant))
        entry.assert_not_awaited()
        self.assertFalse(list((path / "journal").iterdir()))
