"""Validate complete, ordered supervisor records in memory before the container exits."""
import json
import re

from sandbox_images.rules import eligibility, pagination_spec

from ..sandbox.model import Binding, CASES, ExecutionPlan, _valid_binding

NEGATIVE = {"empty", "skipped", "NOT_APPLICABLE", "INSUFFICIENT_EVIDENCE",
            "ENTRY_MISMATCH", "ARGUMENT_MISMATCH"}
PROBLEMS = {"SYNTAX_ERROR", "DEPENDENCY_MISSING", "LOAD_ERROR", "IMPORT_ERROR", "SCOPE_ERROR",
            "PACKAGE_SCOPE", "ORIGIN_MISMATCH", "RESOURCE_LIMIT", "SOURCE_CHANGED"}
BRANCHES = ("repository", "adapter")


def require(condition):
    if not condition:
        raise ValueError("invalid discovery event")


def number(value):
    return type(value) is int and 0 <= value < 2 ** 31


def expected(job, branch):
    if branch == "repository":
        return {m["path"]: m for m in job["modules"]}
    return {f["name"]: f for f in job["functions"]}


def adapter_binding(item, job, target):
    template, selected, _ = eligibility(job, target)
    require(template == item["template"] and selected and item["cases"] == selected)
    require(item["path"] == job["path"] and item["sha256"] == job["sha256"]
            and item["function"] == target["name"] and number(target["line"]) and target["line"] > 0
            and number(item["line"]) and item["line"] == target["line"])
    spec = pagination_spec(job, target)[0] if template == "pagination" else None
    return Binding(template, job["name"], target["name"], tuple(sorted(item["mapping"].items())),
                   spec, definition_line=target["line"])


def validate_item(item, job, branch, target):
    status = item["status"]
    fields = {"path", "stage", "status"}
    if branch == "adapter":
        fields.update(("function", "line"))
        require(item["path"] == job["path"] and item["function"] == target["name"]
                and number(target["line"]) and target["line"] > 0
                and number(item["line"]) and item["line"] == target["line"])
    else:
        require(item["path"] == target["path"])
    if status == "ready":
        require(item["stage"] == "complete")
        fields.update(("cases", "count", "sha256"))
        ids = item["cases"]
        require(type(ids) is list and ids and number(item["count"]) and len(ids) == item["count"]
                and re.fullmatch("[a-f0-9]{64}", item["sha256"]))
        if branch == "repository":
            require(all(type(i) is str and len(i) <= 512 and i.startswith(target["name"] + ".")
                        and re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){2,}", i, re.ASCII) for i in ids))
        else:
            fields.update(("mapping", "template", "omitted"))
            require(item["sha256"] == job["sha256"] and type(item["mapping"]) is dict)
            binding = adapter_binding(item, job, target)
            require(_valid_binding(binding, tuple(ids))
                    and set(item["mapping"].values()) <= set(target["params"])
                    and item["omitted"] == {k: "INSUFFICIENT_EVIDENCE" for k in CASES[item["template"]]
                                             if k not in ids})
    else:
        stages = {"empty": "complete", "skipped": "import", "NOT_APPLICABLE": "business",
                  "ENTRY_MISMATCH": "entry", "ARGUMENT_MISMATCH": "parameters",
                  "INSUFFICIENT_EVIDENCE": "expectations"}
        require(status in NEGATIVE | PROBLEMS)
        if status in NEGATIVE:
            require(item["stage"] == stages[status])
        else:
            require(item["stage"] in {"import", "load"})
        if branch == "repository":
            require(status in PROBLEMS | {"empty", "skipped"})
        else:
            require(status != "empty")
            if status == "INSUFFICIENT_EVIDENCE":
                fields.update(("template", "omitted"))
                template, cases, reason = eligibility(job, target)
                require(item["template"] == template and not cases
                        and item["omitted"] == dict.fromkeys(CASES[template], reason or status))
        if "missing" in item:
            fields.add("missing")
            require(status == "DEPENDENCY_MISSING" and re.fullmatch(r"[A-Za-z_]\w{0,127}",
                                                                     item["missing"], re.ASCII))
    require(set(item) == fields)


class Events:
    def __init__(self, payload, owner):
        self.plan = json.loads(payload)
        self.owner = owner
        self.jobs = dict(repository=self.plan["roots"], adapter=self.plan["adapters"])
        self.timeline = []
        self.active = {}
        self.completed = set()
        self.next = dict.fromkeys(BRANCHES, 0)
        self.records = {}
        self.retry = False
        self.final = False
        self.aborted = False
        self.invalid = False
        self.last_time = -1

    def invalidate(self):
        self.invalid = True
        self.records.clear()

    def consume(self, event):
        try:
            self._accept(event)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
            # Attribution, ordering or content of this structured channel is now ambiguous.
            self.invalidate()
            raise ValueError("untrusted discovery channel") from None

    def _accept(self, event):
        require(type(event) is dict and not self.final and not self.invalid and not self.aborted)
        kind = event["kind"]
        keys = {"kind", "seq", "owner", "at_us"}
        stamp = event["at_us"]
        require(event["owner"] == self.owner and number(event["seq"])
                and event["seq"] == len(self.timeline) + 1 and number(stamp)
                and stamp >= self.last_time and (self.timeline or kind == "open"))
        self.last_time = stamp
        if kind == "open":
            keys.add("budget_us")
            budget = event["budget_us"]
            require(not self.timeline and set(budget) == set(BRANCHES)
                    and all(number(t) for t in budget.values())
                    and budget["adapter"] <= min(1000000, budget["repository"])
                    and budget["repository"] <= 10000000)
            self.budget = budget
        elif kind == "done":
            require(self.completed == set(BRANCHES) and not self.active)
            self.final = True
        else:
            keys.add("branch")
            branch = event["branch"]
            require(branch in BRANCHES and branch not in self.completed)
            if kind == "branch_end":
                keys.add("pending")
                require(branch not in self.active and number(event["pending"])
                        and event["pending"] == len(self.jobs[branch]) - self.next[branch])
                self.completed.add(branch)
            else:
                keys.update(("pid", "job"))
                index, pid = event["job"], event["pid"]
                require(number(index) and number(pid) and pid > 1 and index < len(self.jobs[branch]))
                if kind == "start":
                    keys.update(("grant_us", "scheduled_us", "remaining", "retry"))
                    self._start(event)
                else:
                    current = self.active[branch]
                    require((current["job"], current["pid"]) == (index, pid))
                    if kind == "record":
                        keys.add("item")
                        require(stamp <= current["deadline"] + 2)
                        self._record(event, current)
                    elif kind == "abort":
                        keys.add("code")
                        require(event["code"] == "ISOLATION_UNCONFIRMED")
                        self.aborted = True
                        for key in current["received"]:
                            self.records.pop((branch, index, key), None)
                    else:
                        keys.update(("status", "stopped"))
                        require(kind == "end" and event["status"] in ("ok", "timeout", "invalid", "incomplete")
                                and event["stopped"] is True)
                        if event["status"] == "invalid":
                            for key in current["received"]:
                                self.records.pop((branch, index, key), None)
                        del self.active[branch]
        require(set(event) == keys)
        entry = {k: v for k, v in event.items() if k not in ("owner", "item")}
        if kind == "record":
            item = event["item"]
            entry.update(path=item["path"], outcome=item["status"])
            if "missing" in item:
                entry["missing"] = item["missing"]
        self.timeline.append(entry)

    def _start(self, event):
        branch, index, pid = event["branch"], event["job"], event["pid"]
        jobs = self.jobs[branch]
        pending = expected(jobs[index], branch)
        require(branch not in self.active and all(j["pid"] != pid for j in self.active.values()))
        require(type(event["retry"]) is list)
        if event["retry"]:
            require(branch == "repository" and not self.retry and self.next[branch] == len(jobs))
            option, = self.plan["fallback"]
            require(jobs[index]["top_level_dir"] != option["extra_root"])
            pending = {key: pending[key] for key in event["retry"]}
            require(len(pending) == len(event["retry"]))
            for key in pending:
                previous = self.records[branch, index, key]["item"]
                require(previous["status"] == "DEPENDENCY_MISSING" and previous["missing"] in option["provides"])
            self.retry = True
            remaining = 1
        else:
            require(index == self.next[branch])
            remaining = len(jobs) - index
            self.next[branch] += 1
        start, grant = event["scheduled_us"], event["grant_us"]
        require(number(start) and number(grant) and start <= event["at_us"]
                and number(event["remaining"]) and event["remaining"] == remaining
                and abs(self.budget[branch] - start - grant * remaining) <= remaining + 1)
        self.active[branch] = dict(job=index, pid=pid, pending=pending, received=[], retry=bool(event["retry"]),
                                   deadline=start + grant)

    def _record(self, event, current):
        item, branch, index = event["item"], event["branch"], event["job"]
        key = item["path" if branch == "repository" else "function"]
        target = current["pending"].pop(key)
        job = self.jobs[branch][index]
        validate_item(item, job, branch, target)
        current["received"].append(key)
        self.records[branch, index, key] = dict(branch=branch, job=index, seq=event["seq"],
                                                 retry=current["retry"], item=item)

    def summary(self, status):
        records = list(self.records.values())
        coverage_by_branch = {b: self.coverage(b) for b in BRANCHES}
        gaps = (any(c["unverified"] for c in coverage_by_branch.values())
                or self.invalid or not self.final or status != "completed"
                or any(e.get("pending") or e.get("status", "ok") != "ok"
                       for e in self.timeline)
                or any(r["item"]["status"] in PROBLEMS for r in records))
        usable = sum(r["item"]["status"] == "ready" for r in records)
        coverage = "completed" if not gaps else ("partial" if usable else "failed")
        return dict(discovery_status=coverage, timeline=self.timeline, records=records,
                    branch_coverage=coverage_by_branch)

    def coverage(self, branch):
        checked = {(index, key) for b, index, key in self.records if b == branch}
        unverified = [(index, key) for index, job in enumerate(self.jobs[branch])
                      for key in expected(job, branch) if (index, key) not in checked]
        return dict(finished=branch in self.completed, received=len(checked), unverified=unverified)


def group_plan(record, scan):
    item, index = record["item"], record["job"]
    binding = None
    if record["branch"] == "repository":
        root = scan.discovery_roots[index]
        location = next(m for m in root["modules"] if m["path"] == item["path"])
        modules = (location["name"],)
    else:
        location = scan.adapters[index]
        modules = ()
        target = next(f for f in location["functions"] if f["name"] == item["function"])
        binding = adapter_binding(item, location, target)
    return ExecutionPlan(modules, binding=binding, relative_path=item["path"],
                         execution_type="builtin_template" if binding else "repository_module",
                         import_root=location["import_root"], extra_root="src" if record["retry"] else None,
                         selected_case_ids=tuple(item["cases"]), source_hash=item["sha256"])
