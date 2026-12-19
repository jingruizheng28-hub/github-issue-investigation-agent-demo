"""Fabricated, in-memory observations for testing only the independent evaluator."""
from copy import deepcopy
import unittest

from .judge import frozen_hashes, judge
from .samples import FILES, METHODS, PAGE, digest


def close_record(**times):
    return dict(ok=True, archived=True, revoked=True, absent=True, budget_bridge_removed=True,
                remaining_executions=0, pending=0, at=times["end"] - .05, **times)


def identity(label):
    cid = digest("container-" + label)
    return dict(execution_id=digest(label)[:32], container_id=cid, inspected_id=cid, absent_id=cid)


def task(kind="broken", tid="one"):
    passed = {"broken": 0, "fixed": 2, "wrong": 1}[kind]
    sha = (str(passed) * 40)
    hashes = frozen_hashes(kind)
    plan = dict(source="adapter", path=FILES[0], cases=METHODS, execution_type="repository_module", plan_sha256="sample",
                unbound=True, source_hash=hashes[FILES[0]])
    controls = dict.fromkeys(("nonroot", "unprivileged", "capabilities", "no_new_privileges", "offline",
                              "private_pid", "readonly", "environment", "tmp", "mounts", "resources"), True)
    limits = dict(NanoCpus=2_000_000_000, Memory=2**30, MemorySwap=2**30, PidsLimit=128)
    discovery = dict(task_id=tid, image_id="image", status="completed", started=True, ledger=True,
                     operation="DISCOVER", limit=8, group_id=None, exit_code=0, released=True,
                     cleanup_budget_ms=2000, timings_ms=dict(cleanup=50), **identity(tid + "-discover"),
                     at=1., startup_cutoff=6., cutoff=9., started_at=2., done_at=4., exited_at=5.,
                     tree_gone=True, isolation=dict(ok=True, checks=controls, limits=limits))
    op = dict(deepcopy(discovery), operation="RUN_TESTS", **identity(tid + "-run"),
              group_id=PAGE, exit_code=int(passed < 2), counts_complete=True, scope_verified=True,
              ran=2, limit=8, ran_case_ids=METHODS, passed=passed, failures=2-passed, skipped=0,
              failures_detail=[dict(test=m, http_422=kind == "broken", page_two=m == METHODS[1],
                                    wrong=kind == "wrong") for m in METHODS[passed:]])
    op.update(case_evidence=True, confirmed_starts=2, final_received=True, exit_received=True,
              final_ran=2, plan_digest="sample", cases=[
                  dict(test=m, blocked=False, category="passed" if i < passed else "failures", terminal_at=3.)
                  for i, m in enumerate(METHODS)])
    b = dict(task_id=tid, test_id=PAGE, commit_id=sha, started=True, tests_run=2,
             execution_status="completed", test_outcome="passed" if passed == 2 else "failed",
             exit_code=op["exit_code"], lengths=[200, 0, 0], marker_leak=False, mentions_422=True)
    before = dict(consumed=0, reserved=0, saved=0, state="ready", available=2, remaining=100)
    req = dict(before=before, after=dict(consumed=1, reserved=0, saved=1), calls=1, timeout=15,
               dispatch=1., start=1., test_id=PAGE, reserved=dict(state="running_test", reserved=1),
               operations=[op], b=b, returned=deepcopy(b), saved_index=0)
    return dict(task_id=tid, workspace_id="workspace"+tid, image_id="image", commit_id=sha, requested=sha,
                heads=[dict(sha=sha, source_match=True)], actual_head=sha, a_commit=sha, issue_saved=True, issue="same",
                initial=before, deadline=120., catalog_saved=True, prepared=1., prepare_at=0., discovery_ms=4000, prescan_ms=120,
                prescan_status="completed", discovery_status="completed", operations=[discovery],
                cleanup=[close_record(end=6.)], plans={PAGE: plan}, hashes=hashes, requests=[req])


class Evaluation(unittest.TestCase):
    def test_known_behavior_and_missing_save(self):
        for key, kind in (("F08", "broken"), ("F09", "fixed"), ("F10", "wrong")):
            t = task(kind)
            self.assertEqual(judge(key, kind, [t], {})["verdict"], "passed")
            self.assertEqual(judge("F17", kind, [t], {})["verdict"], "passed")
            t["requests"][0]["saved_index"] = None
            self.assertEqual(judge("F17", kind, [t], {})["verdict"], "failed")

    def test_http_not_sufficient(self):
        t = task("wrong")
        t["requests"][0]["operations"][0]["failures_detail"][0]["wrong"] = False
        self.assertEqual(judge("F10", "wrong", [t], {})["verdict"], "unverified")
        t = task()
        t["requests"][0]["operations"][0]["failures_detail"].pop()
        self.assertEqual(judge("F08", "broken", [t], {})["verdict"], "unverified")
        self.assertEqual(judge("F17", "broken", [t], {})["verdict"], "passed")

    def test_wrong_commit_quota_identity_and_cleanup(self):
        for path, v in [(("requests", 0, "b", "commit_id"), "f"*40),
                        (("requests", 0, "after", "reserved"), 1),
                        (("requests", 0, "operations", 0, "task_id"), "other"),
                        (("requests", 0, "operations", 0, "ran_case_ids"), METHODS[::-1]),
                        (("requests", 0, "b", "marker_leak"), True),
                        (("cleanup", 0, "ok"), False), (("actual_head",), "b"*40)]:
            t = task()
            obj = t
            for k in path[:-1]:
                obj = obj[k]
            obj[path[-1]] = v
            self.assertEqual(judge("F08", "broken", [t], {})["verdict"], "failed", path)
        t = task()
        t["operations"][0]["tree_gone"] = False
        self.assertEqual(judge("F17", "broken", [t], {})["verdict"], "unverified")

    def test_independent_joint_result(self):
        t = task("fixed")
        t["cleanup"][0]["ok"] = False
        result = judge("A04", "test_truncation", [t], {"suite": "passed"})
        self.assertEqual(result["verdict"], "failed")
        self.assertEqual(result["facts"]["suite"], "passed")
        t["cleanup"][0]["ok"] = True
        self.assertEqual(judge("A04", "test_truncation", [t], {"suite": "passed"})["verdict"], "unverified")

    def test_two_tasks_and_early_cleanup(self):
        t, u = task(), task("fixed", "two")
        u["requests"][0].update(start=9., start_event=4)
        t["cleanup"][0]["end_event"] = 2
        t["cleanup"].append(close_record(end=7., end_event=3))
        self.assertEqual(judge("F18", "isolation", [t, u], {"revoked": True})["verdict"], "passed")
        u["workspace_id"] = t["workspace_id"]
        self.assertEqual(judge("F18", "isolation", [t, u], {"revoked": True})["verdict"], "failed")

    def test_serial_close_tied_clock_is_not_order_proof(self):
        a, b = task(), task("fixed", "two")
        a["cleanup"] = [close_record(end=6., end_event=n) for n in (2, 3)]
        request = b["requests"][0]
        request["start"] = 6.

        def verdict():
            return judge("F18", "isolation", [a, b], {"revoked": True})["verdict"]

        self.assertEqual(verdict(), "unverified")
        for seq in (1, 2, 3):
            request["start_event"] = seq
            self.assertEqual(verdict(), "failed")
        request["start_event"] = 4
        self.assertEqual(verdict(), "passed")
        request["start"] = 5.
        self.assertEqual(verdict(), "failed")

    def test_original_suite_retries_after_second_request(self):
        a, b = task("fixed"), task("fixed", "two")
        b["commit_id"] = b["a_commit"] = b["actual_head"] = b["requested"] = "a"*40
        for value in ("b", "returned"):
            b["requests"][0][value]["commit_id"] = b["commit_id"]
        b["requests"][0].update(start=6., start_event=3)
        a["cleanup"] = [close_record(end=6., end_event=n) for n in (2, 4)]
        extra = dict(comparable=True, suite="passed")
        self.assertEqual(judge("A05", "joint", [a, b], extra)["verdict"], "passed")
        a["cleanup"][1]["end_event"] = 3
        self.assertEqual(judge("A05", "joint", [a, b], extra)["verdict"], "failed")

    def test_three_character_limits(self):
        for size in (3999, 4000, 4001):
            t = task("fixed")
            r = t["requests"][0]
            r["operations"][0]["upstream"] = False
            r["b"].update(lengths=[10, 30, min(size, 4000)-40], truncated=size > 4000)
            r["returned"] = r["b"]
            extra = dict(target=size, uncut=size)
            self.assertEqual(judge("F16", "volume", [t], extra)["verdict"], "passed")
            r["b"]["truncated"] = size <= 4000
            self.assertEqual(judge("F16", "volume", [t], extra)["verdict"], "failed")

    def test_interruption_is_not_a_normal_failure(self):
        t = task()
        r = t["requests"][0]
        op = r["operations"][0]
        op.update(status="timed_out", limit=14.99, start_return=16., cutoff=16., exit_code=None,
                  counts_complete=False, failures_detail=[], failures=0)
        r["b"].update(execution_status="timed_out", test_outcome="inconclusive", tests_run=None, exit_code=None)
        r["returned"] = deepcopy(r["b"])
        self.assertEqual(judge("F14", "timeout", [t], {})["verdict"], "passed")
        op.update(failures_detail=[dict(test=METHODS[0], difference=True)], failures=1)
        self.assertEqual(judge("F14", "timeout", [t], {})["verdict"], "failed")
        r["b"].update(test_outcome="failed")
        r["returned"] = None
        r["saved_index"] = None
        self.assertEqual(judge("E26", "after_timeout", [t], {})["verdict"], "unverified")
        op.update(status="error", failure_code="RESULT_INCOMPLETE", failure_stage="verify")
        r["b"].update(execution_status="error")
        self.assertEqual(judge("E25", "after_error", [t], {})["verdict"], "failed")
        r.update(returned=deepcopy(r["b"]), saved_index=0)
        self.assertEqual(judge("E25", "after_error", [t], {})["verdict"], "passed")

    def test_three_requests_do_not_split_the_task(self):
        t = task("fixed")
        first = t["requests"][0]
        second = deepcopy(first)
        second["operations"][0].update(identity("second"))
        second["before"].update(saved=1, consumed=1)
        second["after"].update(saved=2, consumed=2)
        second["saved_index"] = 1
        third = deepcopy(second)
        third["before"].update(saved=2, consumed=2)
        third["after"].update(saved=3)
        third.update(calls=0, operations=[], b=None, saved_index=2)
        third["returned"].update(execution_status="rejected", test_outcome="inconclusive",
                                 started=False, tests_run=0, exit_code=None, reason="No test slot available")
        t["requests"].extend([second, third])
        self.assertEqual(judge("F13", "quota", [t], {})["verdict"], "passed")
        third["calls"] = 1
        self.assertEqual(judge("F13", "quota", [t], {})["verdict"], "failed")

    def test_controlled_clock_refusal(self):
        for left in (20.9, 20, .6):
            t = task("fixed")
            r = t["requests"][0]
            for field in ("dispatch", "reserved", "timeout"):
                del r[field]
            r.update(calls=0, operations=[], b=None, end=5.9)
            r["after"].update(consumed=0, available=2, remaining=left, state="ready")
            r["before"]["remaining"] = left
            r["returned"].update(execution_status="rejected", test_outcome="inconclusive",
                                 started=False, tests_run=0, exit_code=None, reason="No usable test time")
            self.assertEqual(judge("F15", f"remaining_{left}", [t], {})["verdict"], "passed")
            r["after"]["consumed"] = 1
            self.assertEqual(judge("F15", f"remaining_{left}", [t], {})["verdict"], "failed")


class TaskCloseWindow(unittest.TestCase):
    def setUp(self):
        self.t = task()
        self.c = self.t["cleanup"][0]
        self.c.update(at=6., end=9.)

    def verdict(self):
        return judge("F17", "broken", [self.t], {})["verdict"]

    def test_task_and_container_have_separate_limits(self):
        self.assertEqual(self.verdict(), "passed")
        self.c["end"] = 26.
        self.assertEqual(self.verdict(), "passed")
        self.c["end"] = 26.1
        self.assertEqual(self.verdict(), "failed")
        self.c["end"] = 9.
        self.t["requests"][0]["operations"][0]["timings_ms"]["cleanup"] = 3000
        self.assertEqual(self.verdict(), "failed")

    def test_retries_share_first_window_including_idle_time(self):
        retry = close_record(end=26.)
        self.t["cleanup"].append(retry)
        self.assertEqual(self.verdict(), "passed")
        retry["end"] = 26.1
        self.assertEqual(self.verdict(), "failed")
        del self.c["at"]
        self.assertEqual(self.verdict(), "unverified")

    def test_close_needs_a_measured_total_budget(self):
        del self.t["deadline"]
        self.assertEqual(self.verdict(), "unverified")
        r = self.t["requests"][0]
        r["end"] = 5.
        r["after"]["remaining"] = 3.5
        self.assertEqual(self.verdict(), "failed")
        r["after"]["remaining"] = 4.
        self.assertEqual(self.verdict(), "passed")
        self.t["queries"] = [dict(stage="cleanup", name="remaining_seconds", at=6., seconds=2.)]
        self.assertEqual(self.verdict(), "failed")
