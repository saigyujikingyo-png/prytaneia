"""Cross-reference published Office decisions without indexing private working copies.

A match is a question, never an instruction. Only a typed Office record that
passed independent review can contribute. The monitor projects, never writes.
"""

import re
from itertools import islice

from central import Rejected
from office_delivery_notes import end_of
from office_evidence import Evidence, LIMIT
from office_files import fail
from office_library import COMPANIES, _receipt, digest, exact, plain, project_role
from office_matters import FOLLOW, Matter, _history, _roles
from office_storage import DIGEST

SIDES = ("销售", "采购", "生产", "仓库", "质量", "技术", "运营", "财务")
WORK = ("备货", "发货", "采购", "排产", "送样", "检验", "资料更新", "资料交付")
ORDERS = ("已安排", "暂缓", "已完成", "已撤回", "待核实")
FIELDS = {
    "事项编号",
    "部门",
    "共同工作号",
    "工作内容",
    "对象编码",
    "本部门安排",
    "有效至",
}
CAP = 160
GROUP_LIMIT = 8
OP = "crosscheck.step"
PAGE = 6
ACTIONS = {
    "take": "接手核实关联",
    "release": "交回跟进",
    "submit": "提请复核结论",
    "return": "退回再核实",
    "confirm": "确认核实结果",
}
OUTCOMES = {"distinct": "分别办理，已核清各自范围", "aligned": "相关安排已核对一致"}


def parse(raw):
    if not raw or len(raw) > LIMIT:
        raise ValueError
    lines = raw.decode("utf-8-sig").replace("\r\n", "\n").removesuffix("\n").split("\n")
    if len(lines) != len(FIELDS):
        raise ValueError
    values = {}
    for line in lines:
        field, value = (x.strip(" ") for x in re.split("[：:]", line, maxsplit=1))
        if (
            field not in FIELDS
            or field in values
            or not line.isprintable()
            or not value
        ):
            raise ValueError
        values[field] = value
    for name in ("事项编号", "共同工作号", "对象编码"):
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", values[name]):
            raise ValueError
    if (
        values["部门"] not in SIDES
        or values["工作内容"] not in WORK
        or values["本部门安排"] not in ORDERS
    ):
        raise ValueError
    return dict(
        ref=values["事项编号"],
        side=values["部门"],
        shared=values["共同工作号"],
        task=values["工作内容"],
        subject=values["对象编码"],
        order=values["本部门安排"],
        through=values["有效至"],
        until=end_of(values["有效至"]),
    )


def group(note):
    return digest(["crosscheck.group/1", note["shared"], note["task"], note["subject"]])


RECORD = Evidence("collaboration", "collaboration", parse, group)


def _state(sources):
    orders = [s["note"]["order"] for s in sources]
    if "待核实" in orders:
        return "verify"
    active = sum(o in ("已安排", "已完成") for o in orders)
    if "暂缓" in orders and active:
        return "conflict"
    if active > 1:
        return "overlap"
    return "consistent"


def _expose(sources):
    return [{k: v for k, v in s.items() if k != "epoch"} for s in sources]


def _question(actor, company, source, finding):
    # Even an expired source must pass read, integrity and provenance checks.
    # Give only the author or publisher a private, single-source reminder.
    if actor not in (source["author"], source["publisher"]):
        return None
    key = digest(["record.check/1", company, source["doc"]])
    proof = digest([actor, finding, source])
    view = dict(
        id=key,
        company=company,
        revision=proof,
        sources=_expose([source]),
        finding=finding,
        state="verify",
        attention=True,
        actions=[],
        history=[],
        more=False,
        outcome=None,
        owner=None,
        overdue=False,
        due=None,
    )
    return Matter(view, "", proof, 0)


def _log(history, proof):
    return [
        dict(
            action=r["action"],
            actor=r["actor"],
            at=r["at"],
            note=r["note"],
            outcome=r["outcome"],
            current=r["proof"] == proof,
            versions=r["versions"],
            orders=r["orders"],
        )
        for r in history
    ]


def _joint(a, actor, company, sources, role):
    if (
        len({s["side"] for s in sources}) < 2
        or len({s["note"]["ref"] for s in sources}) < 2
    ):
        return None
    try:
        audience = _roles(a, sources)
    except Rejected:
        return None
    if not audience:
        return None
    # Bind membership to the exact set, never transfer past discussion to
    # a new contributor. Doc order is stable over subsequent publications.
    key = digest(
        [
            "crosscheck/1",
            company,
            group(sources[0]["note"]),
            [s["doc"] for s in sources],
        ]
    )
    history = list(_history(a, key, audience, OP, limit=PAGE + 1))
    last = history[0] if history else {}
    proof = digest(["crosscheck.basis/1", audience, sources])
    same = last.get("proof") == proof
    step = last.get("action")
    finding = _state(sources)
    owner = last.get("owner")
    if step == "release" or (step == "confirm" and not same):
        owner = None
    due = last.get("due") if owner else None
    actions = []
    outcome = None
    attention = False
    if step == "confirm" and same:
        state = "confirmed"
        outcome = last["outcome"]
    elif step == "submit" and same:
        state = "review"
        outcome = last["outcome"]
        if role == "reviewer" and actor != owner:
            attention = True
            actions = ["confirm", "return"]
        elif actor == owner:
            actions = ["release"]
    elif owner:
        state = "owned"
        if actor == owner:
            attention = not same or step == "return"
            actions = ["release"] if finding == "conflict" else ["submit", "release"]
    elif (
        finding == "consistent"
        and not step
        and not _receipt(a, "@library", "crosscheck.detected", digest([key, audience]))
    ):
        state = "reference"
    else:
        state = "open"
        if role == "editor":
            attention = True
            actions = ["take"]
    if state != "owned":
        due = None
    overdue = bool(due and a.now() >= due)
    if overdue:
        attention = True
        if role == "reviewer":
            actions.append("release")
    log = _log(history, proof)
    view = dict(
        id=key,
        company=company,
        revision=digest(["crosscheck.view/1", actor, proof, last, state, overdue]),
        sources=_expose(sources),
        finding=finding,
        state=state,
        attention=attention,
        actions=actions,
        owner=owner,
        overdue=overdue,
        due=due,
        outcome=outcome,
        history=log[:PAGE],
        more=len(log) > PAGE,
    )
    return Matter(view, audience, proof, min(s["note"]["until"] for s in sources))


def discover(a, actor):
    """One group, one alert, with a closed set of mutually readable sources."""
    result = []
    limited = False
    for company in COMPANIES:
        try:
            role = project_role(a, actor, company)
        except Rejected:
            continue
        if role not in ("reviewer", "editor"):
            continue
        grouped = {}
        mine = set()
        for entry in RECORD.candidates(a, actor, company):
            idx, source = entry[2:]
            k = idx.get("group")
            if type(k) is not str or not DIGEST.fullmatch(k):
                if actor in (source["author"], source["publisher"]):
                    limited = True
                continue
            grouped.setdefault(k, []).append(entry)
            if actor in (source["author"], source["publisher"]):
                mine.add(k)
        if sum(len(grouped[k]) for k in mine) > CAP:
            limited = True
            continue
        for k, entries in grouped.items():
            if k not in mine:
                continue
            if len(entries) > GROUP_LIMIT:
                limited = True
                continue
            sources = []
            for d, row, index, source in entries:
                note = RECORD.read(a, actor, d, row, index)
                if not note:
                    limited = True
                    continue
                source.update(note=note, issued=row["created"])
                if note["until"] <= a.now() or note["order"] == "待核实":
                    reason = "expired" if note["until"] <= a.now() else "verify"
                    reminder = _question(actor, company, source, reason)
                    if reminder:
                        result.append(reminder)
                    continue
                sources.append(source)
            if len(sources) != len(entries) or len(sources) < 2:
                continue
            sources.sort(key=lambda s: (s["side"], s["note"]["ref"], s["doc"]))
            item = _joint(a, actor, company, sources, role)
            if item:
                result.append(item)
    return result, limited


def _current(a, actor, key):
    if type(key) is not str or not DIGEST.fullmatch(key):
        fail(400)
    for item in discover(a, actor)[0]:
        if item.view["id"] == key and item.audience:
            return item
    fail(409, "Refresh the linked records")


def proposal(a, actor, intent):
    exact(intent, "kind", "target", "revision", "action", "note", "outcome")
    item = _current(a, actor, intent["target"])
    v = item.view
    action = intent["action"]
    if v["revision"] != intent["revision"] or action not in v["actions"]:
        fail(409, "Check the current sources and owner")
    outcome = intent["outcome"]
    if action == "submit":
        expected = "distinct" if v["finding"] == "overlap" else "aligned"
        if outcome != expected or v["finding"] == "conflict":
            fail(409, "Check the proposed outcome")
    elif outcome is not None:
        fail(400)
    reason = (
        None
        if action == "take" and intent["note"] is None
        else plain(intent["note"], 240)
    )
    a._valid_until(item.expires)
    if v["due"] and not v["overdue"]:
        a._valid_until(v["due"])
    data = dict(
        company=v["company"],
        category="collaboration",
        entries=[],
        crosscheck=v,
        action=action,
        decision=ACTIONS[action],
        outcome=outcome if action == "submit" else v["outcome"],
        reason=reason,
        follow=FOLLOW if action == "take" else None,
    )
    return data, [item.audience, item.proof], []


def save(a, actor, plan):
    v = plan["crosscheck"]
    item = _current(a, actor, v["id"])
    if item.view != v:
        fail(409)
    step = plan["action"]
    event = a.event(OP, v["id"], actor)
    record = dict(
        audience=item.audience,
        proof=item.proof,
        action=step,
        versions=[s["version"] for s in v["sources"]],
        orders=[s["note"]["order"] for s in v["sources"]],
        owner=actor if step == "take" else v["owner"],
        due=int(a.now()) + FOLLOW if step in ("take", "return") else v["due"],
        outcome=plan["outcome"] if step in ("submit", "confirm") else None,
        note=plan["reason"],
    )
    a.remember(actor, OP, str(event), record, lambda: record)
    return dict(target=v["id"], audience=item.audience)


def acknowledge(a, actor, result):
    if _current(a, actor, result["target"]).audience != result["audience"]:
        fail()


def history_page(a, actor, request):
    exact(request, "op", "target", "revision", "page")
    item = _current(a, actor, request["target"])
    v = item.view
    if v["revision"] != request["revision"]:
        fail(409, "The sources or decisions have changed")
    page = request["page"]
    if type(page) is not int or not 1 <= page <= 10000:
        fail(400)
    # Stop at the first scope break even when asked to skip ahead. The caller
    # receives only a local page number, never global event sequence numbers.
    start = (page - 1) * PAGE
    rows = list(
        islice(
            _history(a, v["id"], item.audience, OP, limit=start + PAGE + 1), start, None
        )
    )
    return dict(
        target=v["id"],
        revision=v["revision"],
        page=page,
        history=_log(rows[:PAGE], item.proof),
        more=len(rows) > PAGE,
    )


def publication(a, actor, plan):
    """Preserve a detected conflict even if someone corrects it before anyone takes it."""
    row = plan["entries"][0]
    if row["parent"]:
        for item in discover(a, actor)[0]:
            v = item.view
            if (
                v["state"] == "open"
                and v["finding"] in ("conflict", "overlap")
                and any(s["doc"] == row["doc"] for s in v["sources"])
            ):
                key = digest([v["id"], item.audience])
                a.remember("@library", "crosscheck.detected", key, True, lambda: True)
    RECORD.register(a, actor, plan)


def precedents(records):
    """Attach a pointer, never another case's conclusion, to a viewer's home.

    Run only over this person's *already released* complete rows. This does not
    enlarge the audience, change a work revision or become evidence in a plan.
    """

    def subject(row):
        n = row["sources"][0]["note"]
        participants = tuple(
            sorted((s["side"], s["author"], s["publisher"]) for s in row["sources"])
        )
        return (row["company"], n["task"], n["subject"], participants)

    # Decide in time order. A later confirmation cannot explain an earlier decision.
    def when(row):
        if row["state"] == "confirmed":
            return row["history"][0]["at"]
        return max(s["issued"] for s in row["sources"])

    latest = {}
    hints = {}
    for row in sorted(
        (r for r in records if r["state"] in ("confirmed", "open", "owned", "review")),
        key=when,
    ):
        key = subject(row)
        if row["state"] == "confirmed":
            latest[key] = row
        elif key in latest:
            old = latest[key]
            if old["sources"][0]["note"]["shared"] != row["sources"][0]["note"][
                "shared"
            ] and when(old) < when(row):
                hints[row["id"]] = old["id"]
    return hints
