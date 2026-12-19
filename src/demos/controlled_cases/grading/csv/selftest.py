"""Virtual records only. Extract the post-investigation helpers without loading driver modules."""
import ast
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE))
import grade as g

P = "a"*64
TASK = "b"*32
TARGET = "c"*40
VERSION = dict(sample_commit=TARGET, commit="d"*40, parent="e"*40, tree="f"*40, sample_tree="1"*40)
LABEL = dict(target=TARGET,required=[dict(path="csv_parser.py",lines=[2,4])])
total = 0


def check(value):
    global total
    g.require(value)
    total += 1


def helpers():
    tree = ast.parse((HERE.parents[1]/"driver/session.py").read_text(encoding="utf8"))
    tree.body = [n for n in tree.body if isinstance(n,ast.FunctionDef)
                 and n.name in ("complete_lines","observation","case_states")]
    for fn in tree.body:
        fn.body = [s for s in fn.body if not isinstance(s,ast.ImportFrom)]
    ns = dict(reader=NS(visible_lines=lambda s:s.split("\n")), TASK=g.JOB,
              lines=lambda files,p,a,b:"\n".join(files[p].decode().split("\n")[a-1:b]), project_source=lambda s:s,
              TARGET=TARGET,TEST="adapter_csv",sha=g.sha,boot=NS(read=lambda p:p))
    exec(compile(tree,"observation","exec"),ns)
    return ns["complete_lines"],ns["observation"],ns["case_states"]


def fixture(observe, second="read_file", test=True, sufficient=False, batches=None, early=False):
    files = {"csv_parser.py":b"\nwood\n"+b"z"*520+b"\ntwig"}
    actions = ["plan","read_file",second]+(["run_registered_test"] if test else [])+["evaluate","stop"]
    if batches is None:
        batches = [[("x","open","01","")]]
    if len(batches) == 2:
        actions.insert(2 if early else len(actions)-2,"evaluate")
    size = len(actions)
    counts, hypotheses, support, contrary = [], [], [], []
    pending = iter(batches)
    records, seen, turns, rows, tests = {}, {}, [], [], []
    prefix = g.sha(json.dumps([TASK,"local-synthetic-04/csv-local-only",TARGET],
                               separators=(",",":")).encode())[:16]
    for n,act in enumerate(actions,1):
        counts.append(len(hypotheses))
        if act == "evaluate":
            for key,state,pro,con in next(pending):
                hypotheses.append(NS(id=key,status=NS(value=state),questions=[] if sufficient else [None]))
                support.append(pro)
                contrary.append(con)
        tool = act in g.TOOLS
        turns.append(dict(turn=n,sha256=P,bytes=250,evidence=list(seen),input_tokens=5,output_tokens=3))
        def put(k,**kw):
            records[f"{n}.{k}.json"] = dict(turn=n,**kw)
        for k in (g.COMMON.split()+(["credential"] if n==1 else [])+
                  (["tool_count","tool_fields","tool_arguments"] if tool else ["json_action"])):
            put(k,stage=k,**({"http_status":200} if k=="headers" else {}))
        put("intent",body_sha256=P,bytes=250,deadline=100.0,status="pending_unknown")
        put("sending",frame_sha256=P,status="unknown")
        put("sent",dispatch=1,status="sent_waiting")
        put("receipt",dispatch=1,status="validated")
        put("decoding",sdk=True)
        put("decoded",sdk=True)
        put("done",status="accepted",dispatch=1,evidence_count=len(seen))
        put("choice",offered=list(g.TOOLS),proposed=act if tool else "unknown")
        put("proposal",proposal="native" if tool else act,format="native" if tool else "ok",
            repeated_plan=False,counts=dict(pending=0,running=0,failed=0,done=0))
        put("loop",action=act,executed=tool,outcome="ok" if tool else "accepted")
        if not tool:
            continue
        key = f"{prefix}-{len(rows)+1}.0"
        row = dict(id=key,kind=g.TOOLS[act],digest=P,partial=n!=3)
        rows.append(row)
        seen[key] = {}
        if act == "run_registered_test":
            tests.append(NS(evidence_id=key,result_index=0,started=True))
            row.update(test_id="adapter_csv",tests_run=5,exit_code=1,status="completed",outcome="failed")
        else:
            path = "csv_parser.py"
            row.update(path=path,first=1 if n==2 else 4,last=3 if n==2 else 4)
            source = files[path].decode()
            seen[key]["excerpt"] = source[:501]+"[truncated]" if n==2 else source.split("\n")[-1]
    report = NS(tests=tests,hypotheses=hypotheses,
                sufficient=sufficient,state=NS(value="completed" if sufficient else "stopped"))
    loop = NS(turns=[NS(action=a,outcome="ok" if a in g.TOOLS else "accepted") for a in actions],
              limitations=[])
    view = observe(report,loop,NS(seen=seen,transcript=turns,accepted_counts=counts),rows,files,NS(glob=lambda _:[]))
    def refs(group):
        return [[list(seen)[int(i)] for i in ids] for ids in group]
    v = dict(**view,local_synthetic=True,mode="live",model="deepseek-flash",target=TARGET,task=TASK,
             unseen=0,sufficient=sufficient,turns=turns,evidence=rows,saved_indices=list(range(len(tests))),
             hypothesis_support=refs(support),contrary=refs(contrary))
    f = dict(**VERSION,status="live_complete",mode="live",live_transport=True,environment="container",
             model=v["model"],thinking="disabled",sdk="0.1.9",scope=P,external_provenance_checked=True,
             source_count=277,dependency_count=3101,offline_anchor_model_allowed=False,
             public_source="source_mismatch",step4b=False,cleanup=True,revoked=True,sender_ready=True,
             sender_reaped=True,pinned_ca=True,reserved=0,faults=[],provider_failures=0,prescan="completed",
             catalog_count=1,elapsed_ms=9000,files={p:g.sha(b) for p,b in files.items()},model_calls=size,
             feedback=len(rows),tool_calls=len(rows),saved=len(tests),consumed=len(tests),
             starts=len(tests),released_executions=len(tests),
             stop="sufficient_evidence" if sufficient else "no_useful_action")
    for k in "requests sent confirmed dispatch final_checked sdk_prepared sdk_encoded native capture".split():
        f[k] = size
    for k in "issue report_json report_md imports_sha256 sender_imports_sha256 visibility_sha256".split():
        f[k] = P
    return json.loads(json.dumps([f,v,LABEL,records]))


def run():
    complete, observe, states = helpers()
    def make(**kw):
        return fixture(observe,**kw)
    def score(data):
        return g.assess(*data,TASK,P,VERSION)
    def reject(func):
        try:
            func()
        except (ValueError,KeyError,TypeError):
            check(True)
        else:
            raise AssertionError()
    check(score(make()) == dict(status="live_complete", success=True))
    check(score(make(test=False,sufficient=True)) == dict(status="live_complete", success=False))
    check(not score(make(test=False))["success"])
    check(not score(make(second="search_code"))["success"])
    check(score(make(sufficient=True))["success"])
    data = make()
    check(data[1]["evidence"][0]["lines"] == [2])
    data[2]["required"][0]["lines"].append(3)
    check(not score(data)["success"])
    for s,expected in [(" "*3+"\n[redacted]\nseed",[3]),("a"*501+"\n"+"b"*30,[1]),
                       ("a"*502+"\n"+"b"*30,[]),("bud\n"+"b"*509,[1])]:
        check(complete(1,s.split("\n"),s,s,s if len(s)<=512 else s[:501]+"[truncated]")==expected)
    check(complete(1,["bud","twig"],"bud\ntw","bud\ntw","bud\ntw")==[1])
    check(complete(1,[None],"[redacted]","[redacted]","[redacted]")==[])
    check(complete(1,["leaf"],"leaf","leaf","")==[])
    for index in (0,1):
        data = make()
        data[1]["hypothesis_support"][0].pop(index)
        check(not score(data)["success"])
    data = make()
    v = data[1]
    a,b = v["hypothesis_support"][0]
    v.update(hypothesis_support=[[a],[b]],contrary=[[],[]],
             hypotheses=[v["hypotheses"][0],dict(index=1,latest=1,status="open",questions=0)])
    v["accepted_counts"][-1] = 2
    check(not score(data)["success"])
    for state in ("open","rejected"):
        data = make()
        data[1]["hypotheses"][0]["status"] = state
        data[1]["contrary"][0].append(data[1]["evidence"][-1]["id"])
        check(not score(data)["success"])
    data = make()
    data[1]["hypothesis_support"] = [[]]
    check(not score(data)["success"])
    data = make()
    data[1]["evidence"][-1].update(outcome="passed",exit_code=0)
    check(not score(data)["success"])
    data = make()
    check(not g.supported(data[1],g.timeline(data[1],data[3]),{a:{1},b:{2}},{1,2},5))
    for changes in [dict(status="refused"),dict(stop="task_cancelled"),dict(cleanup=False),
                    dict(revoked=False),dict(sender_reaped=False),dict(dispatch=0),dict(saved=0),
                    dict(commit=P),dict(scope="0"*64),dict(reserved=1),dict(confirmed=5),
                    dict(faults=[{}]),dict(live_transport=False),dict(starts=0),
                    dict(sample_commit="0"*40),dict(stop="sufficient_evidence")]:
        data = make()
        data[0].update(changes)
        reject(lambda:score(data))
    for changes in [dict(result_index=1),dict(started=False),dict(status="timeout"),
                    dict(exit_code=0),dict(tests_run=0)]:
        data = make()
        data[1]["evidence"][-1].update(changes)
        reject(lambda:score(data))
    for changes in [dict(visible=[]),dict(evaluation=3),dict(hypothesis_support=[["fake"]]),
                    dict(task="0"*32),dict(saved_indices=[]),dict(runtime="failed"),dict(sufficient=True)]:
        data = make()
        data[1].update(changes)
        reject(lambda:score(data))
    for key in ("1.receipt.json","2.done.json","3.sent.json","5.loop.json","6.decoded.json"):
        data = make()
        data[3][key]["turn"] = False
        reject(lambda:score(data))
    for changes in [dict(path="oak"),dict(lines=[True]),dict(lines=[]),dict(path="../elm")]:
        data = make()
        data[2]["required"][0].update(changes)
        reject(lambda:score(data))
    reject(lambda:g.parse(b'{"a":0,"a":1}'))
    f,v,label,records = make()
    def encode(obj):
        return json.dumps(obj).encode()
    raw = {k:encode(obj) for k,obj in records.items()}
    v["stages"] = {k:g.sha(b) for k,b in raw.items()}
    raw["visibility.json"] = encode(v)
    f["visibility_sha256"] = g.sha(raw["visibility.json"])
    raw["result.json"] = encode(f)
    raw["label"] = encode(label)
    manifest = "\n".join(k+"="+f["files"][k] for k in sorted(f["files"]))
    args = [set(records),g.sha(raw["result.json"]),g.sha(raw["label"]),TASK,P,VERSION,
            g.sha(manifest.encode()),P]
    def bound():
        return g.bundle(lambda k,p:g.verified(raw[k],p),*args)
    check(bound()["success"])
    for k in ("label","result.json","visibility.json","2.intent.json","3.loop.json","5.done.json"):
        original = raw[k]
        raw[k] += b" "
        reject(bound)
        raw[k] = original
    args[0].add("7.failed.json")
    reject(bound)
    args[0].remove("7.failed.json")
    args[-2] = P
    reject(bound)
    g.require(total == 69)
    for changes in (dict(test_id="other"),dict(tests_run=2),dict(tests_run=5.0)):
        data = make()
        data[1]["evidence"][-1].update(changes)
        reject(lambda:score(data))
    data = make()
    data[2]["required"] *= 2
    reject(lambda:score(data))
    ids = ("plain","empty","quoted_comma","escaped_quote","mixed")
    header = "adapter_csv　completed / failed　登记 5 例，fixture"
    rows = [f"{'失败' if i==1 else '通过'}　#{i} {key} fixture" for i,key in enumerate(ids,1)]
    r = NS(task_id=TASK,commit_id=TARGET,test_id="adapter_csv",started=True,tests_run=5,
           execution_status=NS(value="completed"),test_outcome=NS(value="failed"),
           summary="\n".join([header,*rows]))
    task = NS(task_id=TASK,test_results=[r])
    check(states(task) == [dict(result_index=0,summary_sha256=g.sha(r.summary.encode()),
                                cases={k:"失败" if k=="plain" else "通过" for k in ids})])
    r.summary += "\n" + rows[0]
    check(set(states(task)[0]["cases"].values()) == {"未知"})
    for key in ("task_id","commit_id","test_id"):
        task.test_results = [NS(**{**vars(r),key:"other"})]
        check(states(task) == [])
    left = ("x","open","0","")
    right = ("y","open","1","")
    both = ("z","open","01","")
    revised = ("x","revised","01","")
    rejected = ("z","rejected","01","2")
    multi = [[left],[both,right]]
    data = make(batches=multi)
    check(data[1]["accepted_counts"] == [0,0,0,0,0,1,3])
    check(score(data)["success"])
    check(score(make(batches=[[both],[right]]))["success"])
    check(not score(make(batches=[[left],[right]]))["success"])
    check(not score(make(batches=[[both],[rejected,right]]))["success"])
    check(not score(make(batches=[[both],[("z","revised","01","2")]]))["success"])
    check(score(make(batches=[[left],[revised]],early=True))["success"])
    reject(lambda:score(make(batches=[[both],[right]],early=True)))
    reject(lambda:score(make(batches=[[("x","open","0","2")],[right]],early=True)))
    reject(lambda:score(make(batches=[[left],[("x","revised","1","")]])))
    reject(lambda:score(make(batches=[[left],[right,right]])))
    reject(lambda:score(make(batches=[[left],[]])))
    for i,value in [(0,1),(2,1),(5,True),(5,0),(5,4),(6,2)]:
        data = make(batches=multi)
        data[1]["accepted_counts"][i] = value
        reject(lambda:score(data))
    data = make(batches=multi)
    del data[1]["accepted_counts"]
    reject(lambda:score(data))
    data = make(batches=multi)
    data[1]["hypotheses"][1]["latest"] = 0
    reject(lambda:score(data))
    # Exercise the full byte-bound interface with both batches and a later rejection.
    for batches,expected in [(multi,True),([[both],[rejected,right]],False)]:
        f,v,label,records = make(batches=batches)
        raw = {k:encode(obj) for k,obj in records.items()}
        v["stages"] = {k:g.sha(b) for k,b in raw.items()}
        raw["visibility.json"] = encode(v)
        f["visibility_sha256"] = g.sha(raw["visibility.json"])
        raw["result.json"] = encode(f)
        raw["label"] = encode(label)
        args = [set(records),g.sha(raw["result.json"]),g.sha(raw["label"]),TASK,P,VERSION,
                g.sha(manifest.encode()),P]
        check(bound()["success"] is expected)


if __name__ == "__main__":
    try:
        run()
        print(json.dumps(dict(status="passed",checks=total,dispatch=0)))
    except Exception:
        print(json.dumps(dict(status="failed",checks=total)))
        sys.exit(1)
