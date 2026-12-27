"""Narrow, host-built sources for personal conditions in the synthetic team host.

No user-supplied table, path, inbox, model, contact, ERP session or selector.
A source key is an opaque locator, never an instruction or a permission.
"""

from dataclasses import dataclass
import json

from central import Rejected
from office_comparisons import compare
from office_consult import consultations
from office_files import fail
from office_library import COMPANIES, _document, _meta, digest, team

CHOICES = {
    "publication": {"new": "发布新的正式版"},
    "answers": {"more": "收到新回复", "all": "收齐全部回复"},
    "availability": {"covered": "可用量达到核定需求", "short": "可用量低于核定需求"},
    "dispatch": {
        "late": "最早可发日晚于承诺日",
        "date": "最早可发日变化",
        "aligned": "最早可发日不再晚于承诺日",
    },
}
CAP = 120


@dataclass(frozen=True)
class Reading:
    view: dict
    scope: str
    value: object


def _make(actor, topic, ref, scope, proof, value, company, title, detail, **extra):
    target = digest(["source/1", actor, topic, ref])
    authority = digest(["right/1", actor, target, scope])
    modes = dict(CHOICES[topic])
    if topic in ("availability", "dispatch"):
        modes.pop(value[0], None)
    view = dict(
        target=target,
        topic=topic,
        title=title,
        company=company,
        detail=detail,
        revision=digest(["reading/1", authority, proof, value, title, detail]),
        modes=modes,
        **extra,
    )
    return Reading(view, authority, value)


def _publications(a, actor, epoch, looking):
    for row in a.db.execute(
        """SELECT d.id FROM docs d JOIN versions v ON v.id=d.head AND v.doc=d.id
           JOIN receipts r ON r.actor='@library' AND r.op='shelf.doc' AND r.nonce=d.id
           WHERE v.kind='published' ORDER BY v.rowid DESC"""
    ):
        doc = row["id"]
        if looking and digest(["source/1", actor, "publication", doc]) not in looking:
            continue
        try:
            d, role = _document(a, actor, doc)
            a.need(actor, doc, "history")
            v = a.version(actor, doc, d["head"])
            _meta(a, actor, v)
            route = a._route_epoch(actor, team(d["project"], role))
        except Rejected:
            continue
        yield _make(
            actor,
            "publication",
            doc,
            [epoch, role, route, d["epoch"]],
            [v["id"], v["blob"]],
            v["id"],
            COMPANIES[d["project"]],
            d["title"],
            "正式版 " + v["id"][:8],
            doc=doc,
            version=v["id"],
        )


def _answers(a, actor, epoch):
    for q in consultations(a, actor):
        if q["reviewer"] == actor and q["question"]:
            reading = _make(
                actor,
                "answers",
                q["key"],
                [epoch, q["key"]],
                q["answered"],
                [q["answered"], q["count"]],
                COMPANIES[q["company"]],
                q["title"],
                f"已收到 {q['answered']} / {q['count']} 份回复",
                consultation=q["key"],
            )
            if q["answered"] == q["count"]:
                reading.view["modes"].clear()
            yield reading


def _checks(a, actor, epoch, topic, looking):
    # The eligible employee can already open this pair in comparison.get.
    # _evidence(checks=...) performs the two-sided release and content checks.
    # No review-only ERP view or upstream risk hint is upgraded to stock.
    kind = "stock" if topic == "availability" else "dispatch"
    for doc, title in a.db.execute(
        """SELECT p.doc,d.title FROM release_plans p JOIN docs d ON d.id=p.doc
           WHERE p.checks IS NOT NULL ORDER BY d.rowid DESC"""
    ):
        plan = a._plan(doc)
        if not a._coordinator(actor, plan) or not a.allowed(actor, doc, "discover"):
            continue
        rules = [
            check
            for check in a._personal_checks(actor, plan)
            if check["kind"] == kind and "pool" not in check and "schedule" not in check
        ]
        for rule in rules:
            ref = [doc, rule["id"]]
            if looking and digest(["source/1", actor, topic, ref]) not in looking:
                continue
            try:
                a.need(
                    actor,
                    doc,
                    "read",
                    "discover",
                    "edit" if a.allowed(actor, doc, "edit") else "publish",
                )
                live = {}
                rows, _, _ = a._evidence(plan, checks=[rule], live=live)
            except (Rejected, OSError, ValueError):
                continue
            if len(live) != 2:
                continue
            values = {r["slot"]: r["value"] for r in rows if "value" in r}
            (result,) = compare([rule], values)
            if result["state"] not in ("aligned", "conflict"):
                continue
            expires = min(r["expires"] for r in live.values())
            if expires <= a.now():
                continue
            pins = sorted((k, v["id"], v["value_digest"]) for k, v in live.items())
            context = [
                epoch,
                plan["epoch"],
                plan["entity"],
                rule,
                a._route_epoch(actor, rule["team"]),
                a._route_epoch(actor, plan["recipients"]),
            ]
            need, supply = values[rule["need"]], values[rule["supply"]]
            conflict = result["state"] == "conflict"
            if kind == "stock":
                # Pin the amount requested too. Lowering the requirement is
                # not evidence that available inventory has increased.
                request, available = json.loads(need), json.loads(supply)
                context.append(request)
                mark = ["short" if conflict else "covered", available["quantity"]]
                detail = (
                    f"{rule['sku']} · 需求 {request['quantity']} {rule['unit']} · "
                    f"可用 {available['quantity']} {rule['unit']}"
                )
            else:
                mark = ["late" if conflict else "aligned", supply]
                detail = f"承诺 {need} · 最早可发 {supply}"
            yield _make(
                actor,
                topic,
                ref,
                context,
                pins,
                mark,
                plan["entity"],
                title if len(rules) == 1 else title + " · " + rule["id"],
                detail,
                expires=expires,
            )


def choices(a, actor, topic, looking=None):
    if type(topic) is not str or topic not in CHOICES:
        fail(400)
    state = a.staff.state(actor)
    if not state or not state["active"]:
        fail()
    epoch = state["revision"]
    if topic == "publication":
        records = _publications(a, actor, epoch, looking)
    elif topic == "answers":
        records = _answers(a, actor, epoch)
    else:
        records = _checks(a, actor, epoch, topic, looking)
    result = {}
    for r in records:
        key = r.view["target"]
        if looking and key not in looking:
            continue
        if key in result:
            fail(409)
        if len(result) >= CAP:
            return result, True
        result[key] = r
        if looking and len(result) == len(looking):
            break
    return result, False


def met(mode, earlier, current):
    if mode == "new":
        return earlier != current
    if mode in ("more", "all"):
        return (
            current[1] == earlier[1]
            and current[0] > earlier[0]
            and (mode == "more" or current[0] == current[1])
        )
    if mode == "date":
        return earlier[1] != current[1]
    return current[0] == mode and earlier[0] != mode
