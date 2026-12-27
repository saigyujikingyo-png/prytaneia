"""Shared follow-through over independently published Office handoffs.

Discovery is a read projection. No channel, job, implicit invitations, role
changes or generated promises. Only human acts write to the Office ledger.
"""

import json
from dataclasses import dataclass

from central import Rejected
from office_consult import _scope
from office_delivery_notes import SALES, STORE, comparable, pairs, register
from office_comparisons import compare
from office_files import fail
from office_library import (
    COMPANIES,
    _document,
    _receipt,
    digest,
    exact,
    plain,
    project_role,
)
from office_storage import DIGEST

OPTIONS = {
    "calendar": "销售核对能否调整承诺日",
    "supply": "仓库核对能否提前备齐",
    "split": "双方核对能否分批交付",
}
RECHECK = {"recheck": "核实更新后的两份正式资料"}
VERBS = {
    "take": "接手这件事",
    "release": "交回协调",
    "submit": "提交核对结果",
    "return": "请接手人再核实",
    "confirm": "确认两边的记录已对齐",
}
FOLLOW = 24 * 60 * 60
SPEC = dict(id="delivery", kind="dispatch", need=SALES, supply=STORE)


@dataclass(frozen=True)
class Matter:
    view: dict
    audience: str
    proof: str
    expires: int


def _roles(a, notes):
    editors = sorted({n["author"] for n in notes})
    reviewers = sorted({n["publisher"] for n in notes})
    if len(editors) < 2 or not reviewers or set(editors).intersection(reviewers):
        return None
    holders = []
    for n in notes:
        d, _ = _document(a, n["author"], n["doc"])
        if d["head"] != n["version"]:
            return None
        holders.append([d["id"], d["epoch"], n["author"], n["publisher"]])
        for person in editors + reviewers:
            holders.append(
                _scope(a, person, d, "editor" if person in editors else "reviewer")
            )
    return digest(["joint/1", holders])


def _history(a, key, audience, op="matter.step", *, limit=16):
    rows = a.db.execute(
        """SELECT c.id,c.actor,c.at,r.reply FROM changes c
           JOIN receipts r ON r.actor=c.actor AND r.op=?
                           AND r.nonce=CAST(c.id AS TEXT)
           WHERE c.kind=? AND c.target=? ORDER BY c.id DESC LIMIT ?""",
        (op, op, key, limit),
    )
    for row in rows:
        note = json.loads(row["reply"])
        if note["audience"] != audience:
            return
        yield dict(**note, actor=row["actor"], at=row["at"], seq=row["id"])


def _item(a, actor, company, ref, sources, role):
    key = digest(["matter/1", company, ref])
    reason, delta, audience = None, None, None
    expired = [
        s["side"] + "依据有效至 " + s["expired"] for s in sources if s.get("expired")
    ]
    if expired:
        reason = "、".join(expired) + "，已过期。请核实并修订原件。"
    elif len(sources) != 2:
        reason = "只见一份依据，请核实对应的另一份正式资料"
    elif not all(n["note"] for n in sources):
        reason = "有效依据不全，请核实原件和有效期"
    else:
        sales, warehouse = (n["note"] for n in sources)
        if not comparable(sales, warehouse):
            reason = "请核实货品、数量、单位和日期能否逐项对应"
        else:
            try:
                audience = _roles(a, sources)
            except Rejected:
                audience = None
            if not audience:
                reason = "请核实双方能否独立确认，并共同查阅这两份资料"
            else:
                dates = {n["side"]: n["note"]["date"] for n in sources}
                (checked,) = compare([SPEC], dates)
                if checked["state"] not in ("conflict", "aligned"):
                    reason = "请核实发货日期"
                else:
                    delta = checked.get("days_late", 0)
    proof = digest(["joint.basis/1", audience, sources])
    exposed = [{k: v for k, v in row.items() if k != "epoch"} for row in sources]
    view = dict(
        id=key,
        company=company,
        ref=ref,
        sources=exposed,
        days=delta,
        question=reason,
        state="verify",
        history=[],
        actions=[],
        owner=None,
        option=None,
        due=None,
        overdue=False,
        attention=False,
        options={} if reason else OPTIONS,
        revision=proof,
    )
    if reason:
        # Evidence gaps are private to a relevant verifier. Never contact a
        # second party, publish a conclusion or expose the old discussion.
        if role == "reviewer":
            view["attention"] = bool(expired)
            return Matter(view, "", proof, 0)
        return None
    until = min(n["note"]["until"] for n in sources)
    history = list(_history(a, key, audience))
    last = history[0] if history else {}
    step = last.get("action")
    if (
        not delta
        and not step
        and not _receipt(a, "@library", "matter.detected", audience)
    ):
        return None
    owner = last.get("owner")
    due = last.get("due")
    if step == "release" or (step == "confirm" and last["proof"] != proof):
        owner, due = None, None
    actions = []
    if step == "confirm" and last["proof"] == proof:
        state, attention = "confirmed", False
    elif step == "submit" and last["proof"] == proof and not delta:
        state = "review"
        attention = role == "reviewer"
        if attention and actor != owner:
            actions = ["confirm", "return"]
        elif actor == owner:
            actions = ["release"]
    elif not owner:
        state = "open"
        attention = role == "editor"
        if attention:
            actions = ["take"]
    else:
        state = "owned" if delta else "ready"
        changed = proof != last["proof"]
        attention = actor == owner and (changed or step == "return" or not delta)
        if actor == owner:
            actions = ["release"] if delta else ["submit", "release"]
    if state == "open" and not delta:
        view["options"] = RECHECK
    elif owner and last["option"] in RECHECK:
        view["options"] = RECHECK
    overdue = bool(owner and due and a.now() >= due and state in ("owned", "ready"))
    if overdue:
        attention = True
        if role == "reviewer":
            actions.append("release")
    view.update(
        state=state,
        owner=owner,
        due=due if state in ("owned", "ready") else None,
        overdue=overdue,
        attention=attention,
        actions=actions,
        option=last.get("option") if owner else None,
        revision=digest(["matter.read/1", actor, proof, last, state, overdue]),
        history=[
            dict(
                action=h["action"],
                actor=h["actor"],
                at=h["at"],
                note=h["note"],
                option=h["option"],
                current=h["proof"] == proof,
                versions=h["versions"],
                direction={**OPTIONS, **RECHECK}.get(h["option"]),
            )
            for h in history
        ],
    )
    return Matter(view, audience, proof, until)


def discover(a, actor):
    result, limited = [], False
    for company in COMPANIES:
        try:
            role = project_role(a, actor, company)
        except Rejected:
            continue
        if role not in ("editor", "reviewer"):
            continue
        groups = pairs(a, actor, company)
        if groups is None:
            limited = True
            continue
        for ref, entries in groups:
            item = _item(a, actor, company, ref, entries, role)
            if item:
                result.append(item)
    return result, limited


def publication(a, actor, plan):
    """Retain an unclaimed conflict when its evidence is corrected rapidly.

    The marker bears only an exact authorization/evidence lineage. It cannot be
    actioned without the new, mutually accessible heads. Roll back with publish.
    """
    info = plan["entries"][0]
    if info["parent"]:
        for item in discover(a, actor)[0]:
            if item.view["days"] and any(
                r["doc"] == info["doc"] for r in item.view["sources"]
            ):
                a.remember(
                    "@library", "matter.detected", item.audience, True, lambda: True
                )
    register(a, actor, plan)


def _current(a, actor, key):
    if type(key) is not str or not DIGEST.fullmatch(key):
        fail(400)
    for item in discover(a, actor)[0]:
        if item.view["id"] == key:
            return item
    fail(409, "Refresh your shared work")


def proposal(a, actor, intent):
    exact(intent, "kind", "target", "revision", "action", "option", "note")
    item = _current(a, actor, intent["target"])
    view = item.view
    action = intent["action"]
    if view["revision"] != intent["revision"] or action not in view["actions"]:
        fail(409, "Check the current evidence and owner")
    if action == "take":
        if type(intent["option"]) is not str or intent["option"] not in view["options"]:
            fail(400)
    elif intent["option"] is not None:
        fail(400)
    if action == "take" and intent["note"] is None:
        text = None
    else:
        text = plain(intent["note"], 240)
    a._valid_until(item.expires)
    if view["due"] and not view["overdue"]:
        a._valid_until(view["due"])
    choice = intent["option"] if action == "take" else view["option"]
    data = dict(
        company=view["company"],
        category="delivery",
        entries=[],
        meeting=view,
        action=action,
        decision=VERBS[action],
        option=choice,
        reason=text,
        follow=FOLLOW if action == "take" else None,
    )
    return data, [item.audience, item.proof], []


def save(a, actor, plan):
    v = plan["meeting"]
    live = _current(a, actor, v["id"])
    if live.view != v:
        fail(409)
    step = plan["action"]
    event = a.event("matter.step", v["id"], actor)
    record = dict(
        audience=live.audience,
        proof=live.proof,
        action=step,
        versions=[n["version"] for n in v["sources"]],
        owner=actor if step == "take" else v["owner"],
        due=int(a.now()) + FOLLOW if step in ("take", "return") else v["due"],
        option=plan["option"],
        note=plan["reason"],
    )
    a.remember(actor, "matter.step", str(event), record, lambda: record)
    return dict(target=v["id"], audience=live.audience)


def acknowledge(a, actor, result):
    item = _current(a, actor, result["target"])
    if not item.audience or item.audience != result["audience"]:
        fail()
