"""Validate run events against the immutable ordered selection, before trusting counts."""
import re
from collections import Counter

from sandbox_images.redaction import line
from sandbox_images.rules import TEMPLATE_CLASSES

from .model import MAX_RECORD, Fault

METHODS = ("passed", "failures", "errors", "skipped", "expected_failures",
           "unexpected_successes", "partial")
COUNTS = ("ran", *METHODS, "subtests_passed", "subtests_skipped", "fixtures_skipped")


def natural(value):
    return type(value) is int and 0 <= value < 2**31


class ExecutionScope:
    def __init__(self, plan, facts):
        self.facts = facts
        self.selected = plan.selected_case_ids
        self.module = plan.modules[0] if plan.modules else None
        self.prefix = TEMPLATE_CLASSES[plan.binding.template_id] + "." if plan.binding else ""
        self.started = facts["ran_case_ids"] = []
        self.blocked = facts["fixture_omissions"] = []
        self.cases = facts["case_results"] = {}
        self.fixtures = facts["fixture_events"] = []
        self.counts = Counter()
        self.index = self.size = self.events = self.text_size = 0
        self.active = None
        self.mismatch = False

    def event(self, item, stamp):
        self.events += 1
        if self.events > 5 * len(self.selected) + 16:
            raise ValueError
        kind = item["kind"]
        if kind == "start_test":
            self.start(item)
            return
        reason = item.get("reason", "")
        clipped = item.get("clipped", False)
        if type(reason) is not str or len(reason) > 512 or type(clipped) is not bool:
            raise ValueError
        available = MAX_RECORD - self.text_size
        if len(reason) > available:
            reason, clipped = reason[:available], True
        self.text_size += len(reason)
        if clipped:
            self.facts["diagnostics_truncated"] = True
        if kind in ("setup_blocked", "fixture_end"):
            self.fixture(item, line(reason))
        else:
            self.method(item, line(reason), stamp)

    def start(self, item):
        name = item["test"]
        if (set(item) != {"kind", "test"} or type(name) is not str or len(name) > 512
                or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){2,}", name, re.ASCII)):
            raise ValueError
        if (self.active is not None or self.index >= len(self.selected)
                or name != self.prefix + self.selected[self.index]):
            self.mismatch = True
        # A new start always ends the previous association. Keep verified
        # evidence in cases, but never attach later events to that position.
        self.active = None
        case = name.removeprefix(self.prefix)
        self.size += len(case) + 3
        if self.size > MAX_RECORD:
            raise ValueError
        self.started.append(case)
        self.counts["ran"] += 1
        if not self.mismatch:
            self.active = self.index
            self.cases[self.index] = dict(test=case, category="running", reason="")
        self.index += 1

    def method(self, item, reason, stamp):
        terminal = item["kind"] == "terminal"
        fields = {"test", "kind", "ordinal", "reason", "clipped"}
        if terminal:
            fields.update(("category", "sub_pass", "sub_skip"))
        if (self.mismatch or set(item) != fields or self.active is None
                or not natural(item["ordinal"])
                or item["ordinal"] != len(self.started)
                or item["test"] != self.prefix + self.selected[self.active]):
            self.mismatch = True
            return
        current = self.cases[self.active]
        if not terminal:
            if "assertion_at" in current:
                self.mismatch = True
                return
            current.update(category="failures", reason=reason, assertion_at=stamp)
            return
        category = item["category"]
        passed, skipped = item["sub_pass"], item["sub_skip"]
        if (category not in METHODS or not natural(passed) or not natural(skipped)
                or (category == "failures") != ("assertion_at" in current)
                or (category == "passed" and skipped)
                or (category == "partial" and not (passed and skipped))
                or (category == "skipped" and passed and skipped)):
            self.mismatch = True
            return
        if "assertion_at" in current and len(reason) < len(current["reason"]):
            reason = current["reason"]
        if "assertion_at" in current and not reason.startswith(current["reason"]):
            self.mismatch = True
            return
        current.update(category=category, reason=reason, sub_pass=passed, sub_skip=skipped,
                       terminal_at=stamp)
        self.counts.update({category: 1, "subtests_passed": passed, "subtests_skipped": skipped})
        self.active = None

    def fixture(self, item, reason):
        fixture, category = item["fixture"], item["category"]
        if (set(item) - {"kind", "fixture", "category", "reason", "clipped"}
                or type(fixture) is not str or len(fixture) > 512
                or category not in ("fixtures_skipped", "errors")):
            raise ValueError
        if self.active is not None or not self.module:
            self.mismatch = True
            return
        start = self.index
        if item["kind"] == "setup_blocked":
            if fixture == f"setUpModule ({self.module})" and start == 0:
                self.index = len(self.selected)
            else:
                while self.index < len(self.selected):
                    cls = self.selected[self.index].rsplit(".", 1)[0]
                    if fixture != f"setUpClass ({cls})":
                        break
                    self.index += 1
            if self.index > start:
                self.blocked.append(dict(fixture=fixture, category=category, start=start,
                                         count=self.index - start))
                if not self.mismatch:
                    for pos in range(start, self.index):
                        self.cases[pos] = dict(test=self.selected[pos], category=category,
                                               reason=reason, blocked=fixture)
            elif not self.blocked or self.blocked[-1]["fixture"] != fixture:
                self.mismatch = True
        else:
            cls = self.selected[start - 1].rsplit(".", 1)[0] if 0 < start <= len(self.selected) else ""
            if not cls or fixture not in (f"tearDownModule ({self.module})", f"tearDownClass ({cls})"):
                self.mismatch = True
        self.fixtures.append(dict(fixture=fixture, category=category, reason=reason))
        self.counts[category] += 1

    def finish(self):
        facts = self.facts
        valid = (not self.mismatch and self.active is None
                 and self.index == facts.get("discovered") == len(self.selected) == len(self.cases)
                 and all(natural(facts.get(k)) and self.counts[k] == facts[k] for k in COUNTS))
        facts["scope_verified"] = valid
        if not valid:
            raise Fault("SCOPE_CHANGED", "Method or fixture evidence disagrees with the selected group")
