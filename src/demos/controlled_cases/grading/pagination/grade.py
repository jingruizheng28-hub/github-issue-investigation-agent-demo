"""Post-run only. No imports from the driver or project."""
import hashlib
import json
import math
from pathlib import Path
import re
import stat
import sys

COUNTS = {"pagination_repro": 2, "adapter_pagination": 5}
TOOLS = dict(read_file="file", search_code="match", list_repository_files="listing",
             run_registered_test="test", get_repository_metadata="metadata", get_test_catalog="catalog")
COMMON = "packet frame dns connect tls write http headers envelope received structure finish_reason usage sanitize handoff"
JOB = "controlled-v1-pagination"
VERSION = dict(commit="c800be7ea9da4dbcdecb74a418c0da39bfebf72f",
               parent="7308f3234a33ae790ead7853d3eb4561b0edbdfc",
               tree="31cb2a2669b680f2afbb9252e2f786efc381e89d",
               sample_tree="d11e8806103210e9dc7546560101c3ad77d0ecea",
               sample_commit="19d0a58d4422cfc8a32c27bbef461e0d7f703886")


def require(ok):
    if not ok:
        raise ValueError()


def integer(x, lo=0, hi=2**63-1):
    require(type(x) is int and lo <= x <= hi)
    return x


def hexid(x, length=64):
    require(type(x) is str and len(x) == length and re.fullmatch("[a-f0-9]+", x))
    return x


def sha(data):
    return hashlib.sha256(data).hexdigest()


def unique(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


def parse(data):
    obj = json.loads(data.decode("utf8"), object_pairs_hook=unique,
                     parse_constant=lambda _: require(False))
    require(type(obj) is dict)
    return obj


def match(obj, **expected):
    for key, value in expected.items():
        require(type(obj[key]) is type(value) and obj[key] == value)


def array(value):
    require(type(value) is list)
    return value


def requirements(label, files, target):
    require(set(label) == {"target", "required"} and label["target"] == hexid(target, 40))
    require(len(array(label["required"])) == 2)
    needed = set()
    paths = set()
    for item in label["required"]:
        require(set(item) == {"path", "lines"})
        p = item["path"]
        require(p in files and p.casefold() not in paths and "\\" not in p and ":" not in p
                and all(s.strip() and s not in (".","..") for s in p.split("/")))
        paths.add(p.casefold())
        nums = array(item["lines"])
        require(nums and len(nums) == len(set(nums)))
        needed.update((p, integer(n, 1)) for n in nums)
    return needed


def stages(records, turn, n):
    def take(key, **fields):
        obj = records.pop(f"{n}.{key}.json")
        match(obj, turn=n, **fields)
        require(len(obj) == 1+len(fields))

    def row(key):
        return records[f"{n}.{key}.json"]

    action = row("loop")["action"]
    tool = action in TOOLS
    require(tool or action in ("plan", "revise_plan", "evaluate", "continue", "stop"))
    take("loop", action=action, outcome="ok" if tool else "accepted", executed=tool)
    match(turn, turn=n)
    deadline = row("intent")["deadline"]
    require(type(deadline) in (int,float) and math.isfinite(deadline) and deadline > 0)
    take("intent", body_sha256=hexid(turn["sha256"]), bytes=integer(turn["bytes"],1,96000),
         deadline=deadline, status="pending_unknown")
    take("sending", status="unknown", frame_sha256=hexid(row("sending")["frame_sha256"]))
    take("sent", dispatch=1, status="sent_waiting")
    take("receipt", dispatch=1, status="validated")
    take("decoding", sdk=True)
    take("decoded", sdk=True)
    take("done", status="accepted", dispatch=1, evidence_count=len(array(turn["evidence"])))
    offered = array(row("choice")["offered"])
    require(offered and len(set(offered)) == len(offered) and set(offered) <= TOOLS.keys())
    require(not tool or action in offered)
    take("choice", offered=offered, proposed=action if tool else "unknown")
    counts = row("proposal")["counts"]
    require(set(counts) == {"running","failed","pending","done"})
    for value in counts.values():
        integer(value)
    take("proposal", proposal="native" if tool else action, format="native" if tool else "ok",
         counts=counts, repeated_plan=False)
    marks = COMMON.split() + (["credential"] if n == 1 else [])
    marks += "tool_count tool_fields tool_arguments".split() if tool else ["json_action"]
    for key in marks:
        take(key, stage=key, **({"http_status":200} if key == "headers" else {}))
    return action


def timeline(v, records):
    remaining = records.copy()
    actions = [stages(remaining, turn, n) for n,turn in enumerate(array(v["turns"]),1)]
    require(not remaining and actions[0] == "plan" and actions[-1] == "stop"
            and actions.count("plan") == actions.count("stop") == 1)
    return actions


def evidence(f, v, actions):
    identity = [v["task"], "local-synthetic-04/pagination-local-only", v["target"]]
    prefix = sha(json.dumps(identity, separators=(",",":")).encode())[:16]
    rows = array(v["evidence"])
    require(len(rows) == integer(f["feedback"]))
    shown, reads, tests = [], {}, []
    failed = False
    calls = 0
    last = 0
    for n,act in enumerate(actions,1):
        require(v["turns"][n-1]["evidence"] == shown)
        if act not in TOOLS:
            continue
        last = n
        calls += 1
        index = 0
        while len(shown) < len(rows):
            r = rows[len(shown)]
            key = f"{prefix}-{calls}.{index}"
            if r["id"] != key:
                break
            index += 1
            shown.append(key)
            match(r, kind=TOOLS[act])
            require(type(r["partial"]) is bool)
            hexid(r["digest"])
            if act in ("read_file","search_code","list_repository_files"):
                require(r["path"] in f["files"])
            if act in ("get_test_catalog", "run_registered_test"):
                require(r["test_id"] in COUNTS)
            if act == "read_file":
                a = integer(r["first"],1)
                b = integer(r["last"],a,a+99)
                nums = array(r["lines"])
                require(nums == sorted(set(nums)))
                reads[key] = {(r["path"],integer(i,a,b)) for i in nums}
            elif act == "run_registered_test":
                match(r, started=True, status="completed", result_index=len(tests), partial=True)
                require(r["outcome"] in ("passed","failed") and r["test_id"] not in tests)
                match(r, tests_run=COUNTS[r["test_id"]])
                match(r, exit_code=int(r["outcome"] == "failed"))
                failed |= r["outcome"] == "failed"
                tests.append(r["test_id"])
        if act in ("read_file","run_registered_test"):
            require(index == 1)
    require(len(shown) == len(rows) and len(tests) <= 2)
    match(f, saved=len(tests), consumed=len(tests), tool_calls=calls)
    require(integer(f["released_executions"]) >= integer(f["starts"],len(tests)))
    require([integer(i) for i in array(v["saved_indices"])] == list(range(len(tests))))
    return reads, failed, last


def supported(v, actions, reads, needed, last):
    rounds = [n for n,a in enumerate(actions,1) if a == "evaluate"]
    ev = rounds[-1] if rounds else None
    match(v, evaluation=ev, visible=v["turns"][ev-1]["evidence"] if ev else [])
    pro, con = array(v["hypothesis_support"]), array(v["contrary"])
    require(len(rounds) <= len(pro) == len(con) <= 4*len(rounds))
    items = array(v["hypotheses"])
    counts = array(v["accepted_counts"])
    require(len(items) == len(pro) and len(counts) == len(actions))
    bounds = [integer(x,0,len(items)) for x in counts] + [len(items)]
    require(bounds[0] == 0)
    previous = {}
    found = False
    for n,action in enumerate(actions,1):
        start,end = bounds[n-1:n+1]
        require(1 <= end-start <= 4 if action == "evaluate" else start == end)
        visible = set(v["turns"][n-1]["evidence"])
        for i in range(start,end):
            h = items[i]
            match(h, index=i)
            integer(h["questions"],0,4)
            require(h["status"] in ("open","revised","rejected"))
            refs = array(pro[i])+array(con[i])
            require(len(set(refs)) == len(refs) and set(refs) <= visible)
            latest = integer(h["latest"],i,len(items)-1)
            match(items[latest], latest=latest)
            if latest in previous:
                j = previous[latest]
                require(j < start and items[j]["status"] != "rejected")
                require(set(pro[j]) <= set(pro[i]) and set(con[j]) <= set(con[i]))
                require(h["status"] != "open" or items[j]["status"] == "open")
            else:
                require(h["status"] != "revised")
            previous[latest] = i
            if n > last and latest == i and h["status"] != "rejected" and not con[i]:
                covered = set().union(*(reads.get(k, set()) for k in pro[i]))
                found |= needed <= covered
    return found


def assess(f, v, label, records, task, scope, version):
    match(f, **version, status="live_complete", mode="live", live_transport=True, environment="container",
          model="deepseek-flash", thinking="disabled", sdk="0.1.9", scope=hexid(scope),
          external_provenance_checked=True, source_count=277, dependency_count=3101,
          offline_anchor_model_allowed=False, public_source="source_mismatch", step4b=False,
          cleanup=True, revoked=True, sender_ready=True, sender_reaped=True, pinned_ca=True,
          reserved=0, faults=[], provider_failures=0, prescan="completed", catalog_count=2)
    require(not set(f).intersection(("failure","stage","boundary","sender_stage","ready_timeout")))
    integer(f["elapsed_ms"],1,119999)
    for key in ("issue","report_json","report_md","imports_sha256","sender_imports_sha256","visibility_sha256"):
        hexid(f[key])
    require(type(f["files"]) is dict and len(f["files"]) == 3)
    for pin in f["files"].values():
        hexid(pin)
    match(v, job=JOB, local_synthetic=True, mode="live", model=f["model"], target=f["sample_commit"],
          task=hexid(task,32), unseen=0)
    needed = requirements(label,f["files"],v["target"])
    n = integer(f["model_calls"],1,8)
    require(n == len(v["turns"]))
    for key in "requests sent confirmed dispatch final_checked sdk_prepared sdk_encoded native capture".split():
        match(f, **{key:n})
    actions = timeline(v,records)
    reads, failed, last = evidence(f,v,actions)
    success = supported(v,actions,reads,needed,last) and failed
    require(f["stop"] in ("no_useful_action","sufficient_evidence"))
    sufficient = f["stop"] == "sufficient_evidence"
    match(v, sufficient=sufficient, runtime="completed" if sufficient else "stopped")
    require(type(v["stop_flag"]) is bool and (not sufficient or v["stop_flag"] is True))
    require(not sufficient or (v["evaluation"] and v["evaluation"] > last and reads))
    return dict(status=f["status"], success=success)


def verified(data, pin):
    require(sha(data) == hexid(pin))
    return parse(data)


def read(path, pin):
    for p in (*reversed(path.parents),path):
        s = p.lstat()
        require(not s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_size <= 2000000)
    return verified(path.read_bytes(),pin)


def bundle(load, names, receipt, label, task, scope, version, file_pin, issue_pin):
    f = load("result.json",receipt)
    match(f, status="live_complete", scope=hexid(scope), cleanup=True)
    manifest = "\n".join(k+"="+hexid(v) for k,v in sorted(f["files"].items()))
    require(sha(manifest.encode()) == hexid(file_pin))
    match(f, issue=hexid(issue_pin))
    v = load("visibility.json",hexid(f["visibility_sha256"]))
    match(v, task=hexid(task,32),job=JOB)
    pins = v["stages"]
    require(type(pins) is dict and 0 < len(pins) <= 256 and set(pins) == names)
    require(all(re.fullmatch(r"[1-8][.][a-z_]+[.]json",k) for k in pins))
    records = {k:load(k,hexid(pin)) for k,pin in pins.items()}
    return assess(f,v,load("label",label),records,task,scope,version)


def main(args):
    require(sys.version_info[:3] == (3,12,10) and sys.flags.isolated and sys.flags.no_site
            and sys.dont_write_bytecode)
    receipt, label, task, scope, name = args
    require(re.fullmatch("[a-zA-Z0-9_-]+[.]json",name))
    run = Path(__file__).resolve().parents[5]/"work"/JOB
    def load(key,pin):
        return read(Path(__file__).resolve().parents[5]/"labels"/name if key=="label" else run/key,pin)
    names = {p.name for p in run.iterdir() if re.match(r"^\d+[.]",p.name)}
    return bundle(load,names,receipt,label,task,scope,VERSION,
                  "015eb06f0b17e23a1847cc0ddd45b8921d0d44be48fde867e304efdbc166ffee",
                  "24efae01cb8d93301225798a9143ae2494402dbba0b33c1e52746b96f0919dda")


if __name__ == "__main__":
    try:
        result = main(sys.argv[1:])
        print(json.dumps(result, sort_keys=True))
        sys.exit(0 if result["success"] else 1)
    except Exception:
        print('{"status":"refused","success":false}')
        sys.exit(2)
