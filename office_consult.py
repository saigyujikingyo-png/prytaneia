"""One shared question for concurrent submissions, with private replies.

No new authority. Every item is reconstructed from the controlled library.
Only the reviewer can compare the originals. A request deliberately shares one
question with each submitter. Each sees just that question and their own answer.
No question, answer or suggestion can advance review or decide a publication.
"""

from central import Rejected, ident
from office_files import fail
from office_library import (
    COMPANIES,
    _document,
    _receipt,
    _state,
    digest,
    exact,
    plain,
    project_role,
    team,
)
from office_storage import DIGEST

# Restrict discovery to actual submissions. Neither a personal copy nor some
# other workflow's unfiled draft counts, even with an identically named file.
PENDING = """
    SELECT v.id, v.author, v.doc, v.rowid AS seq
    FROM versions v JOIN docs d ON d.id=v.doc
    JOIN receipts r ON r.actor=v.author AND r.op='shelf.origin' AND r.nonce=v.id
    WHERE v.kind='draft' AND v.parent IS d.head
      AND NOT EXISTS (SELECT 1 FROM changes c WHERE c.kind='shelf-return' AND c.target=v.id)
      AND NOT EXISTS (SELECT 1 FROM receipts s WHERE s.actor='@library'
                        AND s.op='shelf.superseded' AND s.nonce=v.id)
"""


def _scope(a, actor, d, role):
    state = a.staff.state(actor)
    if not state or not state["active"] or project_role(a, actor, d["project"]) != role:
        fail()
    a.need(
        actor,
        d["id"],
        "discover",
        "read",
        "history",
        "publish" if role == "reviewer" else "edit",
    )
    return [actor, state["revision"], a._route_epoch(actor, team(d["project"], role))]


def _brief(info):
    return {
        k: info[k]
        for k in ("doc", "version", "author", "name", "status", "created", "digest")
    }


def _case(a, actor, d):
    """Only called after the reviewer's document access was checked."""
    audience = [_scope(a, actor, d, "reviewer")]
    rows = []
    for r in a.db.execute(PENDING + " AND v.doc=? ORDER BY v.rowid", (d["id"],)):
        try:
            v = a.version(actor, d["id"], r["id"])
            info = _state(a, actor, d, v, "reviewer")
            if info["status"] not in ("pending", "reviewed") or not info["actions"]:
                continue
            owner = _scope(a, r["author"], d, "editor")
            a.version(r["author"], d["id"], r["id"])
        except Rejected as e:
            if e.status in (403, 404):
                continue
            raise
        rows.append(info)
        audience.append(owner)
    if len({r["author"] for r in rows}) < 2:
        return
    key = digest(
        [
            "consult/1",
            d["project"],
            d["id"],
            d["head"],
            d["epoch"],
            audience,
            [[r["version"], r["digest"]] for r in rows],
        ]
    )
    question = _receipt(a, actor, "shelf.question", key)
    for r in rows:
        r["answer"] = (
            _receipt(a, r["author"], "shelf.answer", key) if question else None
        )
    return dict(
        key=key,
        doc=d["id"],
        title=d["title"],
        company=d["project"],
        base=d["head"],
        reviewer=actor,
        question=question,
        entries=rows,
    )


def _check(a, actor, doc):
    d, role = _document(a, actor, doc)
    if role != "reviewer":
        fail()
    return _case(a, actor, d)


def _request(a, actor, doc, version):
    """Re-derive the exact audience. No receipt or number of peers in a reply."""
    d, role = _document(a, actor, doc)
    if role != "editor":
        fail()
    _scope(a, actor, d, role)
    v = a.version(actor, doc, version)
    if v["author"] != actor or v["kind"] != "draft":
        fail()
    row = a.one(
        "SELECT actor FROM changes WHERE kind='shelf-question' AND target=? ORDER BY id DESC LIMIT 1",
        (version,),
    )
    if not row:
        fail()
    case = _check(a, row[0], doc)
    if not case or not case["question"]:
        fail()
    own = next(
        (
            r
            for r in case["entries"]
            if r["author"] == actor and r["version"] == version
        ),
        None,
    )
    if own is None:
        fail()
    return dict(
        key=case["key"],
        doc=doc,
        title=case["title"],
        company=case["company"],
        reviewer=case["reviewer"],
        question=case["question"],
        entries=[own],
    )


def _summary(case, reviewer):
    rows = case["entries"]
    response = sum(bool(r.get("answer")) for r in rows)
    if reviewer:
        state = (
            "compare"
            if not case["question"]
            else ("ready" if response == len(rows) else "waiting")
        )
    else:
        state = "answered" if response else "ask"
    result = {
        k: case[k] for k in ("key", "doc", "title", "company", "reviewer", "question")
    }
    result.update(
        state=state, count=len(rows), answered=response, version=rows[0]["version"]
    )
    return result


def _review_cases(a, actor, project):
    query = (
        "SELECT doc FROM ("
        + PENDING
        + """
      AND d.project=?) GROUP BY doc HAVING count(DISTINCT author)>1 ORDER BY max(seq) DESC"""
    )
    for r in a.db.execute(query, (project,)):
        try:
            case = _check(a, actor, r["doc"])
        except Rejected as e:
            if e.status in (403, 404):
                continue
            raise
        if case:
            yield case


def _requests(a, actor, project):
    query = (
        PENDING
        + """ AND v.author=? AND d.project=?
       AND EXISTS (SELECT 1 FROM changes q WHERE q.target=v.id AND q.kind='shelf-question')
       ORDER BY v.rowid DESC"""
    )
    for r in a.db.execute(query, (actor, project)):
        try:
            yield _request(a, actor, r["doc"], r["id"])
        except Rejected as e:
            if e.status not in (403, 404):
                raise


def consultations(a, actor):
    """Lightweight discovery, including unattended shifts. No file access."""
    items = []
    for project in COMPANIES:
        try:
            role = project_role(a, actor, project)
        except Rejected:
            continue
        if role == "reviewer":
            items.extend(_summary(c, True) for c in _review_cases(a, actor, project))
        elif role == "editor":
            items.extend(_summary(c, False) for c in _requests(a, actor, project))
    return sorted(items, key=lambda i: i["state"] in ("waiting", "answered"))


def _resolve(a, actor, data):
    key = data["key"]
    if type(key) is not str or not DIGEST.fullmatch(key):
        fail(400)
    doc, version = ident(data["doc"]), ident(data["version"])
    d, role = _document(a, actor, doc)
    if role == "reviewer":
        c = _case(a, actor, d)
    elif role == "editor":
        c = _request(a, actor, doc, version)
    else:
        fail()
    if not c or key != c["key"] or c["entries"][0]["version"] != version:
        fail(409, "Refresh the submissions")
    return c, role


def _sources(a, actor, case):
    """Only a live reviewer's three small, common-format originals are eligible."""
    from office_copies import TEXT
    from office_differences import MAX_TEXT
    from office_library import _meta

    rows = case["entries"]
    if (
        not case["base"]
        or len(rows) != 2
        or any(r["category"] == "public" for r in rows)
    ):
        return ()
    versions = [case["base"]] + [r["version"] for r in rows]
    result = []
    for v in versions:
        r = a.version(actor, case["doc"], v)
        name = _meta(a, actor, r)["name"]
        if r["bytes"] > MAX_TEXT or not name.lower().endswith(TEXT):
            return ()
        result.append((name, r["blob"], r["bytes"]))
    return tuple(result)


def _inspect(a, sources):
    from office_copies import _text
    from office_differences import differences

    return differences([r[0] for r in sources], [_text(a, *r) for r in sources])


def classify(a, actor, question):
    """Unattended preparation. Keep only a disposition, never compared values.

    Rights are checked on both sides of local I/O. Calling this never creates a
    consultation, accepts a proposal, sends a message or confers access.
    """
    with a.cv:
        case, role = _resolve(a, actor, question)
        if role != "reviewer":
            fail()
        sources = _sources(a, actor, case)
    from office_fixed import revision

    # The always-on reader uses the same compiled rules as the optional
    # model lab. A clipped comparison cannot imply absence of a dispute.
    focus = revision(case["key"], _inspect(a, sources)).deterministic()
    finding = {"conflict": "overlap", "unknown": "manual", "no_overlap": "distinct"}[
        focus["result"]
    ]
    with a.cv:
        case, role = _resolve(a, actor, question)
        if role != "reviewer" or sources != _sources(a, actor, case):
            fail(409)
        return finding


def view(a, actor, data):
    exact(data, "op", "key", "doc", "version")
    case, role = _resolve(a, actor, data)
    reviewer = role == "reviewer"
    result = _summary(case, reviewer)
    result["entries"] = [dict(_brief(r), answer=r["answer"]) for r in case["entries"]]
    if reviewer:
        result.update(
            base=case["base"], differences=_inspect(a, _sources(a, actor, case))
        )
    return result


def proposal(a, actor, intent):
    exact(intent, "kind", "key", "doc", "version", "reason")
    case, role = _resolve(a, actor, intent)
    reviewer = role == "reviewer"
    if reviewer != (intent["kind"] == "consult"):
        fail()
    if (reviewer and case["question"]) or (
        not reviewer and case["entries"][0]["answer"]
    ):
        fail(409, "Request already answered")
    message = plain(intent["reason"], 280)
    rows = [dict(r, answer=None) for r in case["entries"]]
    return (
        dict(
            company=case["company"],
            category=rows[0]["category"],
            entries=rows,
            reason=message,
            consultation=_summary(case, reviewer),
        ),
        [case["key"]],
        [],
    )


def save(a, actor, plan):
    c = plan["consultation"]
    asking = plan["kind"] == "consult"
    kind = "question" if asking else "answer"
    note = dict(text=plan["reason"], at=a.now())
    a.remember(actor, "shelf." + kind, c["key"], note["text"], lambda: note)
    for r in plan["entries"]:
        event = a.event("shelf-" + kind, r["version"], actor)
        if asking:
            d, _ = _document(a, actor, r["doc"])
            link = dict(
                doc=r["doc"],
                version=r["version"],
                key=c["key"],
                audience=_audience(a, d, actor, r["author"]),
            )
            a.remember(actor, "shelf.exchange", str(event), link, lambda: link)
    return dict(version=c["version"], case=c["key"])


def impact(a, actor, d):
    """Bind review/publish to the siblings and replies that were actually previewed."""
    try:
        case = _case(a, actor, d)
    except Rejected as e:
        if e.status in (403, 404):
            return
        raise
    if not case:
        return
    return dict(
        summary=_summary(case, True),
        replies=[dict(_brief(r), answer=r["answer"]) for r in case["entries"]],
    )


def _audience(a, d, reviewer, author):
    return digest(
        [
            "consult.history/1",
            d["id"],
            d["epoch"],
            _scope(a, reviewer, d, "reviewer"),
            _scope(a, author, d, "editor"),
        ]
    )


def _read_exchange(a, actor, d, draft, event, reviewer):
    """A publication's readers do not inherit its internal conversation."""
    if actor not in (reviewer, draft["author"]):
        return
    link = _receipt(a, reviewer, "shelf.exchange", str(event))
    if not link or (link["version"], link["doc"]) != (draft["id"], d["id"]):
        return
    try:
        a.version(actor, d["id"], draft["id"])
        current = _audience(a, d, reviewer, draft["author"])
    except Rejected as e:
        if e.status in (403, 404):
            return
        raise
    if current != link["audience"]:
        return
    question = _receipt(a, reviewer, "shelf.question", link["key"])
    if question:
        return dict(
            reviewer=reviewer,
            question=question,
            answer=_receipt(a, draft["author"], "shelf.answer", link["key"]),
        )


def exchanges(a, actor, d, v):
    """Show discussion history only on that exact draft or its published edition."""
    if v["kind"] not in ("draft", "published"):
        return []
    version = v["id"] if v["kind"] == "draft" else v["source"]
    draft = a.one(
        "SELECT id,author FROM versions WHERE id=? AND kind='draft' AND doc=?",
        (version, d["id"]),
    )
    if not draft:
        return []
    notes = []
    for event, reviewer in a.db.execute(
        "SELECT id,actor FROM changes WHERE kind='shelf-question' AND target=? ORDER BY id DESC",
        (version,),
    ):
        note = _read_exchange(a, actor, d, draft, event, reviewer)
        if note:
            notes.append(note)
            if len(notes) >= 8:
                break
    return notes


def outcomes(a, actor, active):
    """Closure is supported by a version disposition, never by an answer count."""
    seen = set()
    recent = []
    for r in a.db.execute(
        """SELECT v.id,v.author,v.doc,c.id AS event,c.actor FROM changes c
           JOIN versions v ON v.id=c.target AND v.kind='draft'
           WHERE c.kind='shelf-question' AND (v.author=? OR c.actor=?)
           ORDER BY c.id DESC""",
        (actor, actor),
    ):
        if r["id"] in seen or r["doc"] in active:
            continue
        seen.add(r["id"])
        try:
            d, role = _document(a, actor, r["doc"])
            if not _read_exchange(a, actor, d, r, r["event"], r["actor"]):
                continue
            draft = a.version(actor, d["id"], r["id"])
            item = _state(a, actor, d, draft, role)
        except Rejected as e:
            if e.status in (403, 404):
                continue
            raise
        if item["status"] not in ("issued", "stale", "returned", "superseded"):
            continue
        recent.append(dict(_brief(item), title=d["title"], company=d["project"]))
        if len(recent) >= 6:
            break
    return recent
