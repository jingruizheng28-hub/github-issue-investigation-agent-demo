"""Controlled evidence only. Never start a driver or open the sample repository."""
from copy import deepcopy
import json
import tempfile
import unittest

from .judge import judge
from .plan import Invalid
from .report import Journal, encode, markdown, previous_record, verify
from .samples import digest
from .test_judge import close_record, task


def assess(key, name, tasks, **extra):
    return judge(key, name, tasks, extra, replay=True)


def boundary_task():
    t = task("fixed")
    r = t["requests"][0]
    r["before"]["remaining"] = 21
    r.update(start=6., dispatch=6., timeout=1, b_return=6.8, end=6.9)
    r["reserved"].update(remaining=21, available=1, consumed=0, saved=0)
    r["after"].update(available=1, state="ready", remaining=20.1)
    op = r["operations"][0]
    op.update(at=6., started_at=6.1, done_at=6.2, exited_at=6.3, start_return=6.4,
              finished=6.5, limit=1., startup_cutoff=7., cutoff=7.)
    t["cleanup"] = [close_record(end=7.1)]
    return t


class Evidence(unittest.TestCase):
    def book(self, ids):
        root = self.enterContext(tempfile.TemporaryDirectory())
        return Journal(root, "local", ids, {"offline_only": True}, {})

    def reject_both(self, path, ids):
        with self.assertRaises(Invalid):
            verify(path)
        with self.assertRaises(Invalid):
            previous_record(path, "local", ids, {})

    def test_one_second_delivery_and_close(self):
        def verdict(t):
            return assess("F15", "remaining_21", [t])["verdict"]

        self.assertEqual(verdict(boundary_task()), "passed")
        for field, value in (("limit", 5), ("cutoff", 7.001), ("operation", "DISCOVER"),
                             ("group_id", "different"), ("cleanup_budget_ms", 49)):
            t = boundary_task()
            t["requests"][0]["operations"][0][field] = value
            self.assertEqual(verdict(t), "failed", field)
        for field, value in (("saved", 0), ("reserved", 1), ("consumed", 0)):
            t = boundary_task()
            t["requests"][0]["after"][field] = value
            self.assertEqual(verdict(t), "failed", field)
        t = boundary_task()
        del t["requests"][0]["operations"][0]["cutoff"]
        self.assertEqual(verdict(t), "unverified")

    def test_short_window_includes_delay_before_close(self):
        t = boundary_task()
        r = t["requests"][0]
        for k in ("b", "dispatch", "reserved", "b_return", "timeout"):
            del r[k]
        r.update(calls=0, operations=[])
        r["before"]["remaining"] = .6
        r["after"].update(remaining=.6, consumed=0, available=2)
        r["returned"].update(execution_status="rejected", test_outcome="inconclusive",
                             started=False, tests_run=0, exit_code=None, reason="No usable test time")

        def verdict():
            return assess("F15", "remaining_0.6", [t])["verdict"]

        self.assertEqual(verdict(), "passed")
        r["dispatch"] = 6.1
        self.assertEqual(verdict(), "failed")
        del r["dispatch"]
        t["cleanup"] = [close_record(end=7.51)]
        self.assertEqual(verdict(), "failed")
        del t["cleanup"][0]["end"]
        self.assertEqual(verdict(), "unverified")

    def test_identity_discovery_and_recovery(self):
        for field, value in (("released", False), ("absent_id", "f"*64), ("inspected_id", "e"*64),
                             ("timings_ms", {"cleanup": 3000}), ("execution_id", "invalid")):
            t = task()
            t["requests"][0]["operations"][0][field] = value
            self.assertEqual(assess("F17", "broken", [t])["verdict"], "failed", field)
        for field in ("execution_id", "inspected_id", "timings_ms", "cleanup_budget_ms"):
            t = task()
            del t["requests"][0]["operations"][0][field]
            self.assertEqual(assess("F17", "broken", [t])["verdict"], "unverified", field)
        t = task()
        t["requests"][0]["operations"][0]["execution_id"] = t["operations"][0]["execution_id"]
        self.assertEqual(assess("F17", "broken", [t])["verdict"], "failed")
        t.update(plans={}, requests=[])
        self.assertEqual(assess("F07", "empty", [t])["verdict"], "passed")
        t["operations"][0]["status"] = "error"
        self.assertEqual(assess("F07", "empty", [t])["verdict"], "failed")
        t["operations"][0]["status"] = "completed"
        t["heads"][0]["source_match"] = False
        self.assertEqual(assess("F07", "empty", [t])["verdict"], "failed")

    def test_generation_with_stale_pass_keeps_independent_item(self):
        b = self.book(["F09", "F17"])
        for job in b.jobs:
            key, = job.ids
            t = task(job.name, job.name)
            result = assess(key, job.name, [t])
            self.assertEqual(result["verdict"], "passed")
            if key == "F17":
                t["requests"][0]["operations"][0]["container_id"] = "f"*64
            b.save(job, {key: result}, [t])
        b.finish(True)
        d = verify(b.folder / "results.json")
        self.assertFalse(d["complete"])
        self.assertEqual(d["selected_passed"], ["F09"])
        self.assertEqual(d["phase1"][16]["verdict"], "unverified")
        self.assertEqual([t["task_id"] for t in d["tasks"]], ["fixed"])

    def test_rehashed_stale_pass_and_interrupted_table(self):
        ids = ["F09", "F17", "F18"]
        b = self.book(ids)
        for job in b.jobs[:2]:
            key, = job.ids
            tasks = [task(job.name, job.name)]
            b.save(job, {key: assess(key, job.name, tasks)}, tasks)
        b.finish(False)
        path = b.folder / "results.json"
        good = verify(path)
        self.assertEqual(good["selected_passed"], ["F09", "F17"])
        self.assertEqual(previous_record(path, "local", ids, {})["verdicts"]["F18"], "unverified")

        def render(data):
            path.write_text(encode(data), encoding="utf-8")
            path.with_name("REPORT.md").write_text(markdown(data), encoding="utf-8")

        for change in ("edit", "omit", "extra"):
            d = deepcopy(good)
            if change == "edit":
                d["tasks"][0]["a_commit"] = "f"*40
            elif change == "omit":
                d["tasks"].pop()
            else:
                d["tasks"].append(task(tid="other"))
            render(d)
            self.reject_both(path, ids)
        evidence = b.folder / "evidence/broken.json"
        payload = json.loads(evidence.read_bytes())
        payload["tasks"][0]["requests"][0]["operations"][0]["container_id"] = "b"*64
        evidence.write_bytes(encode(payload).encode())
        good["tasks"][0] = payload["tasks"][0]
        good["journal"]["broken"]["sha256"] = digest(evidence.read_bytes())
        render(good)
        self.reject_both(path, ids)
