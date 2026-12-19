"""Offline tests of the journal, policy gates and recovery. No real acceptances."""
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from . import __main__ as cli
from .plan import EXPECTED, FIELDS, Invalid, fixture, schedule, select
from .judge import judge
from .report import Journal, check, combine, md, previous_record, stats, verify, verdict
from .samples import digest
from .test_judge import task


class Reports(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cfg = self.root / "input.json"
        url = "https://github.com/example/phase-one"
        self.sample = dict(zip(FIELDS, (url, url + "/issues/1", "a"*40, "b"*40, "repo_001",
                                       "pagination_repro", "repo_002", "repo_003", "repo_004")))
        self.output = self.root / "runs"

    def book(self, selected=None, **opts):
        return Journal(self.output, "local", selected or select("local"), {}, {}, **opts)

    def save_page(self, b, j):
        tasks = [task(j.name, j.name)]
        checks = {k: judge(k, j.name, tasks, {}, replay=True) for k in j.ids}
        b.save(j, checks, tasks)

    def finish(self, b, state="passed"):
        for j in b.jobs:
            if state == "passed":
                self.save_page(b, j)
            else:
                b.save(j, {k: check(state, "test") for k in j.ids})
        b.finish(True)
        return b.folder / "results.json"

    def test_category_rules(self):
        for state, text in (("passed", "协议 18 项全部通过"), ("failed", "未通过"),
                            ("unverified", "尚无法判断"), ("skipped", "尚无法判断")):
            rows = [dict(id=k, verdict=state) for k in list(EXPECTED)[:18]]
            self.assertEqual(verdict(rows), text)
        for i, v in enumerate(("passed", "failed", "skipped", "unverified")):
            rows[i]["verdict"] = v
        self.assertEqual(verdict(rows), "部分通过")
        self.assertEqual(sum(v["count"] for v in stats(rows).values()), 18)
        a = dict(scenario="local", **check("passed", "a"))
        b = dict(scenario="public", **check("unverified", "b"))
        self.assertEqual(combine("F08", ["F08"], [a, b])[0], "passed")
        self.assertEqual(combine("F02", ["F02"], [a, b])[0], "unverified")
        b["verdict"] = "failed"
        self.assertEqual(combine("F08", ["F08"], [a, b])[0], "failed")

    def test_selection(self):
        self.assertTrue(all(not j.public for j in schedule(select("local"), "local")))
        self.assertEqual(len(select("all")), 30)
        self.assertEqual(len([j for j in schedule(select("all"), "all") if j.name.startswith("test_")]), 5)
        for bad in ("A01", "F00", "F08,F08", ",F14", "F01", "F18,", "unknown"):
            with self.assertRaises(Invalid):
                select("local", bad)
        jobs = schedule(select("local", "F14,F16"), "local")
        self.assertEqual(len(jobs), 6)
        self.assertEqual(jobs[0].name, "timeout")

    def test_strict_external_config(self):
        self.cfg.write_text(json.dumps(self.sample))
        self.assertEqual(fixture(self.cfg), self.sample)
        for tweak in (dict(command="whoami"), dict(commit=True), dict(issue_url="https://other.invalid"),
                      dict(timeout_group="repo_001"), dict(commit="b"*40), dict(commit="12"),
                      dict(repo_url="https://x:y@github.com/a/b"), dict(error_group="repo_003\n"),
                      dict(repo_url="https://github.com/example/../"), dict(token="placeholder")):
            self.cfg.write_text(json.dumps({**self.sample, **tweak}))
            with self.assertRaises(Invalid):
                fixture(self.cfg)
        self.cfg.write_text('{"repo_url":"a","repo_url":"b"}')
        with self.assertRaises(Invalid):
            fixture(self.cfg)

    def test_markdown_and_json_agree(self):
        b = self.book(["F08"])
        path = self.finish(b)
        d = verify(path)
        self.assertEqual((len(d["phase1"]), len(d["joint_checks"])), (18, 5))
        self.assertEqual(d["overall"], "部分通过")
        self.assertEqual(d["selected_passed"], ["F08"])
        report = b.folder / "REPORT.md"
        report.write_text("changed")
        with self.assertRaises(Invalid):
            verify(path)
        self.assertNotIn("\n", md("|\n# [a](external)"))
        self.assertNotIn("[a](", md("|\n# [a](external)"))

    def test_tampered_json(self):
        b = self.book(["F08"])
        path = self.finish(b)
        d = verify(path)
        d["phase1"].append(d["phase1"][0])
        path.write_text(json.dumps(d))
        with self.assertRaises(Invalid):
            verify(path)

    def test_evidence_conflict_downgrades_only_affected_item(self):
        b = self.book(["F08", "F09"])
        for j in b.jobs:
            self.save_page(b, j)
        (b.folder / "evidence/broken.json").write_text("{}")
        b.finish(True)
        d = verify(b.folder / "results.json")
        self.assertFalse(d["complete"])
        self.assertEqual(d["selected_passed"], ["F09"])
        (b.folder / "evidence/fixed.json").unlink()
        with self.assertRaises(Invalid):
            verify(b.folder / "results.json")

    def test_distinct_runs_and_non_replay(self):
        b = self.book(["F08", "F09"])
        path = self.finish(b, "failed")
        before = digest(path.read_bytes())
        old = previous_record(path, "local", ["F09"], {})
        new = self.book(["F09"], previous=old, after="repair")
        d = verify(self.finish(new))
        self.assertNotEqual(d["run_id"], old["run_id"])
        self.assertEqual(d["previous_run_id"], old["run_id"])
        self.assertEqual(d["phase1"][7]["verdict"], "skipped")
        self.assertEqual(d["phase1"][8]["previous_verdict"], "failed")
        self.assertEqual(before, digest(path.read_bytes()))
        with self.assertRaises(Invalid):
            previous_record(path, "local", ["F10"], {})
        with self.assertRaises(Invalid):
            previous_record(path, "all", ["F09"], {})
        with self.assertRaises(FileExistsError):
            b.finish(False)

    def test_interruption(self):
        b = self.book(["F08", "F09"])
        self.save_page(b, b.jobs[0])
        with self.assertRaises(Invalid):
            b.save(b.jobs[0], {"F08": check("failed", "test")})
        b.finish(False)
        d = verify(b.folder / "results.json")
        self.assertFalse(d["complete"])
        self.assertEqual(d["phase1"][8]["verdict"], "unverified")
        self.assertEqual(len(list((b.folder / "checkpoints").iterdir())), 3)

    def test_gates_and_cli(self):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            args = ["--out", str(self.output), "--baseline", str(self.root / "missing.json")]
            for bad in (["--only", "F14"], ["--previous", "old"], ["--fixture", "unknown"]):
                self.assertEqual(cli.main(args + bad), 2)
            with patch.object(cli, "dependencies", return_value="offline"):
                self.assertEqual(cli.main(args + ["--scope", "all"]), 1)
            path, = self.output.glob("*/results.json")
            d = verify(path)
            self.assertEqual(d["overall"], "尚无法判断")
            self.assertTrue(d["versions"]["offline_only"])
            self.assertIn("离线开发自测", path.with_name("REPORT.md").read_text("utf-8"))
            self.assertEqual(d["environments"], [])
            self.assertEqual(cli.main(["--verify", str(path)]), 0)
            self.assertEqual(cli.main(["--out", str(path.parent / "child")]), 2)

    def test_busy_or_missing_dependencies_cannot_construct_real_service(self):
        b = self.book(["F08", "F09"])
        with patch("importlib.import_module", side_effect=AssertionError):
            cli.run(b, False, False, None)
        b.finish(True)
        self.assertIn("空闲", b.data["phase1"][7]["reason"])
        self.assertEqual(b.data["tasks"], [])

    def test_new_probes_required_without_touching_old_schema(self):
        keys = ["E25", "E26"]
        b = self.book(keys)
        self.assertIn("contract_E25", b.data["journal"])
        self.assertIn("contract_E26", b.data["journal"])
        b.finish(False)
        path = b.folder / "results.json"
        d = verify(path)
        self.assertEqual(d["schema_version"], 2)
        d["journal"].pop("contract_E25")
        path.write_text(json.dumps(d), encoding="utf-8")
        with self.assertRaises(Invalid):
            verify(path)
        legacy = [j for j in schedule(keys, "local") if not j.name.startswith("contract_")]
        with patch("tests.phase1_acceptance.report.schedule", return_value=legacy):
            old = self.book(keys)
            old.data["schema_version"] = 1
            self.finish(old, "unverified")
        before = (old.folder / "results.json").read_bytes()
        self.assertEqual(verify(old.folder / "results.json")["schema_version"], 1)
        self.assertEqual((old.folder / "results.json").read_bytes(), before)
