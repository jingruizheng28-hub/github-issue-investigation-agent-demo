"""Exercise the unmodified Runtime, investigate loop, tool registry and report validator."""
import asyncio
import json
import selectors
import time
import boot
from boot import sha, check, TARGET, save
from gate import Journal
from wire import Channel, parse
from local import IndexedRepository, Issue, source, services, REPO, QUESTION, TEST, CATALOG, released
from boundary import Once, fixture, body, project, CheckedSDK, KINDS
from agent.runtime import TaskRuntime
from agent.investigation import investigate
from agent.loop import LoopLimits, StopReason
from agent.model import ModelProviderError, ModelResponse, ModelToolCall
from agent.report import ReportValidator


class Poll(selectors.SelectSelector):
    def select(self, timeout=None):
        check(not self.get_map())
        time.sleep(.005 if timeout is None else min(.005, timeout))
        return []


class NoSocketLoop(asyncio.SelectorEventLoop):
    # No loopback/self-pipe on Windows. Only timers, synchronous tools and thread futures.
    def __init__(self):
        super().__init__(Poll())

    def _make_self_pipe(self):
        pass

    def _close_self_pipe(self):
        pass

    def _write_to_self(self):
        pass


CANARY = "offline-untrusted-remark-427"
class OfflinePolicy(asyncio.WindowsSelectorEventLoopPolicy):
    def new_event_loop(self):
        return NoSocketLoop()

ACTIONS = (("list_repository_files", {}),
           ("read_file", dict(path=boot.NAMES[0], start_line=1, end_line=4 if boot.CSV else 9)),
           ("run_registered_test", {"test_id": TEST}))


def scripted(n, seen):
    # Offline transport fixtures only. No solution or claim of autonomous choice.
    if n == 1:
        obj = dict(action="plan", plan=dict(objective=CANARY, completion_criteria=["Review evidence"],
                   steps=[dict(id="s"+str(i), tool=name, description="Inspect", expected="Observation")
                          for i, (name, _) in enumerate(ACTIONS)]))
    elif 2 <= n <= 4:
        tool, args = ACTIONS[n-2]
        return dict(role="assistant", content="", tool_calls=[dict(index=0, id="call_" + str(n), type="function",
                    function=dict(name=tool, arguments=json.dumps(args)))])
    elif n == 5:
        obj = dict(action="evaluate", hypotheses=[dict(id="h1", text=CANARY, status="open",
                   reason="Further evidence required", supporting=[next(r["id"] for r in seen if r["kind"] == "file")],
                   contradicting=[], questions=["What remains unverified?"])])
    else:
        obj = dict(action="stop", sufficient=False)
    return dict(role="assistant", content=json.dumps(obj))


def decode(message):
    calls = tuple(ModelToolCall(c["function"]["name"], json.loads(c["function"]["arguments"]), c["id"])
                  for c in message.get("tool_calls", ()))
    return ModelResponse(message["content"], calls)


class ScriptedPeer:
    """The offline response source alone knows the fixture script."""
    def __init__(self, sdk, channel):
        self.sdk, self.channel = sdk, channel

    async def generate(self, request, gate):
        view = json.loads(request.messages[1].content)
        check(view["file_names"] == sorted(boot.NAMES) and len(view["file_names"]) == len(boot.NAMES))
        check(view["evidence"] == [] if gate.turn == 1 else
              all(row["id"] and row["kind"] in KINDS.values() for row in view["evidence"]))
        self.channel.facts.setdefault("index_turns", []).append(gate.turn)
        message = scripted(9-view["turns_including_this"], view["evidence"])
        if self.sdk is None:
            sealed = gate.accept(fixture(body(request)), request.timeout_seconds)
            reply = gate.observe(self.channel.exchange(gate, sealed, message))
            response = decode(reply["choices"][0]["message"])
        else:
            response = await self.sdk.generate(request, gate, message)
        packet = parse(gate.payload)
        suffix = b', "thinking": {"type": "disabled"}'
        from wire import EVALUATE_PROMPT
        if gate.turn == 1 or sha(request.messages[0].content.encode()) == EVALUATE_PROMPT:
            suffix += b', "response_format": {"type": "json_object"}'
        check(gate.expected == body(request) and gate.payload == gate.expected[:-1] + suffix + b"}")
        self.channel.facts.setdefault("fixed_format_turns", []).append("response_format" in packet)
        pending = {name for name, status in view["steps"] if status == "pending"}
        expected = [name for name in KINDS if not pending or name in pending]
        check(packet["tool_choice"] == "auto" and
              [t["function"]["name"] for t in packet["tools"]] == expected and
              CANARY.encode() not in gate.payload)
        self.channel.facts.setdefault("scope_turns", []).append(gate.turn)
        return response


JSON_ACTIONS = ("plan", "revise_plan", "evaluate", "continue", "stop", "request_clarification", "tool_call")
MODEL_ERRORS = ("invalid_decision", "malformed_or_unoffered", "identity_mismatch",
                "provider_failure", "ModelTimeout", "ModelRateLimited")
PRECHECK = ("not_planned_or_permitted", "invalid_arguments", "test_already_attempted")
DENIED = ("validation", "authorization", "unknown_tool", "lifecycle", "deadline")


def label(value, choices):
    return value if type(value) is str and value in choices else "unknown"


def proposal(response):
    if getattr(response, "tool_calls", ()):
        return "native"
    try:
        obj = parse(response.text)
        return label(obj.get("action"), JSON_ACTIONS)
    except (boot.Denied, ValueError, TypeError, AttributeError, RecursionError):
        return "unknown"


def fields(obj, scope, names):
    if type(obj) is not dict:
        return scope + "_non_object"
    missing, extra = set(names.split()) - obj.keys(), obj.keys() - set(names.split())
    if missing and extra:
        return scope + "_missing_extra"
    if missing or extra:
        return scope + ("_missing" if missing else "_extra")


def text_error(value, limit=240):
    if type(value) is not str or not value.strip():
        return "text_invalid"
    if len(value) > limit:
        return "text_length"
    try:
        value.encode()
    except UnicodeError:
        return "text_encoding"


def plan_error(plan, n):
    from agent.context import encode
    from agent.decisions import _identifier, PlanLimits
    limits = PlanLimits()
    error = fields(plan, "plan", "objective steps completion_criteria")
    if error:
        return error
    if len(encode(plan)) > limits.characters:
        return "plan_length"
    steps = plan["steps"]
    if type(steps) is not list:
        return "steps_non_array"
    if not 1 <= len(steps) <= limits.steps:
        return "step_count"
    ids = set()
    for step in steps:
        error = fields(step, "step", "id description tool expected")
        if error:
            return error
        try:
            key = _identifier(step["id"])
        except ValueError:
            return "step_id_invalid"
        if type(step["tool"]) is not str or step["tool"] not in KINDS:
            return "tool_not_bare"
        if key in ids:
            return "step_id_duplicate"
        ids.add(key)
        for field in ("description", "expected"):
            error = text_error(step[field])
            if error:
                return field + "_" + error
    criteria = plan["completion_criteria"]
    if type(criteria) is not list:
        return "criteria_non_array"
    if not 1 <= len(criteria) <= limits.criteria:
        return "criteria_count"
    error = text_error(plan["objective"])
    if error:
        return "objective_" + error
    for item in criteria:
        error = text_error(item)
        if error:
            return "criteria_" + error
    # Prompt limits are narrower than the product parser.
    if len(steps) > 9 - n - 3:
        return "prompt_step_budget"
    if len(criteria) != 1:
        return "prompt_criteria_count"
    return "ok"


def evaluation_error(items, ctx):
    from agent.decisions import _identifier, _hypothesis
    if type(items) is not list or not 1 <= len(items) <= 4:
        return "hypothesis_count_or_type"
    previous = {h.id: h for h in ctx.hypotheses}
    # project() already verified full coverage. The orchestrator remembers this view after generate.
    visible = ctx.evidence
    ids = set()
    for item in items:
        error = fields(item, "hypothesis", "id text status reason supporting contradicting questions")
        if error:
            return error
        try:
            key = _identifier(item["id"])
        except ValueError:
            return "hypothesis_id_invalid"
        if key in ids:
            return "hypothesis_id_duplicate"
        ids.add(key)
        if item["status"] not in ("open", "revised", "rejected"):
            return "hypothesis_status"
        for field in ("text", "reason"):
            error = text_error(item[field])
            if error:
                return "hypothesis_" + error
        for field in ("supporting", "contradicting"):
            refs = item[field]
            if type(refs) is not list or len(refs) > 12 or any(text_error(r, 80) for r in refs):
                return "evidence_format"
        questions = item["questions"]
        if type(questions) is not list or len(questions) > 4 or any(text_error(q) for q in questions):
            return "hypothesis_questions"
        try:
            _hypothesis(item, visible, previous)
        except ValueError as exc:
            return {"Unknown evidence": "evidence_unknown",
                    "Inconsistent hypothesis evidence": "evidence_conflict",
                    "New hypothesis must be open": "hypothesis_revision",
                    "Invalid revision": "hypothesis_revision"}.get(str(exc), "unknown")
    return "ok"


def format_code(n, response, plan, ctx):
    # Diagnostic only. Do not return any decoded value or feed it to the loop.
    from agent.decisions import _unique
    try:
        if response.tool_calls:
            return "native" if len(response.tool_calls) == 1 else "native_count"
        if len(response.text) > 6000:
            return "control_length"
        try:
            obj = json.loads(response.text, object_pairs_hook=_unique)
        except json.JSONDecodeError:
            return "invalid_json"
        except ValueError as exc:
            return "duplicate_key" if str(exc) == "Duplicate JSON key" else "unknown"
        if type(obj) is not dict:
            return "top_non_object"
        if "action" not in obj:
            return "top_missing"
        action = label(obj["action"], JSON_ACTIONS)
        if action == "unknown":
            return "unknown"
        names = {"plan": "plan", "revise_plan": "plan", "evaluate": "hypotheses",
                 "request_clarification": "question", "stop": "sufficient"}
        error = fields(obj, "top", "action " + names.get(action, ""))
        if error:
            return error
        if action in ("plan", "revise_plan"):
            if (action == "plan") != (plan is None):
                return "plan_phase"
            return plan_error(obj["plan"], n)
        if action == "stop":
            return "ok" if type(obj["sufficient"]) is bool else "stop_flag"
        if action == "request_clarification":
            return text_error(obj["question"]) or "ok"
        if plan is None:
            return "plan_required"
        if action == "evaluate":
            return evaluation_error(obj["hypotheses"], ctx)
        return "ok" if action == "continue" else "json_tool_call"
    except Exception:
        return "unknown"


def proposal_record(n, response, plan, ctx=None):
    kind = proposal(response)
    states = [s.status.value for s in plan.steps] if plan else []
    return dict(turn=n, proposal=kind, repeated_plan=kind == "plan" and plan is not None,
                format=format_code(n, response, plan, ctx),
                counts={key:states.count(key) for key in ("pending", "running", "done", "failed")})


def outcome(turn, history):
    action = label(turn.action, (*JSON_ACTIONS, "model", *KINDS))
    reason, executed = "unknown", None
    if action == "model":
        reason = label(turn.outcome, MODEL_ERRORS)
    elif action == "tool_call":
        reason = label(turn.outcome, PRECHECK)
    elif action in KINDS:
        event = next((h for h in history if h.invocation_id == turn.invocation_id and h.tool == action), None)
        if event:
            reason = label(event.status, (*DENIED, "ok", "environment", "timeout", "cancelled", "output_limit"))
            if reason in ("ok", "output_limit"):
                executed = True
        else:
            reason = label(turn.outcome, (*DENIED, *(s.value for s in StopReason)))
    elif action in JSON_ACTIONS:
        reason = label(turn.outcome, ("accepted",))
    if reason in (*MODEL_ERRORS, *PRECHECK, *DENIED, "accepted", *(s.value for s in StopReason)):
        executed = False
    return dict(action=action, outcome=reason, executed="unknown" if executed is None else executed)


def rejected_exchange(run, n, facts, names, *, offered=None):
    import math
    import re
    from sender import ActionFailure

    live = boot.NOTICE is not None
    http = facts.get("sender_stage") == "http"
    stages = {"packet", "frame", "write", "http", "headers"}
    if n == 1:
        stages.add("credential")
    if live:
        stages.update(("dns", "connect", "tls"))
    required = {"intent", "sending", "sent", "failed"}
    if offered is not None:
        required.add("choice")
    if not http:
        check("sender_stage" not in facts and "http_status" not in facts)
        stages.update(("envelope", "received", "structure", "finish_reason", "json_action"))
        required.add("json_failure")
    # At exchange failure no receipt, handoff, tool or decoding marker is possible.
    check(names == {f"{n}.{key}.json" for key in stages | required})

    def marker(key, **fields):
        row = parse(boot.read(run / f"{n}.{key}.json"))
        expected = dict(turn=n, **fields)
        check(type(row) is dict and row.keys() == expected.keys())
        for field, value in expected.items():
            actual = row[field]
            if isinstance(value, type):
                check(type(actual) is value)
            else:
                check(type(actual) is type(value) and actual == value)
        return row

    if offered is not None:
        # Both failures precede Once.observe. Even an offered tool is impossible here.
        check(type(offered) is tuple and offered and all(type(t) is str for t in offered)
              and offered == tuple(t for t in KINDS if t in offered))
        marker("choice", offered=list(offered), proposed="unknown")
    pending = marker("intent", body_sha256=str, bytes=int, deadline=float, status="pending_unknown")
    sending = marker("sending", frame_sha256=str, status="unknown")
    check(0 < pending["bytes"] <= 96034 and math.isfinite(pending["deadline"]) and pending["deadline"] > 0)
    for digest in (pending["body_sha256"], sending["frame_sha256"]):
        check(re.fullmatch("[0-9a-f]{64}", digest))
    marker("sent", dispatch=int(live), status="sent_waiting")
    for key in stages - {"headers"}:
        marker(key, stage=key)
    if http:
        status = facts.get("http_status")
        check(type(status) is int and 100 <= status <= 599 and status != 200)
        marker("headers", stage="headers", http_status=status)
        marker("failed", stage="headers")
        return "provider", "http_failure"
    marker("headers", stage="headers", http_status=200)
    marker("failed", stage="json_action")
    failure = marker("json_failure", stage="json_action", category=str)
    check(failure["category"] in ActionFailure.codes)
    return "response", "reply_rejected"


def classify_reply(run, n, facts, *, offered=None):
    try:
        check(type(n) is int and 1 <= n <= 8)
        names = {p.name for p in run.iterdir() if p.name.startswith(f"{n}.")}
        if facts.get("sender_stage") == "http" or names & {f"{n}.failed.json", f"{n}.json_failure.json"}:
            return rejected_exchange(run, n, facts, names, offered=offered)
        if (run / f"{n}.decoding.json").is_file():
            return "response", "reply_rejected"
    except (boot.Denied, OSError, ValueError, RecursionError):
        pass
    return "transport", "exchange_failed"


def record_turns(run, loop, ctx, calls, facts=None):
    for n in range(1, max(calls, len(loop.turns)) + 1):
        row = (outcome(loop.turns[n-1], ctx.history) if n <= len(loop.turns)
               else dict(action="unknown", outcome="unknown", executed="unknown"))
        if facts is not None:
            faults = facts.setdefault("faults", [])
            here = [f for f in faults if f["turn"] == n]
            if row["outcome"] == "environment" and not here:
                here = [dict(turn=n, stage="tool", category="tool_environment")]
                faults.extend(here)
            if here:
                row["boundary_stage"] = here[0]["stage"]
                row["boundary_category"] = here[0]["category"]
        save(run / f"{n}.loop.json", dict(turn=n, **row))


class Model:
    def __init__(self, task, runtime, repo, facts, issue, files, peer, started, run):
        self.task, self.runtime, self.repo, self.facts = task, runtime, repo, facts
        self.issue, self.files, self.peer = issue, files, peer
        self.end = started + 100
        self.journal = Journal(run, self.end)
        facts["scope"] = self.journal.scope
        self.seen, self.transcript = {}, []
        self.accepted_counts = []
        self.prior_evaluations = 0
        self.failed = False

    async def accept_reply(self, safe, gate, visible):
        n, deadline = gate.turn, gate.deadline
        try:
            response = await self.peer.generate(safe, gate)
        except BaseException:
            if (self.journal.run / f"{n}.decoding.json").is_file():
                save(self.journal.run / f"{n}.decode_failed.json",
                     dict(turn=n, sdk=self.facts["sdk"] != "none"))
            raise
        finally:
            save(self.journal.run / f"{n}.choice.json",
                 dict(turn=n, offered=[t.name for t in safe.tools],
                      proposed=getattr(gate, "proposed", "unknown")))
        save(self.journal.run / f"{n}.decoded.json", dict(turn=n, sdk=self.facts["sdk"] != "none"))
        plan = getattr(getattr(self, "ctx", None), "plan", None)
        save(self.journal.run / f"{n}.proposal.json",
             proposal_record(n, response, plan, getattr(self, "ctx", None)))
        check(gate.entries == 1 and time.monotonic() < deadline)
        try:
            response.validate(safe)
        except BaseException:
            save(self.journal.run / f"{n}.runtime_rejected.json", dict(turn=n))
            raise
        self.journal.finish(n, visible)
        return response

    async def generate(self, request):
        n = self.task.budget.model_calls
        stage, category = "local", "budget_or_sequence"
        try:
            check(not self.failed)
            self.failed = True
            n = self.task.budget.model_calls
            check(n == len(self.transcript)+1 <= 8)
            self.accepted_counts.append(len(self.ctx.hypotheses))
            deadline = min(self.end, time.monotonic() + min(request.timeout_seconds, 30))
            check(deadline-time.monotonic() >= 1)
            for event in self.ctx.history:
                if event.status != "ok":
                    stage, category = "history", "non_success"
                    raise boot.Denied()
            stage, category = "projection", "projection_failed"
            safe, rows = project(self.task, self.ctx, request, self.runtime, self.repo, self.issue,
                                 self.files, self.prior_evaluations)
            if self.ctx.plan and any(s.status.value == "pending" for s in self.ctx.plan.steps):
                self.prior_evaluations = len(self.ctx.hypotheses)
            raw = body(safe)
            check(CANARY.encode() not in raw)
            gate = Once(raw, deadline, self.journal, n)
            offered = tuple(t.name for t in safe.tools)
            stage = "exchange"
            response = await self.accept_reply(safe, gate, len(rows))
            payload = gate.payload
            for row in rows:
                self.seen[row["id"]] = row
            self.facts["feedback"] = len(self.seen)
            self.transcript.append(dict(turn=n, bytes=len(payload), sha256=sha(payload),
                                        input_tokens=response.usage.input_tokens,
                                        output_tokens=response.usage.output_tokens,
                                        evidence=[r["id"] for r in rows]))
            self.failed = False
            return response
        except Exception as exc:
            if stage == "exchange":
                stage, category = classify_reply(self.journal.run, n, self.facts, offered=offered)
            self.facts.setdefault("faults", []).append(dict(turn=n, stage=stage, category=category))
            self.facts["boundary"] = type(exc).__name__ if isinstance(exc, (boot.Denied, KeyError,
                ValueError, TypeError, AttributeError)) and type(exc).__module__ in ("builtins","__main__") else "blocked"
            raise ModelProviderError("Stopped") from None


def case_states(task):
    import re
    ids = ("plain", "empty", "quoted_comma", "escaped_quote", "mixed")
    results = []
    for index, r in enumerate(task.test_results):
        if (r.task_id, r.commit_id, r.test_id) != (task.task_id, TARGET, TEST):
            continue
        text = r.summary if type(r.summary) is str else ""
        states = dict.fromkeys(ids, "未知")
        rows = text.split("\n")
        if (r.started is True and r.tests_run == 5 and r.execution_status.value == "completed"
                and rows[0].startswith(f"{TEST}　completed / {r.test_outcome.value}　登记 5 例，")):
            seen = set()
            for row in rows[1:]:
                m = re.fullmatch(r"(通过|失败|异常|跳过|未确认)　#([1-5]) ([a-z_]+)(?: .*)?", row)
                if not m or m[3] != ids[int(m[2])-1] or m[3] in seen:
                    states = dict.fromkeys(ids, "未知")
                    break
                seen.add(m[3])
                if m[1] in ("通过", "失败"):
                    states[m[3]] = m[1]
        results.append(dict(result_index=index, summary_sha256=sha(text.encode("utf8","surrogatepass")), cases=states))
    return results


def complete_lines(first, physical, original, projected, excerpt):
    # Both the repository reader and context projection can cut the final line.
    raw = original.split("\n")
    shown = projected.split("\n")
    if len(raw) != len(shown) or len(raw) != len(physical):
        return []
    limit = 501 if len(projected) > 512 else len(projected)
    if excerpt != projected[:limit] + ("[truncated]" if limit < len(projected) else ""):
        return []
    result, offset = [], 0
    for i, line in enumerate(shown):
        offset += len(line)
        if offset > limit:
            break
        if (physical[i] is not None and physical[i].replace("\0", "[redacted]") == raw[i]
                and line.replace("[redacted]", "").strip()):
            result.append(first+i)
        offset += 1
    return result


def observation(report, loop, model, rows, files, run):
    from local import reader, lines
    from agent.context import project_source
    from controlled import TASK
    tests = {t.evidence_id:t for t in report.tests}
    for safe in rows:
        key = safe["id"]
        if safe["kind"] == "file":
            path, a, b = safe["path"], safe["first"], safe["last"]
            physical = list(reader.visible_lines(files[path].decode("utf8")))[a-1:b]
            original = lines(files, path, a, b)
            safe["lines"] = complete_lines(a, physical, original, project_source(original),
                                           model.seen[key]["excerpt"])
        elif key in tests:
            safe.update(result_index=tests[key].result_index, started=tests[key].started)
    accepted = [n for n,t in enumerate(loop.turns, 1)
                if t.action == "evaluate" and t.outcome == "accepted"]
    last = accepted[-1] if accepted else None
    latest = {h.id:i for i,h in enumerate(report.hypotheses)}
    flag = None
    if loop.turns and loop.turns[-1].action == "stop" and loop.turns[-1].outcome == "accepted":
        flag = report.sufficient or "Insufficient source support for the proposed stop" in loop.limitations
    return dict(job=TASK, evaluation=last, stop_flag=flag, runtime=report.state.value,
                visible=model.transcript[last-1]["evidence"] if last and last <= len(model.transcript) else [],
                accepted_counts=model.accepted_counts,
                hypotheses=[dict(index=i, latest=latest[h.id], status=h.status.value, questions=len(h.questions))
                            for i,h in enumerate(report.hypotheses)],
                stages={p.name:sha(boot.read(p)) for p in run.glob("[1-8].*.json")})


def execute(mode, run, facts, issue, files):
    asyncio.set_event_loop_policy(OfflinePolicy())
    started = json.loads(boot.read(run / "clock.json"))["start"]
    check(0 <= time.monotonic()-started < 100)
    live = mode == "live"
    check(live == (boot.NOTICE is not None))
    facts.update(environment="container" if mode in ("docker","live") else "fixture_ports",
                 model="deepseek-flash" if live else "scripted", thinking="disabled", dispatch=0, sdk="none" if mode == "unit" else "0.1.9")
    boot.stage = "setup"
    manager, env, repo = services(mode, run, files, started)
    # Charge launch, verification and setup against Runtime's first timestamp as well.
    initial = [started]
    runtime = TaskRuntime(env, Issue(issue), clock=lambda: initial.pop() if initial else time.monotonic())
    task = channel = None
    try:
        boot.stage = "create_task"
        with source(files):
            task = runtime.create_task(REPO, QUESTION, TARGET)
        check(task.budget.deadline_monotonic == started + 120)
        if mode in ("docker","live"):
            repo.bind_issue(task.task_id, task.issue)
        check(task.workspace.commit_id == TARGET and {e.test_id:e.description for e in task.catalog} == CATALOG)
        facts["catalog_count"] = len(task.catalog)
        facts["prescan"] = "completed"
        boot.stage = "adapter"
        repo = IndexedRepository(repo, task, files, facts)
        model = Model(task, runtime, repo, facts, issue, files, None, started, run)
        channel = Channel(run, facts, model.end)
        sdk = None if mode == "unit" else CheckedSDK(facts, channel)
        model.peer = sdk if live else ScriptedPeer(sdk, channel)
        boot.stage = "investigate"
        with asyncio.Runner(loop_factory=NoSocketLoop) as runner:
            result = runner.run(investigate(task, runtime, repo, model, allow_tests=True,
                limits=LoopLimits(retries=0, invalid=1), on_context=lambda c: setattr(model, "ctx", c)))
        if boot.CSV:
            facts["case_states"] = case_states(task)
        record_turns(run, result.loop, model.ctx, task.budget.model_calls, facts)
        facts.update(provider_failures=sum(f["stage"] == "provider" for f in facts["faults"]),
                     requests=sum((run / f"{i}.intent.json").is_file() for i in range(1, 9)),
                     sent=sum((run / f"{i}.sent.json").is_file() for i in range(1, 9)),
                     confirmed=sum((run / f"{i}.receipt.json").is_file() for i in range(1, 9)),
                     live_transport=live)
        facts.update(stop=result.loop.reason.value, model_calls=task.budget.model_calls,
                     tool_calls=result.loop.tool_calls, saved=len(task.test_results),
                     consumed=task.budget.consumed_test_runs, reserved=task.budget.reserved_test_slots)
        if not live:
            check(facts["index_turns"] == list(range(1, task.budget.model_calls+1)))
        if sdk:
            check(facts["sdk_prepared"] == facts.get("sdk_encoded") == task.budget.model_calls
                  == facts.get("capture") == facts.get("native"))
        boot.stage = "report"
        validator = ReportValidator(task, result)
        report = validator.build()
        facts.update(report_json=sha(validator.json(report).encode()),
                     report_md=sha(validator.markdown(report).encode()))
        if not live:
            check(report.reason == StopReason.NO_USEFUL_ACTION and report.model_calls == 6 and
                  report.tool_calls == 3 and report.consumed_runs == len(report.tests) == len(task.test_results) == 1
                  and report.tests[0].result_index == 0 and not report.sufficient and len(report.hypotheses) == 1)
        check(model.seen.keys() <= {e.evidence_id for e in report.evidence})
        check(all(set(h.supporting+h.contradicting) <= model.seen.keys() for h in report.hypotheses))
        for e in report.evidence:
            if e.evidence_id not in model.seen:
                check(live)
                continue
            row = model.seen[e.evidence_id]
            check(e.commit_id == TARGET and e.source_type == row["kind"] and
                  (e.path, e.start_line, e.end_line) == (row.get("path"), row.get("first"), row.get("last")))
            if "excerpt" in row:
                check(row["excerpt"] == e.excerpt)
        if not live:
            check(len(report.evidence) == len(model.seen))
        safe_rows = [{**{k:v for k,v in row.items() if k not in ("excerpt","description")},
                      "digest":sha(json.dumps(row, sort_keys=True).encode())} for row in model.seen.values()]
        save(run / "visibility.json", dict(local_synthetic=True, mode=mode, model=facts["model"],
            target=TARGET, task=task.task_id, turns=model.transcript, evidence=safe_rows,
            **observation(report, result.loop, model, safe_rows, files, run),
            hypothesis_support=[list(h.supporting) for h in report.hypotheses],
            contrary=[list(h.contradicting) for h in report.hypotheses], sufficient=report.sufficient,
            unseen=len(report.evidence)-len(model.seen), saved_indices=[t.result_index for t in report.tests]))
        facts["visibility_sha256"] = sha(boot.read(run / "visibility.json"))
        check(not model.failed and report.model_calls == len(model.transcript) == facts["final_checked"]
              and 1 <= report.model_calls <= 8 and not task.budget.reserved_test_slots
              and report.consumed_runs <= 2 and report.reason not in (
                  StopReason.INVALID_ACTION_LIMIT, StopReason.UNRECOVERABLE_ERROR, StopReason.DEADLINE_EXCEEDED))
        channel.close()
        facts["sender_imports_sha256"] = sha(boot.read(run / "sender-imports.json"))
        if not live:
            boot.stage = "counterexamples"
            from negatives import verify
            with asyncio.Runner(loop_factory=NoSocketLoop) as runner:
                runner.run(verify(mode, task, runtime, repo, model, report, validator, facts, run))
    finally:
        prior = boot.stage
        boot.stage = "cleanup"
        try:
            if channel:
                channel.close()
        finally:
            if task:
                env.cleanup_workspace(task.task_id)
        released(manager, mode, facts)
        if task:
            try:
                manager.manifest(task.task_id)
            except Exception:
                facts["revoked"] = True
            else:
                raise boot.Denied()
        boot.stage = prior
    facts["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    check(facts["elapsed_ms"] < 120000)
