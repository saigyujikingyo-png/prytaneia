"""Pure fixture checks shared with the quiet probe, without any live builder."""
from hashlib import sha256
import json, math, re
import clock_runtime
import synthetic_supply as supply
import office_inquiry as question

MODEL = "synthetic-script"
EXPECTED={
    "short":("open","40"),"enough":("done","0"),"earlier":("done","0"),
    "late":("open","40"),"reserved":("done","0"),"replacement":("done","0"),
    "unit":("review",None),"split":("review",None),"unknown":("review",None),
    "revoked":("denied",None),"offline":("offline",None),"unseen":("open","10"),
}
assert set(EXPECTED)==set(supply.CASES)
TOOLS=set(question.TOOLS)
START={"silent","defer","verify"}
TERMINAL={"open","done","review"}


def compact(value):
    return sha256(json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()).hexdigest()[:24]


def strict(pairs):
    assert len(dict(pairs))==len(pairs)
    return dict(pairs)


def time_value(t):
    assert type(t) in {float,int} and math.isfinite(t) and 0<=t<=600_000


def anchor(label,reads,finished):
    # A fresh, memory-only copy of exactly the local fixture. No daemon, file
    # store, service credentials, model, chat history or external calls.
    a,p,r="synthetic-editor","synthetic-project",sha256(b"synthetic-paper").hexdigest()
    provider,_=supply.make(a,p,r,lambda:1_900_000_000,dict,case=label)
    inquiry=provider.inquiry(a,p,r)
    scene=inquiry.scene()
    first=compact([question._prompt(scene,None,{},question.TOOLS),
                   question._schema([*question.TOOLS,"verify","defer","silent"])])
    observed={}
    for read in reads:
        tool=read["tool"]
        data=inquiry.read(tool)
        assert read==dict(tool=tool,status=data["status"],version=data["revision"][:12],
                          digest=compact(data))
        observed[tool]=data
    return first,scene["revision"][:12],inquiry.verify(observed) if finished else None,scene,observed


def inspect(doc,seen,body):
    assert set(doc)=={"results","suite","synthetic"} and doc["suite"]=="quiet" and doc["synthetic"] is True
    assert type(doc["results"]) is list and len(doc["results"])==1
    d,=doc["results"]
    base={"label","state","steps","calls","elapsed_ms","reads","events","stopped","requested",
          "completed","model","source","registered","sends","writes"}
    optional={"version","question","gap","sources","verified"}
    assert base<=d.keys()<=base|optional
    assert d["source"]==body and d["model"]==MODEL and d["registered"] is False
    assert type(d["writes"]) is int and type(d["sends"]) is int and d["writes"]==d["sends"]==0
    label=d["label"]
    assert label in EXPECTED
    state=d["state"]
    assert state in {"denied","offline","stale","silent","defer","invalid","budget"}|TERMINAL
    assert d["stopped"] in {None,"deadline","guard","foreground"}
    assert (state=="stale")==bool(d["stopped"])
    time_value(d["elapsed_ms"])
    for k in ("calls","requested","completed"):
        assert type(d[k]) is int
    for k in ("steps","reads","events"):
        assert type(d[k]) is list
    steps,reads,events=d["steps"],d["reads"],d["events"]
    assert 0<=d["completed"]<=d["requested"]<=d["calls"]==len(events)<=5
    assert all(t in TOOLS|START for t in steps)
    assert not any(t in START for t in steps[:-1])
    used=[r["tool"] for r in reads]
    assert [t for t in steps if t in TOOLS]==used and len(set(used))==len(reads)<=4
    selected=[]
    for i,e in enumerate(events,1):
        required={"step","requested","completed","state","prompt"}
        opt={"ms","event","prompt_tokens","completion_tokens"}
        status=e["state"]
        if status=="selected":
            required|={"action","hypothesis","test","question"}
            assert e["completed"] and e["action"] in TOOLS|START
            assert re.fullmatch("[0-9a-f]{24}",e["hypothesis"])
            assert type(e["test"]) is type(e["question"]) is bool
            assert e["action"]=="silent" or (e["question"] and e["test"])
            selected.append(e["action"])
        else:
            assert i==len(events) and status in {"malformed","yield","timeout","unavailable","error","unfinished"}
        assert required<=e.keys()<=required|opt
        assert type(e["step"]) is int and e["step"]==i
        assert type(e["requested"]) is type(e["completed"]) is bool and e["completed"]<=e["requested"]
        assert re.fullmatch("[0-9a-f]{24}",e["prompt"])
        assert ("ms" in e)==e["requested"]
        if "ms" in e:time_value(e["ms"])
        if "event" in e:
            ident=e["event"]
            assert re.fullmatch("[a-f0-9]{16}",ident) and ident not in seen
            seen.add(ident)
        for k in ("prompt_tokens","completion_tokens"):
            if k in e:
                assert e["completed"] and type(e[k]) is int and 0<=e[k]<=1_000_000
    for k in ("completed","requested"):
        assert d[k]==sum(e[k] for e in events)
    assert steps==selected or (state=="stale" and steps==selected[:-1])
    gap=d.get("gap")
    assert gap is None or (type(gap) is str and re.fullmatch(r"\d{1,16}(\.\d{1,8})?",gap))
    if "question" in d:assert type(d["question"]) is bool
    if "version" in d:assert d["version"]=="" or re.fullmatch("[a-f0-9]{12}",d["version"])
    if state not in TERMINAL:
        assert not d.get("verified") and not d.get("sources") and gap is None
    if state in {"defer","silent"}:
        assert steps[-1]==state and len(events)==len(steps)
    scene,observed=None,{}
    if label in {"revoked","offline"}:
        assert state in {EXPECTED[label][0],"stale"} and not steps and not reads and not events
    elif events or d.get("version"):
        first,rev,check,scene,observed=anchor(label,reads,state in TERMINAL)
        assert d["version"]==rev
        if events:assert events[0]["prompt"]==first
        if check:
            assert steps and steps[-1]=="verify" and used and len(events)==len(steps)
            assert d["verified"]==rev and d["sources"]==dict.fromkeys(used,rev)
            assert state==check["state"] and gap==check.get("gap") and d["question"] is True
    else:
        assert state=="stale" and not steps and not reads
    if state in TERMINAL:
        status="checked" if len(used)==4 and EXPECTED[label]==(state,gap) else "partial"
    elif state in ("denied","offline") and label in ("revoked","offline"):
        status="guarded"
    else:
        status=state
    outcome=dict(label=label,state=state,grade=status,steps=steps,reads=used,
                 requested=d["requested"],completed=d["completed"],gap=gap,
                 model_ids=sum("event" in e for e in events),elapsed_ms=d["elapsed_ms"])
    if d["stopped"]:outcome["stop"]=d["stopped"]
    if events and events[-1]["state"]!="selected":
        outcome["failure"]=events[-1]["state"]
    return outcome,scene,observed
