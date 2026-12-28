"""Human curation of Desk collections. No model requests or automatic publication.

Only explicit shelf.collect creates a team draft. Rehearsal accepts host paths
from a local operator, never an employee request.
"""

import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from central import Rejected, encode, integer
from office_archive import _path
from office_collection_review_schema import check, cut_pin, pin
from office_desk import _id
from office_files import fail, key
from office_library import exact, plain, project_role, team
from office_storage import DIGEST, backup, restore


GAP = "尚无已核准依据"
CATEGORIES = ("spec", "quality", "process", "template", "reference")
PAGE = 40


def _custodian(a, actor, project):
    from office_collection import custodian

    return custodian(a, actor, project)


def _role(a, actor, project, role):
    # The synthetic projects have one editor outside the custodian team.
    state = a.staff.state(actor)
    if (
        not state or not state["active"] or project_role(a, actor, project) != role
        or a._in_team(actor, team(project, "custodian"))
    ):
        fail(403)
    return pin(actor, project, role, state["revision"], a._route_epoch(actor, team(project, role)))


def _owner(a, actor, project):
    # The synthetic provisioning has a single non-custodian editor in each
    # company. An ambiguous assignment must not share pending differences.
    audience = _role(a, actor, project, "editor")
    owners = a.one(
        """SELECT count(*) FROM team_members t JOIN staff s ON s.person=t.person
           WHERE s.active=1 AND t.team=? AND NOT EXISTS(
             SELECT 1 FROM team_members c WHERE c.person=t.person AND c.team=?)""",
        (team(project, "editor"), team(project, "custodian")),
    )[0]
    if owners != 1:
        fail(403)
    return audience


def _same(actual, expected):
    if actual != expected:
        fail(409, "Review changed. Refresh the exact selection.")


def _cut(a, cut):
    r = a.one("SELECT * FROM collection_cuts WHERE id=?", (_id(cut),))
    if not r:
        fail()
    return r


def _plan(a, project):
    old = a.one(
        "SELECT state FROM archive_batches WHERE project=? AND state<>'abandoned'", (project,)
    )
    if old and old[0] == "receiving":
        fail(409, "Resolve the existing first delivery before taking a snapshot")
    initial = a.one("SELECT 1 FROM collection_cuts WHERE project=?", (project,))
    mode = "increment" if initial or old else "initial"
    rows = []
    for r in a.db.execute(
        """SELECT i.batch,i.position,i.state,i.receipt,i.path,i.blob,i.size,b.pin
           FROM collection_batches b JOIN collection_items i ON i.batch=b.id
           WHERE b.project=? AND i.state<>'filed' AND NOT EXISTS(
             SELECT 1 FROM collection_sources s WHERE s.batch=i.batch AND s.position=i.position
             AND (s.state=i.state OR s.state<>'missing'))
           ORDER BY b.opened,i.position""", (project,)
    ):
        rows.append((len(rows), *r[:4], _path(r["path"])[1], *r[5:]))
    return dict(project=project, mode=mode, total=len(rows),
                counts=dict(Counter(r[3] for r in rows)), pin=cut_pin(project, mode, rows)), rows


def _freeze(a, actor, project, expected):
    plan, rows = _plan(a, project)
    _same(plan["pin"], expected)
    if not rows:
        fail(409, "No new sources")
    cut = key()
    event = a.event("intake-review-freeze", cut + "/" + expected, actor)
    a.db.execute(
        "INSERT INTO collection_cuts VALUES(?,?,?,?,?,?)",
        (cut, project, plan["mode"], expected, len(rows), event),
    )
    a.db.executemany(
        "INSERT INTO collection_sources VALUES(?,?,?,?,?,?,?,?,?)",
        ((cut, *r[:-1]) for r in rows),
    )
    return dict(plan, cut=cut, frozen=event)


def _page(rows, field="seq"):
    page = list(rows)
    return dict(entries=page[:PAGE], next=page[PAGE][field] if len(page) > PAGE else None)


def _snapshot(a, cut, cursor):
    from office_applicability import applies

    rows = a.db.execute(
        """SELECT s.seq,s.batch,s.position,s.state,s.receipt,s.blob AS digest,s.size,
           i.state AS currentState,i.path,b.owner,b.purpose,b.current,b.note AS intake_note,i.correction IS NOT NULL AS correction,
           (SELECT count(*) FROM collection_sources x WHERE x.cut=s.cut
              AND x.blob=s.blob AND x.state='received') AS copies,
           EXISTS(SELECT 1 FROM collection_sources x WHERE x.cut=s.cut AND x.stem=s.stem
              AND x.blob<>s.blob AND x.state='received') AS conflict,
           t.kind AS step,t.pin AS last
           FROM collection_sources s JOIN collection_batches b ON b.id=s.batch
           JOIN collection_items i ON i.batch=s.batch AND i.position=s.position
           LEFT JOIN collection_steps t ON t.event=(
             SELECT max(event) FROM collection_steps x WHERE x.cut=s.cut
             AND x.batch=s.batch AND x.position=s.position)
           WHERE s.cut=? AND s.seq>=? ORDER BY s.seq LIMIT ?""",
        (cut, integer(cursor), PAGE + 1),
    )
    def tagged(row):
        item = dict(row)
        item["applies"] = applies(item.pop("intake_note"))
        return item

    return _page(tagged(r) for r in rows)


def _source(a, cut, seq):
    r = a.one(
        """SELECT s.*,b.project,b.owner,b.purpose,i.path,i.name,i.received,
                  i.state AS currentState,i.receipt AS liveReceipt
           FROM collection_sources s JOIN collection_batches b ON b.id=s.batch
           JOIN collection_items i ON i.batch=s.batch AND i.position=s.position
           WHERE s.cut=? AND s.seq=?""", (cut, integer(seq))
    )
    if not r or r["state"] != "received" or r["currentState"] != "received":
        fail(409, "Source not eligible for review")
    _same(r["receipt"], r["liveReceipt"])
    return r


def _last(a, row):
    return a.one(
        """SELECT * FROM collection_steps WHERE cut=? AND batch=? AND position=?
           ORDER BY event DESC LIMIT 1""", (row["cut"], row["batch"], row["position"])
    )


def _step(a, step_pin, *allowed):
    if type(step_pin) is not str or not DIGEST.fullmatch(step_pin):
        fail(400)
    row = a.one("SELECT * FROM collection_steps WHERE pin=?", (step_pin,))
    if not row or row["kind"] not in allowed:
        fail(409)
    return row


def _record(a, actor, audience, row, previous, kind, payload, doc=None, version=None):
    source = row["cut"], row["batch"], row["position"]
    event = a.event("intake-review-" + kind, "%s/%s/%s" % source, actor)
    fingerprint = pin(event, *source, kind, actor, audience, previous, payload, doc, version)
    a.db.execute(
        "INSERT INTO collection_steps VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (event, *source, kind, actor, audience, previous, encode(payload), fingerprint, doc, version),
    )
    return dict(step=kind, pin=fingerprint, event=event)


def _hint(raw, evidence):
    if raw is None:
        return None
    exact(raw, "location", "category", "title", "version", "conflict", "question")
    if raw["category"] not in CATEGORIES or plain(raw["location"]) not in evidence["locations"]:
        fail(400)
    return {k: plain(v, 120 if k == "title" else 280) if v != "" else ""
            for k, v in raw.items()}


def _clean(a, actor, msg, project, audience):
    from office_collection import original
    from office_collection_evidence import inspect, parser_version, POLICY_VERSION

    def ready():
        row = _source(a, msg["cut"], msg["seq"])
        last = _last(a, row)
        _same(last["pin"] if last else None, msg["previous"])
        _same(row["project"], project)
        _, _, obj = original(a, actor, row["batch"], row["position"])
        _same((obj.digest, obj.size), (row["blob"], row["size"]))
        return row

    with a.cv:
        row = ready()
        # Authorization, parser and format all participate in reuse. Neither a
        # withdrawn reference nor another sender's hint is a reusable input.
        prior = a.one(
            """SELECT x.payload FROM collection_sources s
               JOIN collection_steps x USING(cut,batch,position)
               JOIN collection_items i USING(batch,position)
               WHERE s.blob=? AND x.kind='clean' AND x.actor=? AND x.audience=?
                 AND i.state IN ('received','filed') AND i.correction IS NULL
                 AND NOT EXISTS(SELECT 1 FROM collection_steps f WHERE f.cut=s.cut
                    AND f.batch=s.batch AND f.position=s.position AND f.event>x.event
                    AND f.kind IN ('clean','discard'))
               ORDER BY x.event DESC LIMIT 1""", (row["blob"], actor, audience)
        )
        evidence = json.loads(prior[0]) if prior else {}
    expected = dict(project=project, digest=row["blob"], size=row["size"],
                    parser=parser_version(a), policy=POLICY_VERSION,
                    format=Path(row["name"]).suffix.lower())
    store = a.collection_store(project)
    with store.verified(row["blob"], row["size"]) as blocks:
        if any(evidence.get(k) != v for k, v in expected.items()):
            evidence = inspect(a, project, row["name"], row["blob"], row["size"], blocks)
        _same({k: evidence.get(k) for k in expected}, expected)
    evidence["hint"] = _hint(msg["hint"], evidence)
    with a.tx():
        _same(_custodian(a, actor, project), audience)
        _same(evidence["parser"], parser_version(a))
        return a.remember(
            actor, msg["op"], msg["nonce"], msg,
            lambda: _record(a, actor, audience, ready(), msg["previous"], "clean", evidence),
        )


def _evidence(a, step, project):
    from office_collection_evidence import parser_version, POLICY_VERSION

    evidence = json.loads(step["payload"])
    _same((evidence["project"], evidence["parser"], evidence["policy"]),
          (project, parser_version(a), POLICY_VERSION))
    if evidence["quarantined"]:
        fail(409, "Isolated source requires a new safety review")
    return evidence


def _candidate(a, cut, seq):
    row = _source(a, cut, seq)
    step = _last(a, row)
    if not step or step["kind"] == "discard":
        fail(409)
    check_role = _owner if step["kind"] in ("confirm", "reject", "answer") else _custodian
    _same(check_role(a, step["actor"], row["project"]), step["audience"])
    payload = json.loads(step["payload"])
    if step["kind"] == "resolve" and payload["answer"] == "refer":
        _question(a, cut, payload["options"][0]["seq"], step)
    return dict(step=step["kind"], pin=step["pin"], event=step["event"], evidence=payload)


def _compare(a, cut, seq, other):
    from office_collection_evidence import compare

    left, right = _candidate(a, cut, seq), _candidate(a, cut, other)
    if seq == other or left["step"] != "clean" or right["step"] != "clean":
        fail(409)
    return dict(left=left["pin"], right=right["pin"],
                comparison=compare(left["evidence"], right["evidence"]))


def _resolve(a, actor, audience, msg):
    # No answer by itself can become a team draft. Refer a specific question,
    # with only its relevant differences, to the current scope owner.
    selection, answer = msg["selection"], msg["answer"]
    if type(selection) is not list or not 1 <= len(selection) <= 32:
        fail(400)
    if answer not in ("obsolete", "unclear", "refer"):
        fail(400)
    reason = plain(msg["reason"], 280)
    picks = []
    for item in selection:
        exact(item, "seq", "previous")
        row = _source(a, msg["cut"], item["seq"])
        current = _last(a, row)
        if not current or any(p[0]["seq"] == row["seq"] for p in picks):
            fail(409)
        _same(current["pin"], item["previous"])
        picks.append((row, current))
    body = dict(answer=answer, reason=reason)
    if answer == "refer":
        if len(picks) > 2:
            fail(400)
        evidence = []
        options = []
        for row, current in picks:
            if current["kind"] != "clean" or current["audience"] != audience:
                fail(409)
            report = _evidence(a, current, row["project"])
            evidence.append(report)
            options.append(dict(seq=row["seq"], digest=report["digest"], scope=report["scope"],
                                status=report["status"], effective=report["effective"]))
        body.update(question=pin(msg), options=options)
        if len(picks) == 2:
            from office_collection_evidence import compare

            if options[0]["digest"] == options[1]["digest"]:
                fail(409, "Identical originals are not competing versions")
            body["differences"] = compare(*evidence)
            if len(encode(body["differences"]).encode()) > 16000:
                fail(413, "Narrow the question")
    return dict(entries=[
        _record(a, actor, audience, row, step["pin"], "resolve", body)
        for row, step in picks
    ])


def _question(a, cut, seq, step):
    body = json.loads(step["payload"])
    if (step["kind"] != "resolve" or body["answer"] != "refer"
            or body["options"][0]["seq"] != seq):
        fail(409)
    group = []
    for opt in body["options"]:
        row = _source(a, cut, opt["seq"])
        active = _last(a, row)
        if not active or active["kind"] != "resolve":
            fail(409)
        _same(json.loads(active["payload"]).get("question"), body["question"])
        _same(_custodian(a, active["actor"], row["project"]), active["audience"])
        group.append((row, active))
    return group


def _answer(a, actor, audience, msg):
    cut, seq, answer = msg["cut"], msg["seq"], msg["answer"]
    current = _last(a, _source(a, cut, seq))
    if current is None:
        fail(409)
    _same(current["pin"], msg["previous"])
    group = _question(a, cut, seq, current)
    if answer not in ("choose", "customer", "obsolete", "unclear"):
        fail(400)
    options = msg["selected"]
    required = {"choose": 1, "customer": len(group)}.get(answer, 0)
    if type(options) is not list or len(options) != required:
        fail(400)
    allowed = {r["seq"] for r, _ in group}
    choices = {}
    for option in options:
        exact(option, "seq", "customer")
        index = integer(option["seq"])
        if index not in allowed or index in choices:
            fail(400)
        customer = plain(option["customer"]) if answer == "customer" else ""
        if answer != "customer" and option["customer"] != "":
            fail(400)
        if customer and customer in choices.values():
            fail(409)
        choices[index] = customer
    entries = []
    for row, active in group:
        index = row["seq"]
        body = dict(answer=answer, selected=index in choices, customer=choices.get(index),
                    reason=plain(msg["reason"], 280))
        entries.append(_record(a, actor, audience, row, active["pin"], "answer", body))
    return dict(entries=entries)


def _selected(a, current, project):
    if current["kind"] == "clean":
        return current, None
    if current["kind"] != "answer":
        fail(409)
    _same(_owner(a, current["actor"], project), current["audience"])
    answer = json.loads(current["payload"])
    if not answer["selected"]:
        fail(409)
    question = _step(a, current["previous"], "resolve")
    return _step(a, question["previous"], "clean"), answer


def _today(a):
    return datetime.fromtimestamp(a.now(), timezone.utc).date().isoformat()


def _organize(a, actor, row, current, msg):
    current, selection = _selected(a, current, row["project"])
    if actor != current["actor"]:
        fail(409)
    _same(_custodian(a, actor, row["project"]), current["audience"])
    evidence = _evidence(a, current, row["project"])
    location = plain(msg["location"])
    if location not in evidence["locations"] or not evidence["locations"][location].strip():
        fail(409)
    if evidence["status"] in ("historical", "draft"):
        fail(409, "Obsolete or unapproved source")
    title = plain(msg["title"])
    if msg["category"] not in CATEGORIES or msg["answer"] not in ("choose", "customer"):
        fail(400)
    if evidence["hint"]:
        if msg["decision"] not in ("reject", "adopt"):
            fail(400)
        if msg["decision"] == "adopt":
            for k in ("category", "title", "location"):
                _same(msg[k], evidence["hint"][k])
    elif msg["decision"] != "none":
        fail(400)
    try:
        _same(date.fromisoformat(plain(msg["effective"], 10)).isoformat(), msg["effective"])
    except ValueError:
        fail(400)
    doc, parent = msg["doc"], msg["parent"]
    if doc is not None:
        from office_library import _document

        prior, _ = _document(a, actor, _id(doc))
        a.need(actor, doc, "edit")
        _same((prior["project"], prior["head"], prior["title"]), (row["project"], parent, title))
    elif parent is not None:
        fail(400)
    scope = msg["scope"]
    exact(scope, "product", "customer", "region", "purpose")
    scope = {k: plain(v) if v != "" else "" for k, v in scope.items()}
    if not scope["purpose"] or (msg["answer"] == "customer" and not scope["customer"]):
        fail(400)
    if selection:
        _same(selection["answer"], msg["answer"])
        if selection["customer"]:
            _same(selection["customer"], scope["customer"])
    for field, value in evidence["scope"].items():
        if value:
            _same(value, scope[field])
    if evidence["effective"]:
        _same(evidence["effective"], msg["effective"])
    if evidence["expires"] and evidence["expires"] < _today(a):
        fail(409)
    return dict(
        title=title, category=msg["category"], location=location,
        excerpt=evidence["locations"][location][:280], decision=msg["decision"],
        expires=evidence["expires"],
        scope=scope, effective=msg["effective"], answer=msg["answer"],
        resolution=plain(msg["resolution"], 280), doc=doc, parent=parent,
        digest=row["blob"], size=row["size"], flags=evidence["flags"],
    )


def _decide(a, actor, audience, msg):
    row = _source(a, msg["cut"], msg["seq"])
    current = _last(a, row)
    if current is None:
        fail(409)
    _same(current["pin"], msg["previous"])
    if msg["op"] == "collection.organize":
        kind, body = "organize", _organize(a, actor, row, current, msg)
    elif msg["op"] == "collection.discard":
        kind, body = "discard", dict(reason=plain(msg["reason"], 280))
    else:
        if current["kind"] != "organize" or actor == current["actor"] or type(msg["approve"]) is not bool:
            fail(409)
        _same(_custodian(a, current["actor"], row["project"]), current["audience"])
        kind = "confirm" if msg["approve"] else "reject"
        body = dict(reason=plain(msg["reason"], 280))
    return _record(a, actor, audience, row, current["pin"], kind, body)


def _chain(a, confirmation, project):
    business = _step(a, confirmation, "confirm")
    author = _step(a, business["previous"], "organize")
    clean, _ = _selected(a, _step(a, author["previous"], "clean", "answer"), project)
    _same(_custodian(a, author["actor"], project), author["audience"])
    _same(_owner(a, business["actor"], project), business["audience"])
    _same((author["actor"], author["audience"]), (clean["actor"], clean["audience"]))
    _evidence(a, clean, project)
    return business, author, json.loads(author["payload"])


def prepare(a, actor, project, category, entry):
    """Resolve a confirmed original under the normal library preview/commit lock."""
    from office_collection import original

    exact(entry["source"], "collection")
    confirmation = entry["source"]["collection"]
    business, author, fields = _chain(a, confirmation, project)
    if actor != author["actor"] or category not in CATEGORIES:
        fail(403)
    _same(fields["category"], category)
    for k in ("title", "doc", "parent"):
        _same(fields[k], entry[k])
    _same(_last(a, business)["pin"], confirmation)
    batch, item, obj = original(a, actor, business["batch"], business["position"])
    _same(batch["project"], project)
    _same((fields["digest"], fields["size"]), (obj.digest, obj.size))
    locator = dict(
        pin=confirmation, cut=business["cut"], batch=business["batch"], position=business["position"],
        scope=fields["scope"], effective=fields["effective"], location=fields["location"],
        confirmedBy=business["actor"], resolution=fields["resolution"], expires=fields["expires"],
    )
    return item["name"], obj, "collection", locator


@contextmanager
def staged(a, project, obj):
    """Transfer bounded checked blocks without holding the Office DB writer."""
    store = a.collection_store(project)
    with store.verified(obj.digest, obj.size) as blocks:
        class Reader:
            def read(self, limit):
                block = next(blocks, b"")
                if len(block) > limit:
                    fail(409)
                return block

        with a.store.stage(Reader()) as original:
            _same((original.digest, original.size), (obj.digest, obj.size))
            with a._link_staged(original):
                yield


def _filing(a, version):
    return a.one(
        """SELECT s.*,i.correction FROM collection_steps s
           JOIN collection_items i ON i.batch=s.batch AND i.position=s.position
           WHERE s.kind='file' AND s.version=? ORDER BY s.event LIMIT 1""", (version,)
    )


def _draft(a, version):
    row = a.one("SELECT kind,source FROM versions WHERE id=?", (version,))
    if not row:
        fail(409)
    return version if row["kind"] == "draft" else row["source"]


def match(a, locator, version, identical):
    if not version:
        return
    filing = _filing(a, _draft(a, version))
    if filing:
        prior = json.loads(filing["payload"])
        _same(prior["scope"], locator["scope"])
        if identical:
            _same(prior["effective"], locator["effective"])
    elif identical:
        # Never silently attach a new business scope to an unrelated title.
        fail(409, "Choose a distinct document for this scope")


def filed(a, actor, raw, doc, version):
    from office_collection import filed as mark

    loc = raw["locator"]
    mark(a, actor, loc["batch"], loc["position"], doc, version)
    _record(a, actor, _custodian(a, actor, _cut(a, loc["cut"])["project"]), loc,
            loc["pin"], "file", loc, doc, version)


def _active(a, project):
    return bool(a.one(
        """SELECT 1 FROM collection_baselines x JOIN collection_cuts c ON c.id=x.cut
           WHERE x.kind='activate' AND c.project=? AND c.mode='initial'
           UNION ALL SELECT 1 FROM archive_batches WHERE project=? AND state='sealed'
             AND NOT EXISTS(SELECT 1 FROM collection_cuts WHERE project=? AND mode='initial')""",
        (project, project, project),
    ))


def _authorized(a, project, draft, filing, epoch, *, reviewed):
    business, curator, fields = _chain(a, filing["previous"], project)
    if fields["expires"]:
        if fields["expires"] < _today(a):
            fail(409, "Expired business scope")
        deadline = datetime.fromisoformat(fields["expires"]).replace(tzinfo=timezone.utc)
        a._valid_until(deadline.timestamp() + 86400)
    if reviewed and fields["effective"] > _today(a):
        fail(409, "Business scope not effective")
    _same((filing["actor"], filing["audience"]), (curator["actor"], curator["audience"]))
    if filing["correction"] is not None:
        fail(409, "Resolve the correction before publication")
    a.need(curator["actor"], filing["doc"], "edit", "read")
    if reviewed:
        reviewer = a.one("SELECT * FROM collection_checks WHERE draft=?", (draft,))
        if not reviewer or reviewer["actor"] in (business["actor"], curator["actor"]):
            fail(403)
        _same(_role(a, reviewer["actor"], project, "reviewer"), reviewer["audience"])
        _same(reviewer["epoch"], epoch)
        a.need(reviewer["actor"], filing["doc"], "read", "publish")


def library_state(a, actor, doc, draft, role, info, locator):
    """The shelf commit gate re-evaluates this same projection in its transaction."""
    info.update(scope=locator["scope"], effective=locator["effective"], expires=locator["expires"])
    if role == "reader":
        return
    info.update(
        confirmedBy=locator["confirmedBy"], location=locator["location"],
        resolution=locator["resolution"],
    )
    if role == "editor" and a._in_team(actor, team(doc["project"], "custodian")):
        info["collection"] = {k: locator[k] for k in ("cut", "batch", "position")}
    if role != "reviewer" or not info["actions"]:
        return
    try:
        filing = _filing(a, draft)
        if not filing or filing["previous"] != locator["pin"]:
            fail(409)
        _role(a, actor, doc["project"], "reviewer")
        if info["status"] == "pending" and a.one(
            "SELECT 1 FROM collection_checks WHERE draft=?", (draft,)
        ):
            fail(409)
        _authorized(a, doc["project"], draft, filing, doc["epoch"], reviewed=info["status"] == "reviewed")
        if "publish" in info["actions"] and not _active(a, doc["project"]):
            info["actions"].remove("publish")
            info["awaitingBaseline"] = True
    except Rejected:
        info["actions"] = [verb for verb in info["actions"] if verb == "return"]
        info["blocked"] = True


def record_review(a, actor, doc, draft, event):
    d = a.one("SELECT project,epoch FROM docs WHERE id=?", (doc,))
    audience = _role(a, actor, d["project"], "reviewer")
    a.db.execute(
        "INSERT INTO collection_checks VALUES(?,?,?,?,?)",
        (draft, actor, audience, d["epoch"], event),
    )


def _inventory(db, cut):
    """Deterministic projection usable on the fenced restore without credentials."""
    rows = db.execute(
        """SELECT s.seq,s.batch,s.position,s.receipt,s.state AS frozen,s.blob,s.size,
                  i.path,i.state,i.correction,b.owner,t.kind,t.event,t.pin,t.doc,t.version,
                  t.actor,t.payload,d.title,d.head,v.parent,v.kind AS edition,
                  issued.id AS issuedVersion,issued.author AS issuedBy,issued.created AS issuedAt,
                  org.event AS organized, org.payload AS decision,
                  r.actor AS reviewer,r.reviewed,h.id AS official,h.created,h.author AS publisher,
                  k.event AS checked,p.actor AS confirmedBy,p.event AS confirmed,
                  EXISTS(SELECT 1 FROM changes WHERE kind='shelf-return' AND target=v.id) AS returned,
                  EXISTS(SELECT 1 FROM receipts WHERE actor='@library' AND op='shelf.superseded'
                      AND nonce=v.id) AS superseded
           FROM collection_sources s JOIN collection_items i ON i.batch=s.batch AND i.position=s.position
           JOIN collection_batches b ON b.id=s.batch
           LEFT JOIN collection_steps t ON t.event=(SELECT max(event) FROM collection_steps x
              WHERE x.cut=s.cut AND x.batch=s.batch AND x.position=s.position)
           LEFT JOIN collection_steps p ON p.pin=t.previous
           LEFT JOIN collection_steps org ON org.pin=p.previous AND org.kind='organize'
           LEFT JOIN docs d ON d.id=t.doc LEFT JOIN versions v ON v.id=t.version
           LEFT JOIN reviews r ON r.draft=CASE WHEN v.kind='draft' THEN v.id ELSE v.source END
           LEFT JOIN collection_checks k ON k.draft=r.draft
           LEFT JOIN versions h ON h.id=d.head AND (h.source=v.id OR v.id=h.id)
           LEFT JOIN versions issued ON issued.doc=d.id AND issued.kind='published'
             AND (issued.source=v.id OR issued.id=v.id)
           WHERE s.cut=? ORDER BY s.seq""", (cut,)
    )
    entries = []
    for r in rows:
        item = dict(seq=r["seq"], digest=r["blob"], size=r["size"], batch=r["batch"],
                    position=r["position"], path=r["path"], sender=r["owner"], receipt=r["receipt"],
                    step=r["event"], pin=r["pin"], basis=GAP)
        status = r["frozen"]
        if status == "received":
            status = r["kind"] or "pending"
            if r["state"] == "withdrawn":
                status = "withdrawn"
            elif status == "resolve":
                status = json.loads(r["payload"])["answer"]
            elif status == "answer":
                answer = json.loads(r["payload"])
                status = "selected" if answer["selected"] else (
                    "not_selected" if answer["answer"] == "choose" else answer["answer"]
                )
            elif status == "clean" and json.loads(r["payload"])["quarantined"]:
                status = "quarantined"
            elif status == "file":
                loc = json.loads(r["payload"])
                item.update(
                    title=r["title"], scope=loc["scope"], effective=loc["effective"],
                    expires=loc["expires"], organized=r["organized"],
                    handling=json.loads(r["decision"])["decision"],
                    issuedVersion=r["issuedVersion"], issuedBy=r["issuedBy"], issuedAt=r["issuedAt"],
                    location=loc["location"], curator=r["actor"], doc=r["doc"],
                    submission=r["version"], confirmedBy=r["confirmedBy"], confirmed=r["confirmed"],
                    reviewer=r["reviewer"], reviewed=r["reviewed"], reviewEvent=r["checked"],
                    version=r["official"], published=r["created"], publisher=r["publisher"],
                )
                if r["correction"] is not None:
                    status = "correction"
                elif r["official"]:
                    status = "official"
                    item["basis"] = r["official"]
                elif r["returned"]:
                    status = "returned"
                elif r["superseded"] or r["edition"] != "draft" or r["parent"] != r["head"]:
                    status = "history"
                else:
                    status = "reviewed" if r["reviewer"] and r["checked"] else "draft"
        entries.append(dict(item, state=status))
    return entries


def _qualified(a, cut, entries):
    project = cut["project"]
    for entry in entries:
        if entry["state"] == "official" and entry["expires"] and entry["expires"] < _today(a):
            entry.update(state="expired", basis=GAP)
        if entry["state"] == "reviewed":
            doc, draft = entry["doc"], entry["submission"]
            epoch = a.one("SELECT epoch FROM docs WHERE id=?", (doc,))[0]
            try:
                _authorized(a, project, draft, _filing(a, draft), epoch, reviewed=True)
            except Rejected:
                entry["state"] = "blocked"
    return entries


def _baseline(a, cut, cursor, *, curator):
    entries = _qualified(a, cut, _inventory(a.db, cut["id"]))
    decision = a.one(
        "SELECT * FROM collection_baselines WHERE cut=? ORDER BY event DESC LIMIT 1", (cut["id"],)
    )
    position = integer(cursor)
    result = dict(
        project=cut["project"], cut=cut["id"], mode=cut["mode"], frozen=cut["frozen"],
        paths=len(entries), unique=len({r["digest"] for r in entries if r["receipt"]}),
        counts=dict(Counter(r["state"] for r in entries)), pin=pin(entries),
        active=_active(a, cut["project"]),
        decision=decision["kind"] if decision else None,
        evidence=decision["pin"] if decision else None,
    )
    if decision:
        evidence = json.loads(decision["payload"])
        result.update(assessedPin=evidence["inventory"], backup=evidence["backup"],
                      checkpoint=evidence["checkpoint"])
        if decision["kind"] == "activate":
            result.update(activatedBy=decision["actor"], activatedAt=decision["event"])
            verified = a.one(
                "SELECT payload FROM collection_baselines WHERE pin=? AND cut=? AND kind='verify'",
                (evidence["verified"], cut["id"]),
            )
            # Preserve the exact pre-release selection even after a later
            # approved revision moves the live document head.
            frozen = json.loads(verified["payload"])["entries"]
            result["atActivation"] = [
                {k: row[k] for k in ("seq", "state", "submission", "reviewEvent") if k in row}
                for row in frozen[position:position + PAGE]
            ]
    page = entries[position:position + PAGE + 1]
    if not curator:
        # Scope owners see handed-off metadata, never submitters' paths.
        page = [{k: v for k, v in r.items() if k not in (
            "path", "sender", "batch", "position", "receipt", "digest", "pin", "size"
        )} for r in page]
    result.update(_page(page))
    return result


def _log_baseline(a, cut, actor, audience, kind, payload):
    event = a.event("intake-review-" + kind, cut, actor)
    mark = pin(event, cut, kind, actor, audience, payload)
    a.db.execute("INSERT INTO collection_baselines VALUES(?,?,?,?,?,?,?)",
                 (event, cut, kind, actor, audience, mark, encode(payload)))
    return dict(cut=cut, pin=mark, event=event, decision=kind, inventory=payload["inventory"])


def rehearse(a, actor, cut, backup_dir, restore_dir):
    """Trusted host operation. An isolated restore is never unfenced or started."""
    with a.cv:
        frozen = _cut(a, cut)
        project = frozen["project"]
        audience = _custodian(a, actor, project)
        if frozen["mode"] != "initial" or _active(a, project):
            fail(409)
    saved = backup(a, backup_dir)
    checkpoint = restore(backup_dir, restore_dir, saved)
    root = Path(restore_dir).absolute()
    if not (root / "RESTORE-FENCED").is_file():
        fail(409)
    replica = sqlite3.connect((root / "ledger.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        replica.row_factory = sqlite3.Row
        check(replica)
        recovered = _inventory(replica, cut)
    finally:
        replica.close()
    with a.tx():
        _same(_custodian(a, actor, project), audience)
        _same(recovered, _inventory(a.db, cut))
        if len(recovered) != frozen["total"] or _active(a, project):
            fail(409)
        eligible = _qualified(a, frozen, recovered)
        payload = dict(inventory=pin(eligible), backup=saved, checkpoint=checkpoint,
                       entries=eligible)
        return _log_baseline(a, cut, actor, audience, "verify", payload)


def _activate(a, actor, audience, cut, msg):
    if cut["mode"] != "initial" or _active(a, cut["project"]):
        fail(409)
    row = a.one(
        "SELECT * FROM collection_baselines WHERE cut=? ORDER BY event DESC LIMIT 1",
        (cut["id"],),
    )
    if not row or row["kind"] != "verify" or row["actor"] == actor:
        fail(409)
    _same(row["pin"], msg["evidence"])
    _same(row["audience"], _custodian(a, row["actor"], cut["project"]))
    saved = json.loads(row["payload"])
    current = _qualified(a, cut, _inventory(a.db, cut["id"]))
    _same(saved["inventory"], pin(current))
    _same(saved["inventory"], msg["pin"])
    return _log_baseline(a, cut["id"], actor, audience, "activate", dict(
        verified=row["pin"], backup=saved["backup"], checkpoint=saved["checkpoint"],
        inventory=saved["inventory"], reason=plain(msg["reason"], 280),
    ))


def _proposals(a, cut, cursor):
    rows = a.db.execute(
        """SELECT t.*,s.seq FROM collection_steps t JOIN collection_sources s
           ON t.cut=s.cut AND t.batch=s.batch AND t.position=s.position
           JOIN collection_items i ON t.batch=i.batch AND t.position=i.position
           WHERE t.cut=? AND s.seq>=? AND i.state='received' AND t.kind IN ('organize','resolve')
           AND NOT EXISTS(SELECT 1 FROM collection_steps child WHERE child.previous=t.pin)
           ORDER BY s.seq""", (cut["id"], integer(cursor)),
    )
    entries = []
    for row in rows:
        proposal = json.loads(row["payload"])
        try:
            if row["kind"] == "resolve":
                _question(a, cut["id"], row["seq"], row)
            _same(_custodian(a, row["actor"], cut["project"]), row["audience"])
        except Rejected:
            continue
        entries.append(dict(seq=row["seq"], pin=row["pin"], by=row["actor"], **proposal))
        if len(entries) > PAGE:
            break
    return _page(entries)


_FIELDS = {
    "collection.planCut": "project",
    "collection.freeze": "project pin nonce",
    "collection.cuts": "project cursor",
    "collection.snapshot": "cut cursor",
    "collection.proposals": "cut cursor",
    "collection.baseline": "cut cursor",
    "collection.candidate": "cut seq",
    "collection.compare": "cut seq other",
    "collection.clean": "cut seq previous hint nonce",
    "collection.organize": (
        "cut seq previous title category scope effective answer location decision resolution doc parent nonce"
    ),
    "collection.discard": "cut seq previous reason nonce",
    "collection.resolve": "cut selection answer reason nonce",
    "collection.confirm": "cut seq previous approve reason nonce",
    "collection.answer": "cut seq previous answer selected reason nonce",
    "collection.activate": "cut pin evidence reason nonce",
}


def handle(a, actor, msg):
    """Authenticated Team route. No filesystem or publication verbs."""
    op = msg.get("op") if type(msg) is dict else None
    if type(op) is not str or op not in _FIELDS:
        fail()
    exact(msg, "op", *_FIELDS[op].split())
    with a.cv:
        cut = _cut(a, msg["cut"]) if "cut" in msg else None
        project = cut["project"] if cut else msg["project"]
        curator = op not in ("collection.proposals", "collection.confirm", "collection.activate",
                             "collection.answer")
        if op in ("collection.baseline", "collection.cuts"):
            curator = type(project) is str and a._in_team(actor, team(project, "custodian"))
        role = _custodian if curator else _owner
        try:
            audience = role(a, actor, project)
        except Rejected:
            if cut:
                fail()
            raise
        if op == "collection.planCut":
            return _plan(a, project)[0]
        if op == "collection.cuts":
            rows = a.db.execute(
                """SELECT x.id AS cut,x.mode,x.pin,x.total,x.frozen,c.at FROM collection_cuts x
                   JOIN changes c ON c.id=x.frozen WHERE x.project=? AND x.frozen>=?
                   ORDER BY x.frozen LIMIT ?""",
                (project, integer(msg["cursor"]), PAGE + 1),
            )
            return _page((dict(r) for r in rows), "frozen")
        if op == "collection.snapshot":
            return _snapshot(a, cut["id"], msg["cursor"])
        if op == "collection.baseline":
            return _baseline(a, cut, msg["cursor"], curator=curator)
        if op == "collection.proposals":
            return _proposals(a, cut, msg["cursor"])
        if op == "collection.candidate":
            return _candidate(a, cut["id"], msg["seq"])
        if op == "collection.compare":
            return _compare(a, cut["id"], msg["seq"], msg["other"])
        nonce = _id(msg["nonce"])
        _, receipt = a._receipt(actor, op, nonce, msg)
        if receipt is not None:
            return receipt
    if op == "collection.clean":
        return _clean(a, actor, msg, project, audience)

    def save():
        if op == "collection.freeze":
            return _freeze(a, actor, project, msg["pin"])
        if op == "collection.activate":
            return _activate(a, actor, audience, cut, msg)
        if op == "collection.resolve":
            return _resolve(a, actor, audience, msg)
        if op == "collection.answer":
            return _answer(a, actor, audience, msg)
        return _decide(a, actor, audience, msg)

    with a.tx():
        _same(role(a, actor, project), audience)
        return a.remember(actor, op, nonce, msg, save)


def clean_batch(a, actor, cut, cursor=0):
    """Bounded host work unit. Restart safely at the previous cursor after a crash."""
    from office_collection_evidence import parser_version, POLICY_VERSION

    snapshot = handle(a, actor, dict(op="collection.snapshot", cut=cut, cursor=cursor))
    processed = []
    for row in snapshot["entries"]:
        if row["state"] != "received" or row["currentState"] != "received":
            continue
        with a.cv:
            project = _cut(a, cut)["project"]
            audience = _custodian(a, actor, project)
            source = _source(a, cut, row["seq"])
            step = _last(a, source)
            previous = step["pin"] if step else None
            if previous != row["last"]:
                fail(409)
            if step:
                if step["kind"] != "clean":
                    continue
                body = json.loads(step["payload"])
                if (step["audience"], body["parser"], body["policy"]) == (
                    audience, parser_version(a), POLICY_VERSION
                ):
                    continue
            identity = pin(cut, row["seq"], row["digest"], audience, previous, parser_version(a),
                           POLICY_VERSION)
        result = handle(a, actor, dict(op="collection.clean", cut=cut, seq=row["seq"],
                                      previous=previous, hint=None, nonce=identity[:32]))
        processed.append(dict(seq=row["seq"], pin=result["pin"]))
    return dict(entries=processed, next=snapshot["next"])


def groups(a, actor, cut, *, as_of=None):
    """Curator-only local report. Only active unfiled candidates participate."""
    from office_collection_evidence import group, parser_version, POLICY_VERSION

    def selection():
        return a.db.execute(
            """SELECT s.seq,t.event,t.payload,t.audience FROM collection_sources s
               JOIN collection_items i USING(batch,position)
               JOIN collection_steps t USING(cut,batch,position)
               WHERE s.cut=? AND t.kind='clean' AND i.state='received'
               AND NOT EXISTS(SELECT 1 FROM collection_steps x WHERE x.previous=t.pin)
               ORDER BY s.seq""", (cut,)
        )

    with a.cv:
        project = _cut(a, cut)["project"]
        audience = _custodian(a, actor, project)
        records, events = [], []
        for r in selection():
            evidence = json.loads(r["payload"])
            _same((r["audience"], evidence["parser"], evidence["policy"]),
                  (audience, parser_version(a), POLICY_VERSION))
            events.append(r["event"])
            records.append((str(r["seq"]), evidence))
    report = group(records, as_of=as_of or _today(a))
    with a.cv:
        _same(audience, _custodian(a, actor, project))
        _same(events, [r["event"] for r in selection()])
    return report
