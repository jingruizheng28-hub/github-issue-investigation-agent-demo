from boot import CSV
"""Closed-value test receipts only. Mutations are private in-memory inputs or new work files."""
from dataclasses import replace
import json
import socket
import time
from types import SimpleNamespace
import stat
from boot import (check, Denied, exact, sha, save, oid, tree, regular, TARGET, SAMPLE, NAMES,
                  MODES, ISSUE, read, SRC)
from agent.budget import BudgetState, BudgetConfig, ModelBudgetExceeded
from agent.context import InvestigationContext, ContextBuilder, encode
from agent.model import (ModelRequest, ModelToolCall, ModelResponse, ModelRateLimited,
                         ModelTimeout, ModelProviderError, MalformedResponse)
from agent.investigation import investigate
from agent.loop import LoopLimits, StopReason
from agent.tools import ToolExecutor
from agent.decisions import parse_decision, PlanLimits
from boundary import Once, fixture, frame, URL, project, body, project_evidence, KINDS
from local import TEST, Issue, lines
from gate import Journal, require_external, scope_id


def registry_checks(refuse, passed):
    # Pure event replay. No registry calls, operator input or live sender.
    import winreg
    from sender import RegistryAudit, registry_event, validate_value, MARK

    root = -2147483647
    opened = ("winreg.OpenKey", (root, "Environment", 1))
    result = ("winreg.OpenKey/result", (44,))
    name = "DEEPSEEK_API_KEY"
    query = ("winreg.QueryValue", (44, None, name))

    def replay(*events):
        audit = RegistryAudit()
        for event in events:
            if type(event) is int:
                audit.bind(event)
            else:
                registry_event(True, audit, *event)
        return audit

    good = (opened, result, 44, query)
    check(replay(*good).stage == "done")
    check(replay((opened[0], (winreg.HKEY_CURRENT_USER, "Environment", 1)),
                 (result[0], (-16,)), (1 << 64)-16, (query[0], (-16, None, name))).stage == "done")
    validate_value("OfflineSample", winreg.REG_SZ)
    passed.append("registry_order_and_binding")
    refuse("registry_offline", lambda: registry_event(False, RegistryAudit(), *opened))
    refuse("registry_outside_window", lambda: registry_event(True, None, *opened))
    for label, args in [
        ("root", (winreg.HKEY_LOCAL_MACHINE, "Environment", 1)),
        ("alias", (root + (1 << 32), "Environment", 1)),
        ("overflow", (winreg.HKEY_CURRENT_USER + (1 << 64), "Environment", 1)),
        ("subkey", (root, "Environment\\Other", 1)),
        ("access", (root, "Environment", winreg.KEY_READ)),
        ("bool", (root, "Environment", True)),
        ("extra", (*opened[1], 0)),
    ]:
        refuse("registry_open_"+label, lambda: replay((opened[0], args)))
    for label, events in [
        ("early", (query,)), ("result_first", (result,)), ("no_result", (opened, 44)),
        ("zero", (opened, (result[0], (0,)))), ("bad_result", (opened, (result[0], (44, 44)))),
        ("unbound", (opened, result, query)), ("mismatch", (opened, result, 48)),
        ("duplicate_open", (opened, opened)), ("duplicate_result", (opened, result, result)),
        ("repeat", (*good, query)), ("other", (*good[:3], ("winreg.EnumValue", (44, 0)))),
    ]:
        refuse("registry_"+label, lambda: replay(*events))
    for label, args in [
        ("handle", (48, None, name)), ("old_slot", (44, name, "OfflineOther")),
        ("empty_slot", (44, "", name)), ("name", (44, None, "OfflineOther")),
        ("short", (44, name)), ("long", (*query[1], 0)),
    ]:
        refuse("registry_query_"+label, lambda: replay(*good[:3], (query[0], args)))
    for label, value, kind in [
        ("expand", "OfflineSample", winreg.REG_EXPAND_SZ), ("type", b"OfflineSample", 1),
        ("marker", MARK, 1), ("empty", "", 1), ("invalid", "OfflineSample\r\n", 1),
    ]:
        refuse("registry_value_"+label, lambda: validate_value(value, kind))


async def verify(mode, task, runtime, repo, model, report, validator, facts, run):
    passed = facts["negative_checks"] = []

    def refuse(label, fn, errors=(Denied,)):
        try:
            fn()
        except errors:
            passed.append(label)
            return
        raise Denied()

    registry_checks(refuse, passed)
    scratch = run / "negative"
    scratch.mkdir()
    path = scratch / "item"
    path.write_bytes(b"unit")
    pins = {"item": sha(b"unit")}
    exact(scratch, pins)
    refuse("missing", lambda: exact(scratch, {**pins, "other": pins["item"]}), (Denied, FileNotFoundError))
    refuse("digest", lambda: exact(scratch, {"item": sha(b"other")}))
    refuse("type", lambda: regular(scratch))
    class Junction:
        def lstat(self):
            return SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
    refuse("reparse_flag", lambda: regular(Junction(), True))
    (scratch / "agent.py").write_bytes(b"")
    refuse("shadow", lambda: exact(scratch, pins))
    refuse("driver_pin", lambda: read(path, ISSUE))
    refuse("source_as_issue", lambda: read(SRC / "agent/tools.py", ISSUE))
    ids = {k: oid("blob", v) for k,v in model.files.items()}
    ids[NAMES[0]] = oid("blob", b"other")
    refuse("sample_tree", lambda: check(oid("tree", tree(ids)) == SAMPLE))
    refuse("wrong_alias", lambda: Issue(model.issue).fetch_issue("not-local", 1))
    refuse("nonfixture", lambda: lines(model.files, "../other.py", 1, 2))
    refuse("live_not_a_mode", lambda: check("live" in MODES))
    refuse("offline_not_grant", lambda: require_external(scope_id(), None, None))
    refuse("self_approval", lambda: require_external(scope_id(), True, True))
    refuse("once", lambda: save(run / "once.lock", {}), (FileExistsError,))
    ledger = Journal(scratch, time.monotonic()+30)
    ledger.begin(1, b"offline", time.monotonic()+10)
    refuse("pending_replay", lambda: ledger.begin(1, b"offline", time.monotonic()+10))
    refuse("pending_next", lambda: ledger.begin(2, b"offline", time.monotonic()+10))
    refuse("pending_reopen", lambda: Journal(scratch, time.monotonic()+30), (FileExistsError,))
    refuse("network", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM))
    refuse("network6", lambda: socket.socket(socket.AF_INET6, socket.SOCK_STREAM))

    ctx = model.ctx
    tools = ToolExecutor(runtime, task, repo, ctx, allow_tests=True)
    view = ContextBuilder().build(ctx, tools=tools.definitions())
    req = ModelRequest(view.messages, tools.definitions(), 15, 1500)
    def render(q=req, c=ctx, issue=model.issue):
        return body(project(task, c, q, runtime, repo, issue, model.files)[0])
    payload = render()
    refuse("extra_issue", lambda: render(issue=model.issue+" more"))
    refuse("tool_schema", lambda: render(replace(req, tools=(replace(req.tools[0], description="more"), *req.tools[1:]))))
    refuse("extra_message", lambda: render(replace(req, messages=req.messages + req.messages[:1])))
    refuse("false_report", lambda: validator.validate(replace(report, commit_id="0"*40)), (ValueError,))
    refuse("inflated_claim", lambda: validator.validate(replace(report, sufficient=True)), (ValueError,))
    refuse("unseen_ref", lambda: parse_decision(ModelResponse(encode(dict(action="evaluate",
        hypotheses=[dict(id="new", text="unsure", status="open", reason="unknown",
                         supporting=["invented"], contradicting=[], questions=[])]))), ctx, set(KINDS),
        PlanLimits()), (ValueError,))
    shadow = InvestigationContext.restore(task, ctx.snapshot())
    shadow.task_id = "foreign"
    refuse("cross_task", lambda: project_evidence(task, shadow, model.files))
    shadow = InvestigationContext.restore(task, ctx.snapshot())
    key = next(k for k,e in shadow.evidence.items() if e.source_type == "file")
    shadow._evidence[key] = replace(shadow.evidence[key], excerpt="other")
    refuse("edited_evidence", lambda: project_evidence(task, shadow, model.files))
    obj = json.loads(req.messages[1].content)
    obj.update(history=["untrusted"], plan="arbitrary", worker="canary", repository="host")
    dirty = replace(req, messages=(replace(req.messages[0], content="host"),
                                  replace(req.messages[1], content=encode(obj))))
    check(render(dirty) == payload)
    passed.append("history_removed")
    obj["evidence"].pop()
    refuse("omitted_evidence", lambda: render(replace(req, messages=(
        req.messages[0], replace(req.messages[1], content=encode(obj))))))
    shadow = replace(task)
    shadow.test_results.append(replace(task.test_results[0], summary="other"))
    refuse("altered_test", lambda: project_evidence(shadow, ctx, model.files))
    streams = replace(task)
    streams.test_results.append(replace(task.test_results[0], stdout="worker", stderr="raw"))
    check(project_evidence(streams, ctx, model.files) == project_evidence(task, ctx, model.files))
    passed.append("streams_removed")

    for label, name, args in [
        ("path_escape", "read_file", {"path":"../"+NAMES[0],"start_line":1,"end_line":2}),
        ("boolean", "read_file", {"path":NAMES[0],"start_line":True,"end_line":2}),
        ("authority", "run_registered_test", {"test_id":TEST,"task_id":task.task_id}),
        ("unknown_tool", "shell", {}),
        ("overlong", "search_code", {"query":"a"*161})]:
        refuse(label, lambda: tools._registry.validate(ModelToolCall(name,args), tools._permissions, 2048),
               (ValueError, LookupError))
    isolated = replace(task, budget=BudgetState(BudgetConfig()))
    check(runtime.run_registered_test(isolated, "unknown").started is False and
          isolated.budget.consumed_test_runs == 0 and len(isolated.test_results) == 1)
    passed.append("unregistered")

    def new():
        return Once(payload, time.monotonic()+10)
    for label, change in [
        ("method", lambda q: setattr(q,"method","GET")),
        ("redirect", lambda q: setattr(q,"full_url",URL+"/other")),
        ("query", lambda q: setattr(q,"full_url",URL+"?x")),
        ("proxy", lambda q: q.set_proxy("invalid.invalid","https")),
        ("extra_header", lambda q: q.add_header("X-Other","none")),
        ("hidden_header", lambda q: q.add_unredirected_header("Authorization","none")),
        ("credential_marker", lambda q: q.add_header("Authorization","none")),
        ("raw_suffix", lambda q: setattr(q,"data",q.data+b" ")),
        ("duplicate_field", lambda q: setattr(q,"data",b'{"model":"other",'+q.data[1:])),
        ("arbitrary_text", lambda q: setattr(q,"data",q.data.replace(b"untrusted", b"unrelated")))]:
        q = fixture(payload)
        change(q)
        refuse(label, lambda: new().accept(q, 2))
    one = new()
    sealed = one.accept(fixture(payload), 2)
    refuse("retry", lambda: one.accept(fixture(payload), 2))
    refuse("frame_injection", lambda: one.validate(URL, sealed.replace(b"\r\n\r\n", b"\r\nX: y\r\n\r\n")))
    refuse("address_change", lambda: one.validate(URL+"#", sealed))
    refuse("timeout", lambda: Once(payload, time.monotonic()-1).accept(fixture(payload), 1))
    refuse("timeout_over", lambda: new().accept(fixture(payload), 31))

    now = [0.]
    budget = BudgetState(BudgetConfig(), clock=lambda: now[0])
    for _ in range(8):
        check(budget.begin_model_call()[:2] == (30, 1500))
    refuse("model_nine", budget.begin_model_call, (ModelBudgetExceeded,))
    check(budget.effective_test_timeout() == 15)
    for started in (False, True, True):
        check(budget.reserve_test_slot() and not budget.reserve_test_slot())
        budget.settle_test_slot(started=started)
    check(not budget.reserve_test_slot() and budget.consumed_test_runs == 2)
    passed.append("quota")
    budget = BudgetState(BudgetConfig(), clock=lambda: now[0])
    now[0] = 99
    check(budget.effective_test_timeout() == budget.begin_model_call()[0] == 1)
    now[0] = 99.1
    check(not budget.reserve_test_slot())
    refuse("reserve", budget.begin_model_call, (ModelBudgetExceeded,))
    now[0] = 120
    check(budget.is_expired())
    passed.append("task_end")

    for error, reason in [(ModelRateLimited, StopReason.UNRECOVERABLE_ERROR),
                          (ModelTimeout, StopReason.UNRECOVERABLE_ERROR),
                          (ModelProviderError, StopReason.UNRECOVERABLE_ERROR),
                          (MalformedResponse, StopReason.INVALID_ACTION_LIMIT)]:
        class Unavailable:
            async def generate(self, request):
                raise error()
        isolated = replace(task, budget=BudgetState(BudgetConfig()))
        stopped = await investigate(isolated, runtime, repo, Unavailable(),
                                    limits=LoopLimits(retries=0, invalid=1))
        check(stopped.loop.reason == reason and isolated.budget.model_calls == 1
              and not stopped.loop.tool_calls and not isolated.test_results)
        passed.append(error.__name__)


    import controlled
    from wire import final, Channel, parse
    manifest = controlled.scope()
    entry = sha(read(controlled.ROOT / controlled.ENTRY))
    sample = dict(reviewer="02", operator="04", task="offline-invalid", entry=controlled.ENTRY,
                  entry_sha256=entry, scope=manifest, provider="deepseek", model="deepseek-flash",
                  thinking={"type":"disabled"}, tasks=1)
    record = json.dumps(sample).encode()
    def verify_record(data, notice=None):
        controlled.verify(data, notice or sha(data), manifest, entry, "offline-invalid")
    verify_record(record)
    check(controlled.operator(["--04-once",sha(record)]) == sha(record))
    passed.append("in_memory_review_only")
    refuse("no_operator",lambda: controlled.operator([sha(record)]), (ValueError,))
    refuse("wrong_notice",lambda: verify_record(record, sha(b"other")), (ValueError,))
    refuse("duplicate_review",lambda: verify_record(b'{"tasks":1,'+record[1:]), (ValueError,))
    refuse("wrong_task",lambda: controlled.verify(record,sha(record),manifest,entry,controlled.TASK),(ValueError,))
    for field, bad in [("reviewer","04"),("scope","0"*64),("entry_sha256","1"*64),("tasks",True),
                       ("thinking",{"type":"enabled"}),("provider","other"),("model","other"),("extra",0)]:
        refuse("review_"+field,lambda: verify_record(json.dumps({**sample, field:bad}).encode()),(ValueError,))
    check(controlled.RUN.parent == run.parent and controlled.RUN != run)
    controlled.consume(scratch / "consumed")
    refuse("task_lock_reopen",lambda:controlled.consume(scratch / "consumed"),(FileExistsError,))
    check(parse(final(payload))["thinking"] == {"type":"disabled"})
    refuse("thinking_missing",lambda:new().validate(URL,frame(payload)))
    refuse("thinking_changed",lambda:new().validate(URL,frame(final(payload).replace(b"disabled",b"enabled"))))
    refuse("thinking_native_extra",lambda:final(final(payload)))
    refuse("reasoning_in_reply",lambda:parse(b'{"message":{"reasoning_content":"invalid"}}'))
    # Each fault uses a fresh, explicitly offline channel, the same child and final HTTP parser.
    where = scratch / "ready"
    controlled.consume(where)
    state = dict(mode=mode,dispatch=0)
    start = time.monotonic()
    end = start + 1.5
    Journal(where,end)
    refuse("pipe_ready",lambda:Channel(where,state,end,"ready"),(Denied,OSError))
    check(state["ready_timeout"] and state["sender_reaped"] and not state.get("sender_ready")
          and state["dispatch"] == 0 and not (where/"1.intent.json").exists()
          and parse(read(where/"ready-hang.json")) == {"waiting":True}
          and end-.05 <= time.monotonic() < start+4)
    facts["ready_hang_ms"] = int((time.monotonic()-start)*1000)
    passed.append("ready_timeout_reaped")
    # Fault channels each start at turn one. Rebuild its original projection
    # independently of the detached post-loop samples exercised above.
    first = replace(task, budget=BudgetState(BudgetConfig()))
    first.catalog = task.catalog.copy()
    first.budget.begin_model_call()
    empty = InvestigationContext(first)
    view = ContextBuilder().build(empty, tools=req.tools)
    safe, rows = project(first, empty, replace(req, messages=view.messages), runtime, repo,
                         model.issue, model.files)
    check(not rows)
    plan_checks(body(safe), payload, facts)
    payload = body(safe)
    auth_faults = ("missing","empty","invalid")
    for fault in (*auth_faults,"hang","error","rate","redirect","reasoning"):
        where = scratch / fault
        controlled.consume(where)
        end = time.monotonic()+15
        journal = Journal(where,end)
        state = dict(mode=mode,dispatch=0)
        channel = Channel(where,state,end,fault)
        try:
            start = time.monotonic()
            deadline = start + (.6 if fault == "hang" else 4)
            gate = Once(payload,deadline,journal,1)
            def attempt():
                return channel.exchange(gate,frame(final(payload)),dict(role="assistant",content="{}"))
            if mode != "unit" and fault in ("hang","error"):
                sdk = model.peer.sdk
                old_channel, old_facts = sdk.channel, sdk.facts
                state.update(sdk_prepared=0, sdk_encoded=0)
                sdk.channel, sdk.facts = channel, state
                try:
                    await sdk.generate(safe,gate,dict(role="assistant",content="{}"))
                except ModelProviderError:
                    check(state["native"] == state["capture"] == state["sdk_prepared"] ==
                          state["sdk_encoded"] == gate.entries == 1)
                    facts.setdefault("sdk_fault_attempts",{})[fault] = state["capture"]
                    passed.append("pipe_"+fault)
                else:
                    raise Denied()
                finally:
                    sdk.channel, sdk.facts = old_channel, old_facts
            else:
                check(gate.accept(fixture(payload),1) == frame(final(payload)))
                refuse("pipe_"+fault,attempt,(Denied,OSError))
            check(state["dispatch"] == 0 and state["sender_reaped"] and channel.failed and
                  channel.count == 1 and time.monotonic()-start < 5 and
                  not (where/"1.receipt.json").exists() and not (where/"1.done.json").exists())
            if fault in auth_faults:
                check(state["sender_stage"] == "credential" and state["credential_rejected"] == 1
                      and (where/"1.intent.json").is_file() and not (where/"1.sending.json").exists()
                      and not (where/"1.sent.json").exists())
                facts.setdefault("offline_auth_rejected",{})[fault] = state["credential_rejected"]
                passed.append("before_connect_"+fault)
            else:
                check(parse(read(where/"1.sending.json"))["status"] == "unknown")
            if fault in ("rate","redirect"):
                check(state["sender_stage"] == "http" and
                      state["http_status"] == {"rate":429,"redirect":302}[fault])
                from session import classify_reply
                check(classify_reply(where, 1, state) == ("provider", "http_failure"))
                passed.append("http_"+str(state["http_status"]))
            if fault == "hang":
                check(time.monotonic() >= deadline and not (where/"1.sent.json").exists())
            refuse("retry_"+fault,attempt)
            refuse("advance_"+fault,lambda:journal.begin(2,final(payload),end))
            refuse("reopen_"+fault,lambda:Journal(where,end),(FileExistsError,))
        finally:
            channel.close()

    check(len(passed) == 149)
    await index_checks(task, runtime, repo, model, facts, scratch)
    phase_checks(run, facts, model.ctx)
    scope_checks(req, facts, run, ctx.plan)
    diagnostics(mode, run, scratch, facts)
    action_checks(mode, scratch, payload, facts)
    await model_failure_checks(mode, scratch, first, runtime, repo, model,
                               replace(req, messages=view.messages), facts)
    from session import Model
    for failure in ("decode_failed", "runtime_rejected"):
        where = scratch / failure
        where.mkdir()
        end = time.monotonic()+10
        journal = Journal(where,end)
        journal.begin(1,b"offline",end)
        gate = Once(payload,end,journal,1)
        gate.entries = 1
        marker = dict(turn=1,sdk=mode != "unit")
        def reject(_):
            raise ValueError("private-canary")
        async def generate(request, current):
            save(where/"1.decoding.json",marker)
            if failure == "decode_failed":
                reject(request)
            return SimpleNamespace(validate=reject)
        stub = SimpleNamespace(peer=SimpleNamespace(generate=generate),journal=journal,facts=facts)
        try:
            await Model.accept_reply(stub,req,gate,0)
        except ValueError:
            check(parse(read(where/f"1.{failure}.json")) ==
                  (marker if failure == "decode_failed" else dict(turn=1)))
            check((where/"1.decoded.json").exists() == (failure == "runtime_rejected"))
            check(not (where/"1.done.json").exists() and journal.pending == journal.next == 1)
            facts["diagnostics"].append(failure)
        else:
            raise Denied()


def plan_checks(first, last, facts):
    import sender
    from wire import final, parse, encode as dump
    check(facts["fixed_format_turns"] == [True, False, False, False, True, False])
    suffix = b', "response_format": {"type": "json_object"}'
    base = first[:-1] + b', "thinking": {"type": "disabled"}}'
    if CSV:
        check(len(base) == 7163 and sha(base) == "a1af6fb290301d380e42afc2e849462a1ed0c3cca98000b9506b9483ed17afe8")
        good = base[:-1] + suffix + b"}"
        check(len(first) == 7129 and len(good) == 7207 and sha(good) == "6b725469f9c48842c992643dce207c64bc5670ca9fdaaa4af89c1cfae89a1308")
    else:
        check(len(base) == 8001 and sha(base) == "4bd227719ce5289caa38d06a1002a1911a84243d0daaf9f8f3fe01273666dafa")
        good = base[:-1] + suffix + b"}"
    later = final(last, 6)
    check(final(first, 1) == good and len(parse(good)["tools"]) == 6 and
          later == last[:-1] + b', "thinking": {"type": "disabled"}}')
    end = time.monotonic() + 10
    def denied(fn):
        try:
            fn()
        except Denied:
            return
        raise AssertionError()

    def packet(n, native, payload):
        return dict(turn=n, deadline=end, native=native.decode(), sealed=frame(payload).decode(), mock={})

    def send(n, data):
        # No journal here. Any attempt to read intent or proceed past validation fails the test.
        sender._send(None, n, data, dict(end=end), False, None, None, None)

    def altered(i, value):
        doc = parse(first)
        doc["messages"][i]["content"] = value
        return dump(doc)

    wrong = altered(0, parse(last)["messages"][0]["content"])
    changed = altered(1, parse(first)["messages"][1]["content"] + " ")
    injected = first[:-1] + suffix + b"}"
    large = altered(0, "x"*96001)
    native_cases = [(n, first) for n in (True, False, 1.0, "1", None, 0, 2, 9)]
    native_cases += [(1, last), (1, wrong), (1, changed), (1, injected), (1, good),
                     (1, large), (5, last), (6, last[:-1] + suffix + b"}")]
    for n, raw in native_cases:
        denied(lambda: Once(raw, end, turn=n).accept(fixture(raw), 1))
        denied(lambda: send(n, packet(n, raw, good)))
    for turn in (True, 1.0, 2):
        denied(lambda: send(1, packet(turn, first, good)))
    denied(lambda: send(1, dict(packet(1, first, good), response_format={})))
    frames = [(1, first, bad) for bad in (base, good[:-1] + suffix + b"}",
              good.replace(b"json_object", b"text"), good[:-2] + b', "extra": 0}}',
              good + b" " * (96035-len(good)))]
    from boundary import instructions
    for pending in (False, True):
        doc = parse(last)
        system, user = doc["messages"]
        view = parse(user["content"])
        view.update(turns_including_this=2, evaluations=[])
        steps = view["steps"]
        steps.extend([steps[0].copy(), steps[1].copy()])
        if pending:
            steps[-1][1] = "pending"
        system["content"] = instructions(steps, False)
        user["content"] = dump(view).decode()
        raw = dump(doc)
        plain = raw[:-1] + b', "thinking": {"type": "disabled"}}'
        formatted = plain[:-1] + suffix + b"}"
        expected = plain if pending else formatted
        check(final(raw, 7) == expected)
        frames.append((7, raw, formatted if pending else plain))
        if not pending:
            frames.append((7, raw, formatted.replace(b"json_object", b"text")))
        system["content"] += " "
        denied(lambda: final(dump(doc), 7))
    facts["synthetic_eval_turn"] = 7
    frames.append((6, last, later[:-1] + suffix + b"}"))
    for n, raw, bad in frames:
        gate = Once(raw, end, turn=n)
        check(gate.accept(fixture(raw), 1) == frame(final(raw, n)))
        denied(lambda: gate.validate(URL, frame(bad)))
        denied(lambda: send(n, packet(n, raw, bad)))
    facts["plan_checks"] = dict(accepted_turns=6, native_pairs=len(native_cases),
                                frame_pairs=len(frames), packet_rejected=4)


def rejection_checks(source, scratch, state, facts):
    from session import classify_reply
    from wire import parse
    rows = {p.name.split(".")[1]: read(p) for p in source.glob("1.*.json")}
    total = 0

    def reject(key, data, context=state):
        nonlocal total
        where = scratch / f"reject-{total}"
        where.mkdir()
        for name, raw in dict(rows, **{key: data}).items():
            if raw is not None:
                (where / f"1.{name}.json").write_bytes(raw)
        check(classify_reply(where, 1, context) == ("transport", "exchange_failed"))
        total += 1

    def change(key, **fields):
        reject(key, json.dumps(dict(parse(rows[key]), **fields)).encode("ascii"))

    for key, raw in rows.items():
        reject(key, None)
        for turn in (2, True, 1.0):
            change(key, turn=turn)
        change(key, extra=0)
        reject(key, b'{"turn":1,' + raw[1:])
        row = parse(raw)
        if "stage" in row:
            change(key, stage="write" if key != "write" else "http")
            del row["stage"]
            reject(key, json.dumps(row).encode("ascii"))
    for status in (200.0, True, 429):
        change("headers", http_status=status)
    for dispatch in (False, 0.0, 1):
        change("sent", dispatch=dispatch)
    change("sent", status="validated")
    change("json_failure", category="unknown")
    change("json_failure", category=False)
    reject("json_failure", b"{")
    reject("json_failure", rows["json_failure"], dict(state, sender_stage="http", http_status=429))
    for key in ("receipt", "decoding", "decoded", "done", "tool_count", "usage", "handoff"):
        reject(key, b'{"turn":1}')
    for turn in (True, 1.0, 2):
        check(classify_reply(source, turn, state) == ("transport", "exchange_failed"))
    facts["untrusted_rejected"] = total + 3


def action_checks(mode, scratch, first, facts):
    from sender import check_action
    from session import classify_reply
    from wire import Channel, parse
    quoted = '{"action":"plan","plan":["NaN","Infinity","-Infinity"]}'
    check_action(quoted)
    try:
        parse_decision(ModelResponse(quoted), SimpleNamespace(plan=None), set(KINDS), PlanLimits())
    except ValueError:
        facts["quoted_constants_checked"] = True
    else:
        raise Denied()
    counts = {}
    for name, content, code in (
            ("blank", " \t\n", "blank"), ("emptytext", "", "blank"),
            ("fenced", "```json\n{}\n```", "invalid_json"), ("tail", "{} x", "invalid_json"),
            ("array", "[]", "top_non_object"), ("scalar", "null", "top_non_object"),
            ("duplicate", '{"a":{"b":0,"b":0}}', "duplicate_key"),
            ("forbidden", '{"a":{"reasoning_content":0}}', "forbidden_key"),
            ("other", None, "other"),
            ("nan", '{"a":NaN}', "invalid_json"),
            ("positive", '{"a":[Infinity]}', "invalid_json"),
            ("negativeconstant", '{"a":[{"b":-Infinity}]}', "invalid_json")):
        where = scratch / name
        where.mkdir()
        end = time.monotonic()+10
        journal = Journal(where, end)
        state = dict(mode=mode, dispatch=0)
        channel = Channel(where, state, end)
        try:
            gate = Once(first, end, journal, 1)
            sealed = gate.accept(fixture(first), 1)
            channel.exchange(gate, sealed, dict(role="assistant", content=content))
        except (Denied, OSError):
            check(channel.failed and channel.count == gate.entries == 1 and state["dispatch"] == 0
                  and state["sender_reaped"] and journal.pending == journal.next == 1)
            check(parse(read(where/"1.headers.json")) == dict(turn=1, stage="headers", http_status=200))
            check(parse(read(where/"1.failed.json")) == dict(turn=1, stage="json_action"))
            check(parse(read(where/"1.json_failure.json")) ==
                  dict(turn=1, stage="json_action", category=code))
            check(not any((where/path).exists() for path in ("1.usage.json", "1.receipt.json",
                  "1.handoff.json", "1.decoding.json", "1.done.json", "1.loop.json", "2.intent.json")))
            check(classify_reply(where, 1, state) == ("response", "reply_rejected"))
            check(not any(where.glob("2.*")) and not any(where.glob("1.tool*"))
                  and not (where/"1.decoded.json").exists())
            counts[code] = counts.get(code, 0) + 1
        else:
            raise Denied()
        finally:
            channel.close()
    facts["json_action_checks"] = counts
    facts["reply_rejected"] = sum(counts.values())
    rejection_checks(where, scratch, state, facts)


def choice_checks(source, scratch, state, offered):
    from session import classify_reply
    from wire import parse
    scratch.mkdir()
    rows = {p.name: read(p) for p in source.glob("1.*")}
    key = "1.choice.json"
    raw = rows[key]
    row = parse(raw)
    check(type(row["turn"]) is int and row == dict(turn=1, offered=list(offered), proposed="unknown"))
    refused = ("transport", "exchange_failed")
    # Low-level calls cannot infer Model context from the presence of a file.
    check(classify_reply(source, 1, state) == refused)
    check(classify_reply(source, 1, state, offered=offered[:-1]) == refused)
    count = 0

    def reject(name, changes):
        nonlocal count
        where = scratch / name
        where.mkdir()
        for filename, data in {**rows, **changes}.items():
            if data is not None:
                (where / filename).write_bytes(data)
        check(classify_reply(where, 1, state, offered=offered) == refused)
        count += 1

    reject("missing", {key: None})
    reject("moved", {key: None, "2.choice.json": raw})
    reject("duplicate", {"1.choice.copy.json": raw})
    reject("damaged", {key: b"{"})
    reject("nonobject", {key: b"[]"})
    reject("duplicatekey", {key: b'{"proposed":"unknown",' + raw[1:]})
    for field in row:
        partial = {k:v for k,v in row.items() if k != field}
        reject("missing-" + field, {key: json.dumps(partial).encode("ascii")})
    for name, changes in (
            ("extra", dict(extra=0)), ("cross", dict(turn=2)),
            ("boolean", dict(turn=True)), ("float", dict(turn=1.0)),
            ("type", dict(offered="unknown")), ("item", dict(offered=[True, *offered[1:]])),
            ("empty", dict(offered=[])), ("subset", dict(offered=offered[:-1])),
            ("order", dict(offered=offered[::-1])), ("repeat", dict(offered=[*offered, offered[0]])),
            ("foreign", dict(offered=["unknown", *offered[1:]])),
            ("proposedtype", dict(proposed=False)), ("foreignproposal", dict(proposed="other")),
            ("premature", dict(proposed=offered[0]))):
        reject(name, {key: json.dumps(dict(row, **changes)).encode("ascii")})
    for field in ("sent", "failed", "headers"):
        reject("without-" + field, {f"1.{field}.json": None})
    for field in ("receipt", "decoding", "tool_count", "unexpected"):
        reject("with-" + field, {f"1.{field}.json": b'{"turn":1}'})
    return dict(copies=count, context=2)


async def model_failure_checks(mode, scratch, task, runtime, repo, model, request, facts):
    from session import Model
    from wire import Channel, parse
    copies = scratch / "choicechecks"
    copies.mkdir()
    results = facts["model_failures"] = {}
    sdk = model.peer.sdk
    for fault, status, stage, category in (
            (None, 200, "response", "reply_rejected"), ("rate", 429, "provider", "http_failure")):
        where = scratch / ("model" + stage)
        where.mkdir()
        state = dict(mode=mode, dispatch=0, sdk=facts["sdk"], sdk_prepared=0, sdk_encoded=0)
        isolated = replace(task, budget=BudgetState(BudgetConfig()))
        isolated.catalog = task.catalog.copy()
        isolated.budget.begin_model_call()
        offered = tuple(t.name for t in request.tools)
        check(offered == tuple(KINDS))

        async def generate(safe, gate):
            check(tuple(t.name for t in safe.tools) == offered)
            message = dict(role="assistant", content='{"a":[NaN]}')
            if sdk is not None:
                return await sdk.generate(safe, gate, message)
            sealed = gate.accept(fixture(body(safe)), safe.timeout_seconds)
            return gate.observe(channel.exchange(gate, sealed, message))

        adapter = Model(isolated, runtime, repo, state, model.issue, model.files,
                        SimpleNamespace(generate=generate), time.monotonic(), where)
        adapter.ctx = InvestigationContext(isolated)
        channel = Channel(where, state, adapter.end, fault)
        if sdk is not None:
            prior = sdk.channel, sdk.facts, sdk.gate, sdk.message
            sdk.channel, sdk.facts = channel, state
        try:
            await adapter.generate(request)
        except ModelProviderError:
            check(state["faults"] == [dict(turn=1, stage=stage, category=category)])
            check(adapter.failed and not adapter.transcript and not adapter.ctx.history
                  and not isolated.test_results and isolated.budget.model_calls == 1
                  and adapter.journal.pending == adapter.journal.next == channel.count == 1)
            check(channel.failed and state["sender_reaped"] and state["dispatch"] == 0
                  and "final_checked" not in state and not any(where.glob("2.*"))
                  and not any(where.glob("1.tool*")))
            check(not any((where / f"1.{field}.json").exists() for field in
                  ("usage", "receipt", "handoff", "decoding", "decoded", "proposal", "done", "loop")))
            if sdk is not None:
                check(state["native"] == state["capture"] == state["sdk_prepared"] ==
                      state["sdk_encoded"] == sdk.gate.entries == 1 and not hasattr(sdk.gate, "proposed"))
            check(parse(read(where/"1.headers.json")) == dict(turn=1, stage="headers", http_status=status))
            if status == 200:
                check(parse(read(where/"1.failed.json")) == dict(turn=1, stage="json_action"))
                check(parse(read(where/"1.json_failure.json")) ==
                      dict(turn=1, stage="json_action", category="invalid_json"))
            else:
                check(parse(read(where/"1.failed.json")) == dict(turn=1, stage="headers")
                      and not (where/"1.json_failure.json").exists())
            results[stage] = dict(category=category, attempts=channel.count, dispatch=state["dispatch"],
                                  rejected=choice_checks(where, copies / stage, state, offered))
        else:
            raise Denied()
        finally:
            if sdk is not None:
                sdk.channel, sdk.facts, sdk.gate, sdk.message = prior
            channel.close()


async def index_checks(task, runtime, repo, model, facts, scratch):
    from local import frozen_names, IndexedRepository
    from session import Model, record_turns
    results = facts["index_checks"] = []
    files = model.files
    a, *rest = NAMES
    if not CSV:
        b, c = rest
    check(frozen_names(TARGET, dict(reversed(files.items()))) == tuple(sorted(NAMES)) == repo.names)
    check(facts["index_turns"] == list(range(1, 7)))
    results.append("all_turns_sorted")
    for label, commit, altered in (
            ("commit", "0"*40, files), ("extra", TARGET, {**files, "other": b""}),
            *((
            ("missing", TARGET, {a:files[a], b:files[b]}),
            ("alias", TARGET, {a.upper():files[a], b:files[b], c:files[c]}),
            ("swapped", TARGET, {**files, a:files[b], b:files[a]}),
            ("bytes", TARGET, {**files, c:files[c]+b" "}),
            ("mutable", TARGET, {**files, c:bytearray(files[c])})
            ) if not CSV else (
            ("missing", TARGET, {}),
            ("alias", TARGET, {a.upper():files[a]}),
            ("swapped", TARGET, {"nested/"+a:files[a]}),
            ("bytes", TARGET, {**files, a:files[a]+b" "}),
            ("mutable", TARGET, {**files, a:bytearray(files[a])})
            ))):
        try:
            frozen_names(commit, altered)
        except Denied:
            results.append(label)
        else:
            raise Denied()

    isolated = replace(task, budget=BudgetState(BudgetConfig()))
    isolated.catalog = task.catalog.copy()
    isolated.budget.begin_model_call()
    state = {}
    class Probe:
        count = 0
        fail = False
        async def read_file(self, *args, **kw):
            self.count += 1
            if self.fail:
                raise OSError()
            return await repo.read_file(*args, **kw)
    probe = Probe()
    guarded = IndexedRepository(probe, isolated, files, state)
    ctx = InvestigationContext(isolated)
    executor = ToolExecutor(runtime, isolated, guarded, ctx, allow_tests=True)
    definitions = executor.definitions()
    view = ContextBuilder().build(ctx, tools=definitions)
    req = ModelRequest(view.messages, definitions, 15, 1500)
    safe, rows = project(isolated, ctx, req, runtime, guarded, model.issue, files)
    user = json.loads(safe.messages[1].content)
    check(user["file_names"] == sorted(files) and not user["evidence"] and not rows and not ctx.evidence)
    results.append("no_evidence")
    rounds = replace(isolated, budget=BudgetState(BudgetConfig()))
    rounds.catalog = isolated.catalog.copy()
    for n in range(1, 9):
        rounds.budget.begin_model_call()
        outgoing, rows = project(rounds, InvestigationContext(rounds), req, runtime, guarded,
                                 model.issue, dict(reversed(files.items())))
        projected = json.loads(json.loads(body(outgoing))["messages"][1]["content"])
        check(projected["file_names"] == sorted(NAMES) and projected["turns_including_this"] == 9-n
              and not projected["evidence"] and not rows)
    results.append("eight_budget_positions")

    async def attempt(path, line):
        call = ModelToolCall("read_file", dict(path=path, start_line=line, end_line=line))
        await executor.execute(SimpleNamespace(task_id=isolated.task_id, commit_id=TARGET,
                                              response=ModelResponse("", (call,))))
        return ctx.history[-1]
    for label, path in (("unknown", "unknown.py"), ("case", a.upper()), ("replacement", "x"+a[1:]),
                        ("relative", "./"+a), ("escape", "../"+a), ("separator", "x\\"+a),
                        ("suffix", a+" "), ("nested", "x/"+a)):
        event = await attempt(path, 1)
        check(not probe.count and event.status in ("validation", "environment") and not event.evidence_ids)
        if label in ("unknown", "case", "replacement"):
            check(event.status == "environment" and state["faults"][-1] ==
                  dict(turn=1, stage="before_read", category="unapproved_path"))
        results.append(label)
    for i in (1, 2):
        event = await attempt(a, i)
        check(event.status == "ok" and probe.count == i and len(event.evidence_ids) == 1)
    check(len(ctx.evidence) == 2)
    results.append("same_source_ranges")
    probe.fail = True
    event = await attempt(a, 1)
    check(event.status == "environment" and probe.count == 3 and not event.evidence_ids)
    where = scratch / "environment"
    where.mkdir()
    turn = SimpleNamespace(action=event.tool, invocation_id=event.invocation_id)
    env = {}
    record_turns(where, SimpleNamespace(turns=[turn]), ctx, 1, env)
    check(env["faults"] == [dict(turn=1, stage="tool", category="tool_environment")])
    results.append("tool_environment")

    class Never:
        count = 0
        async def generate(self, *args):
            self.count += 1
            raise Denied()
    for stage, category, context, request in (
            ("history", "non_success", ctx, req),
            ("projection", "projection_failed", InvestigationContext(isolated), replace(req, tools=()))):
        where = scratch / stage
        where.mkdir()
        peer, trace = Never(), {}
        adapter = Model(isolated, runtime, guarded, trace, model.issue, files, peer, time.monotonic(), where)
        adapter.ctx = context
        try:
            await adapter.generate(request)
        except ModelProviderError:
            check(trace["faults"] == [dict(turn=1, stage=stage, category=category)]
                  and not peer.count and not adapter.transcript and not adapter.journal.pending
                  and not (where/"1.intent.json").exists() and not (where/"1.sent.json").exists())
            from session import classify_reply
            check(classify_reply(where, 1, {"sender_stage":"http"})[0] != "provider")
            results.append(category)
        else:
            raise Denied()


def format_checks(facts):
    from session import proposal_record
    bad = "private-canary"
    empty = SimpleNamespace(plan=None)
    active = SimpleNamespace(plan=SimpleNamespace(steps=()), hypotheses=(), evidence={"e": 1},
                             _model_seen={"e"})
    step = dict(id="s1", description=bad, expected=bad, tool=next(iter(KINDS)))
    def plan(**changes):
        return dict(action="plan", plan={**dict(objective=bad, steps=[step],
                                                completion_criteria=[bad]), **changes})

    counts = dict(accepted=0, rejected=0, prompt_only=0)
    def trial(obj, code, ctx=empty, n=1):
        raw = obj if type(obj) is str else encode(obj)
        response = ModelResponse(raw)
        record = proposal_record(n, response, ctx.plan, ctx)
        check(record["format"] == code and bad not in encode(record) and response.text == raw)
        try:
            parse_decision(response, ctx, set(KINDS), PlanLimits())
        except (ValueError, TypeError, RecursionError):
            check(code != "ok" and not code.startswith("prompt_"))
            counts["rejected"] += 1
        else:
            check(code == "ok" or code.startswith("prompt_"))
            counts["accepted" if code == "ok" else "prompt_only"] += 1

    rows = [dict(step, id=f"s{i}", tool=name) for i, name in enumerate(KINDS, 1)]
    for row in rows:
        trial(plan(steps=[row]), "ok")
    trial(plan(steps=rows[4::-1]), "ok")
    trial(dict(plan(steps=rows[:2]), action="revise_plan"), "ok", active, 4)
    trial(plan(steps=rows), "prompt_step_budget")
    trial(plan(completion_criteria=[bad, bad]), "prompt_criteria_count")
    trial(dict(plan(steps=rows[:3]), action="revise_plan"), "prompt_step_budget", active, 4)
    for obj, code in [
        ([], "top_non_object"), ({}, "top_missing"), (dict(action="plan"), "top_missing"),
        (dict(plan(), **{bad:bad}), "top_extra"), (dict(action=[bad]), "unknown"),
        ('{"action":"plan","action":"stop"}', "duplicate_key"), (bad, "invalid_json"),
        (bad*500, "control_length"), (dict(action="plan", plan=[]), "plan_non_object"),
        (dict(action="plan", plan={}), "plan_missing"), (plan(**{bad:bad}), "plan_extra"),
        (plan(steps={}), "steps_non_array"), (plan(steps=[]), "step_count"),
        (plan(steps=rows+[step]), "step_count"), (plan(steps=[bad]), "step_non_object"),
        (plan(steps=[{}]), "step_missing"), (plan(steps=[dict(step, arguments=bad)]), "step_extra"),
        (plan(steps=[dict(id=bad, **{bad:bad})]), "step_missing_extra"),
        (plan(steps=[step,step]), "step_id_duplicate"), (plan(steps=[dict(step,id=bad)]), "step_id_invalid"),
        (plan(steps=[dict(step,expected=" ")]), "expected_text_invalid"),
        (plan(steps=[dict(step,description="x"*241)]), "description_text_length"),
        (plan(objective=None), "objective_text_invalid"), (plan(objective="x"*3201), "plan_length"),
        (plan(completion_criteria=bad), "criteria_non_array"), (plan(completion_criteria=[]), "criteria_count"),
        (plan(completion_criteria=[bad]*5), "criteria_count"), (plan(completion_criteria=[{}]), "criteria_text_invalid"),
        (dict(action="stop",sufficient=1), "stop_flag")]:
        trial(obj, code)
    for name in (bad, "functions."+step["tool"], step["tool"]+"()", step["tool"]*2, [bad], "<tool>"):
        trial(plan(steps=[dict(step,tool=name)]), "tool_not_bare")
    h = dict(id="h1", text=bad, reason=bad, supporting=["e"], contradicting=[], questions=[], status="open")
    for changes, code in [({}, "ok"), ({bad:bad}, "hypothesis_extra"), (dict(status=bad), "hypothesis_status"),
                          (dict(status="revised"), "hypothesis_revision"), (dict(questions=[None]), "hypothesis_questions"),
                          (dict(supporting=bad), "evidence_format"), (dict(supporting=[bad]), "evidence_unknown"),
                          (dict(contradicting=["e"]), "evidence_conflict")]:
        trial(dict(action="evaluate", hypotheses=[{**h, **changes}]), code, active)
    trial(dict(action="evaluate", hypotheses=[h,h]), "hypothesis_id_duplicate", active)
    trial(dict(action="tool_call"), "json_tool_call", active)
    trial(plan(), "plan_phase", active)
    facts["format_checks"] = counts


def scope_checks(req, facts, run, plan):
    from boundary import pending_tools, proposed_tool
    from wire import parse
    tools = req.tools
    names = tuple(KINDS)
    check(pending_tools(tools, []) == pending_tools(tools, [(k, "done") for k in names]) == tools)
    rejected = 0
    for i, first in enumerate(names):
        other = names[(i+1) % len(names)]
        steps = [(other, "pending"), (first, "pending"), (first, "done"), (other, "pending")]
        check(pending_tools(tools, steps) == tuple(t for t in tools if t.name in (first, other)))
        steps[1] = (first, "done")
        limited = replace(req, tools=pending_tools(tools, steps))
        check(tuple(t.name for t in limited.tools) == (other,))
        ModelResponse("", (ModelToolCall(other, {}),)).validate(limited)
        for denied in (first, "private-canary"):
            try:
                ModelResponse("", (ModelToolCall(denied, {}),)).validate(limited)
            except MalformedResponse:
                rejected += 1
            else:
                raise Denied()
    bad = "private-canary"
    for defs, steps in [(tools[:-1], [(names[-1], "pending")]), (tools[::-1], []),
                        (tools + tools[:1], []), (tools, [(bad, "pending")]), (tools, [(bad, "done")]),
                        *((tools, [(first, state)]) for state in (bad, "running", "failed", True))]:
        try:
            pending_tools(defs, steps)
        except Denied:
            rejected += 1
        else:
            raise Denied()
    call = dict(function=dict(name=bad, arguments=bad))
    check(proposed_tool(dict(choices=[dict(message=dict(tool_calls=[call]))])) == "unknown")
    check(facts["scope_turns"] == list(range(1, 7)))
    for n in facts["scope_turns"]:
        remaining = [s.tool for s in plan.steps[n-2:]] if 2 <= n <= 4 else []
        choice = parse(read(run / f"{n}.choice.json"))
        check(choice == dict(turn=n, offered=[k for k in names if not remaining or k in remaining],
                             proposed=remaining[0] if remaining else "unknown"))
        if remaining:
            check(parse(read(run / f"{n}.loop.json"))["action"] == choice["proposed"])
    facts["scope_checks"] = dict(pairs=len(names), rejected=rejected, private_unknown=True)


def template_checks(stages):
    line = stages[0].split("\nOutput format: ")[1].splitlines()[0]
    _, raw = line.split("Template: ")
    sample, end = json.JSONDecoder().raw_decode(raw)
    literal = raw[:end]
    check(stages[0].count(literal) == 1 and all(literal not in s for s in stages[1:]))
    plan = sample["plan"]
    step, = plan["steps"]
    check(sample["action"] == "plan" and plan["objective"] == "..."
          and plan["completion_criteria"] == ["..."]
          and step == dict.fromkeys(("id", "description", "tool", "expected"), "..."))
    plan["objective"] = "Compare shapes"
    plan["completion_criteria"] = ["Edges counted"]
    step.update(id="edge", description="Count edges", tool="inspect_shape", expected="Edge count")

    def parse_sample(value):
        return parse_decision(ModelResponse(encode(value)), SimpleNamespace(plan=None),
                              {"inspect_shape"}, PlanLimits()).plan

    check(parse_sample(sample))
    for depth, key in enumerate(("plan", "steps", "description")):
        for change in ("extra", "missing", "type"):
            candidate = json.loads(encode(sample))
            body = candidate["plan"]
            node = (candidate, body, body["steps"][0])[depth]
            if change == "extra":
                node["arguments"] = {}
            elif change == "missing":
                del node[key]
            else:
                node[key] = False
            try:
                parse_sample(candidate)
            except ValueError:
                continue
            raise Denied()
    plan["steps"].append(dict(step, id="corner", description="Count corners", expected="Corner count"))
    check(len(parse_sample(sample).steps) == 2)


def top_level_checks(prompt):
    from session import format_code
    line, *rest = prompt.split("\nOutput format: ")[1].split("\n")
    prefix, raw = line.split("Template: ")
    check(len(rest) == 3 and prompt.count("Template: ") == 1
          and ", ".join(sorted(KINDS)) in prefix and "exactly 2 top-level keys: action and plan" in prefix)
    obj, end = json.JSONDecoder().raw_decode(raw)
    check(end == len(raw) and raw.endswith("]}}") and json.dumps(obj, separators=(",", ":")) == raw)
    check(list(obj) == ["action", "plan"] and obj["action"] == "plan")
    plan = obj["plan"]
    check(list(plan) == ["objective", "steps", "completion_criteria"])
    step, = plan["steps"]
    tool = sorted(KINDS)[0]
    step.update(id="tone", description="Compare tones", tool=tool, expected="Tone difference")
    plan.update(objective="Compare sounds", completion_criteria=["Differences recorded"])
    plan["steps"].append(dict(step, id="pitch", description="Compare pitches", expected="Pitch difference"))

    def trial(raw, expected):
        response = ModelResponse(raw)
        ctx = SimpleNamespace(plan=None)
        check(format_code(1, response, None, ctx) == expected and response.text == raw)
        try:
            decision = parse_decision(response, ctx, set(KINDS), PlanLimits())
        except ValueError:
            check(expected != "ok")
        else:
            check(expected == "ok" and len(decision.plan.steps) == 2)

    valid = encode(obj)
    trial(valid, "ok")
    for key, value in (*plan.items(), ("context", {"input": "tone"}), ("budget", 1),
                       ("turns_including_this", 1), ("input", "pitch")):
        trial(encode({**obj, key: value}), "top_extra")
    for value in ("tone", None, "", [], {}, False, 0):
        trial(encode(dict(obj, other=value)), "top_extra")
    trial(encode({**obj, **plan}), "top_extra")
    trial(encode(dict(action="plan")), "top_missing")
    trial(encode(dict(plan=plan)), "top_missing")
    trial(encode(dict(action="plan", steps=plan["steps"])), "top_missing_extra")
    for key, value in obj.items():
        trial(valid[:-1] + "," + encode(key) + ":" + encode(value) + "}", "duplicate_key")


def phase_checks(run, facts, ctx):
    format_checks(facts)
    from boundary import instructions
    from session import proposal, proposal_record, outcome, record_turns, scripted, decode
    from agent.loop import Turn
    from wire import parse
    pending = [("private-canary", "pending")]
    done = [("private-canary", "done")]
    stages = [instructions([], False), instructions(pending, True),
              instructions(done, False), instructions(done, True)]
    template_checks(stages)
    top_level_checks(stages[0])
    for i, prompt in enumerate(stages):
        check("First propose" not in prompt and "private-canary" not in prompt
              and "turns_including_this - 3" in prompt and len(KINDS) == 6
              and all(prompt.count(k) == int(i == 0) for k in KINDS))
        for j, marker in enumerate(('"action":"plan"', 'tool_calls', '"action":"evaluate"', '"action":"stop"')):
            check((marker in prompt) == (i == j))
    check("Omit optional path" in stages[1] and "untruncated" in stages[3])
    check(all(k in stages[0] for k in ("1-5", "exactly one short string", "arguments",
          "objective", "steps", "completion_criteria", "description", "expected", "functions.")))
    check("1-6" not in stages[0] and "<offered name>" not in stages[0])
    for prompt, terms in zip(stages, (
            ("minimum sufficient", "never fill spare slots", "one discriminating reproduction",
             "complementary independent sources", "without a preliminary search"),
            ("512 characters", "Never repeat the same file and range", "short complete ranges",
             "Narrow or shift", "visible evidence"),
            ("direct evidence across components", "alternative explanations", "genuine unresolved questions"),
            ("Choose false", "unmet or uncertain", "Choose true only", "every step is done",
             "after the last tool", "no contrary evidence or questions", "unredacted", "untruncated")
    ), strict=True):
        check(all(term in prompt for term in terms))
        for term in terms:
            check(not all(item in prompt.replace(term, "") for item in terms))
    forms = ('{"action":"stop","sufficient":true}', '{"action":"stop","sufficient":false}')
    guidance = ("Judge only whether the evidence supports a preliminary lead.",
                "Both boolean forms are equally valid.", "Neither is the default.",
                "Output exactly one plain JSON object.")

    def neutral_stop(text):
        return (all(term in text for term in guidance)
                and text.count('"action":"stop"') == 2
                and "\n" + "\n".join(forms) + "\n" in text)

    stop_prompt = stages[3]
    check(neutral_stop(stop_prompt))
    for term in (*forms, *guidance):
        check(not neutral_stop(stop_prompt.replace(term, "")))
    for form in forms:
        check(not neutral_stop(stop_prompt.replace(form, forms[1 - forms.index(form)])))
        check(not neutral_stop(stop_prompt + "\n" + form))
    advice, layout = stages[0].split("\nOutput format: ")
    check(all(term in advice for term in ("Selection guidance only (do not output)", "Choose freely",
          "short, complete, independent source excerpts", "both ends", "most relevant reproduction group",
          "only if it distinguishes hypotheses", "reuse a tool", "different arguments at execution time")))
    budget = ("cross-component issues", "initial plan must include at least two direct file reads",
              "in separate steps, one location per step", "Repeat the same read operation as needed",
              "how a value or request is built", "makes a decision with it and what follows",
              "Search summaries cannot replace reads", "Tool definitions and the test catalog are supplied",
              "Skip known listings", "If structure is unclear, use minimal navigation",
              "Usually choose only the most relevant reproduction group",
              "only if it distinguishes hypotheses and leaves room for all key reads")
    def covers_budget(text):
        return all(term in text for term in budget)

    check(covers_budget(advice))
    for term in budget:
        check(not covers_budget(advice.replace(term, "")))
        check(all(term not in part for part in (layout, *stages[1:])))
    check("Use feedback to cover the missing end in a separate read step with a short, complete line range" in stages[1])
    check(all(term in layout for term in ("exactly one plain JSON object", "No tool call, parameters",
          ", ".join(sorted(KINDS)), "duplicate or extra keys", "240 characters", "3200 for the plan")))
    raw_rules = ('raw from first character { to last character }', 'Begin with {"action":"plan","plan":{',
                 'double quotes for keys and strings', 'Avoid quotes, line breaks, code and special characters in text values',
                 'No Markdown fences, surrounding text, comments or trailing commas',
                 'No tool call, parameters, analysis', 'duplicate or extra keys anywhere')
    def covers_raw(text):
        return all(rule in text for rule in raw_rules)

    check(covers_raw(layout))
    for rule in raw_rules:
        check(not covers_raw(layout.replace(rule, "")))
        check(all(rule not in part for part in (advice, *stages[1:])))
    check(layout.splitlines()[1:] == [
        'Top level only: "action":"plan" and "plan" (object).',
        '  plan only: "objective" (string), "steps" (array of 1-5 objects), '
        '"completion_criteria" (array of exactly one short string).',
        '    Each future call belongs only in steps, one per element. '
        'Each element has only four string fields: "id", "description", "tool", "expected".'])
    for prompt, terms in zip(stages[:3], (
            ("independent source excerpts", "both ends", "distinguishes hypotheses"),
            ("information gain", "only guide navigation", "untruncated source", "missing branch",
             "Avoid redundant signals"),
            ("exact IDs actually shown", "pair direct source", "Separate counterevidence",
             "retain unresolved questions", "failed test is not direct source", "supported lead from proof")
    ), strict=True):
        check(all(term in prompt for term in terms))
    for marker in (*NAMES, TEST, TARGET, SAMPLE, ISSUE, "offline-untrusted"):
        check(all(marker.casefold() not in prompt.casefold() for prompt in stages))
        check(instructions([(marker, "pending")], False) == stages[1])
        check(instructions([(marker, "done")], False) == stages[2])
        check(instructions([(marker, "done")], True) == stages[3])
    for n, expected in enumerate(("plan","native","native","native","evaluate","stop"), 1):
        p = parse(read(run / f"{n}.proposal.json"))
        row = parse(read(run / f"{n}.loop.json"))
        check(p["proposal"] == expected and not p["repeated_plan"]
              and p["format"] == ("native" if expected == "native" else "ok")
              and p["counts"]["pending"] == (max(0,5-n) if n > 1 else 0)
              and row["executed"] == (expected == "native")
              and row["outcome"] == ("ok" if expected == "native" else "accepted"))
    bad = "private-canary"
    for raw in (encode({"action":bad}), encode({"action":[bad]}), bad,
                '{"action":"plan","action":"stop"}'):
        check(proposal(ModelResponse(raw)) == "unknown")
    check(proposal(ModelResponse(encode(dict(action="plan", extra=bad)))) == "plan")
    repeat = decode(scripted(1, []))
    check(parse_decision(repeat, SimpleNamespace(plan=None), set(KINDS), PlanLimits()).plan)
    try:
        parse_decision(repeat, ctx, set(KINDS), PlanLimits())
    except ValueError:
        summary = proposal_record(2, repeat, ctx.plan)
        check(summary["repeated_plan"] and summary["counts"]["done"] == 3
              and "offline-untrusted" not in encode(summary))
    else:
        raise Denied()
    trials = (Turn("model","invalid_decision"), Turn("tool_call","not_planned_or_permitted"),
              Turn("tool_call","invalid_arguments"), Turn("read_file","validation",bad),
              Turn(bad,bad,bad), Turn("model",bad))
    where = run / "offline-turns"
    where.mkdir()
    record_turns(where, SimpleNamespace(turns=trials), SimpleNamespace(history=()), len(trials))
    for n, trial in enumerate(trials, 1):
        data = read(where / f"{n}.loop.json")
        check(bad.encode() not in data and parse(data)["outcome"] == (trial.outcome if n <= 4 else "unknown")
              and parse(data)["executed"] == (False if n <= 4 else "unknown"))
    check(outcome(Turn("read_file", bad, bad), [SimpleNamespace(
        invocation_id=bad, tool="read_file", status=bad)])["outcome"] == "unknown")
    facts["phase_checks"] = dict(stages=4, paired=6, rejected_or_unknown=6, hostile_json=4,
                                 repeated_plan=True)


def diagnostics(mode, run, scratch, facts):
    import io
    import sender
    from wire import parse, encode, MODEL, MARK
    results = facts["diagnostics"] = []
    for n in range(1, 7):
        for key in ("intent","sending","sent","received","receipt","decoding","decoded","done"):
            row = parse(read(run / f"{n}.{key}.json"))
            check(row["turn"] == n)
            if key in ("decoding","decoded"):
                check(row == dict(turn=n, sdk=mode != "unit"))
        check(parse(read(run / f"{n}.headers.json")) == dict(turn=n, stage="headers", http_status=200))
    results.append("six_turns")
    for fault, stage in (("missing","credential"),("error","write"),("redirect","headers"),
                         ("rate","headers"),("reasoning","structure")):
        check(parse(read(scratch/fault/"1.failed.json")) == dict(turn=1, stage=stage))
        results.append(fault)
    check(parse(read(scratch/"hang"/"1.write.json")) == dict(turn=1, stage="write"))
    results.append("interrupted_write")
    for phase in ("dns","connect","tls"):
        original, endpoint = sender.socket, sender.endpoint
        steps = []
        def stop(name):
            if phase == name:
                raise OSError("private-canary")
        def resolve(*args):
            stop("dns")
            return [(2,1,6,None,("offline",443))]
        raw = sender.Memory({},None)
        raw.connect = lambda addr: stop("connect")
        fake = SimpleNamespace(AF_INET=2, SOCK_STREAM=1, IPPROTO_TCP=6, getaddrinfo=resolve,
            socket=lambda *a: raw, wrap_socket=lambda *a, **kw: stop("tls"))
        try:
            sender.socket = fake
            sender.connect(time.monotonic()+5, fake, steps.append)
        except OSError:
            check(steps[-1] == phase)
            results.append(phase)
        else:
            raise Denied()
        finally:
            sender.socket, sender.endpoint = original, endpoint

    fn = dict(name="offline",arguments="{}")
    call = dict(type="function",id="private-canary",function=fn)
    def native(*calls):
        return dict(role="assistant",content="",tool_calls=list(calls))
    action = dict(role="assistant",content="{}")
    def probe(label, msg, expected=None, finish=None, tokens=1, mime="application/json"):
        where = scratch / label
        where.mkdir()
        trace = sender.Trace(where, 2)
        item = dict(index=0,message=msg,finish_reason=finish or ("tool_calls" if "tool_calls" in msg else "stop"))
        data = encode(dict(model=MODEL,object="chat.completion",choices=[item],
            usage=dict(prompt_tokens=1,completion_tokens=tokens,total_tokens=2)))
        sock = sender.Memory({},None)
        sock.makefile = lambda mode: io.BytesIO(
            f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(data)}\r\n\r\n".encode()+data)
        try:
            clean = sender.response(sock,time.monotonic()+5,MARK.encode(),trace.mark)
        except (Denied,ValueError):
            check(expected is not None and trace.stage == expected)
            trace.fail()
            check(parse(read(where/"2.failed.json")) == dict(turn=2,stage=expected))
        else:
            check(expected is None and clean["choices"][0]["message"] == native(call))
        for path in where.iterdir():
            row = parse(read(path))
            stage = row["stage"]
            check(stage in trace.stages and row == (dict(turn=2,stage=stage,http_status=200)
                  if stage == "headers" and path.name != "2.failed.json" else dict(turn=2,stage=stage)))
        results.append(label)
    probe("plain",native(call))
    probe("zero",native(dict(call,index=0)))
    for label, value in (("nonzero",1),("negativeindex",-1),("boolean",False),("float",0.0),
                         ("string","0"),("null",None)):
        probe(label,native(dict(call,index=value)),"tool_fields")
    probe("unknown",native(dict(call,index=0,extra=True)),"tool_fields")
    probe("nested",native(dict(call,index=0,function=dict(fn,extra=True))),"tool_fields")
    probe("multiple",native(call,call),"tool_count")
    probe("emptycalls",dict(action,tool_calls=[]),"tool_count",finish="stop")
    probe("arguments",native(dict(call,function=dict(fn,arguments="[]"))),"tool_arguments")
    probe("action",dict(action,content="private-canary"),"json_action")
    probe("finish",native(call),"finish_reason",finish="stop")
    probe("usage",action,"usage",tokens=1501)
    probe("structure",dict(action,extra=True),"structure")
    probe("envelope",action,"envelope",mime="text/plain")
    broken = sender.Memory({},None)
    broken.makefile = lambda mode: io.BytesIO(b"")
    stages = []
    try:
        sender.response(broken,time.monotonic()+5,MARK.encode(),stages.append)
    except OSError:
        check(stages == ["http"])
        results.append("http")
    else:
        raise Denied()
