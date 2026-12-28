"""Employee-selected originals and controlled review, on the existing Office Git ledger.

Only mounted by the opt-in team desktop. No model calls or outbound effects.
The project and group identifiers below are provisioned by the synthetic host.
"""

from base64 import b64encode, b64decode
from contextlib import ExitStack
import io
import json
import unicodedata

from central import encode, ident, Rejected
from office_desk import _extract, _id, LIMIT
from office_files import fail, scalar, sha
from office_intake import _basename
from office_storage import DIGEST, MAX_FILE, Attachment

COMPANIES = {"lib-jb": "JB", "lib-prk": "PRK"}
CATEGORIES = {
    "spec": "规格与技术资料",
    "quality": "质量与证书",
    "process": "工艺与规程",
    "template": "业务模板",
    "public": "官网公开资料",
    "reference": "其他依据",
    "delivery": "交付核对",
    "collaboration": "协作依据",
}
ACTIONS = (
    "crosscheck",
    "meeting",
    "routine",
    "consult",
    "respond",
    "personal",
    "end_edit",
    "deposit",
    "collect",
    "review",
    "publish",
    "return",
    "release",
    "withdraw",
)
TITLES = {
    "crosscheck": "核对关联事项",
    "meeting": "核对共同事项",
    "routine": "核对个人跟进",
    "consult": "请提交人分别核对",
    "respond": "回复复核人",
    "end_edit": "结束我的修改",
    "personal": "保存我的修改",
    "deposit": "移交给资料员",
    "collect": "提交团队草稿",
    "review": "复核这份草稿",
    "publish": "发布为内部正式版",
    "return": "退回修改",
    "release": "授权官网候选",
    "withdraw": "撤回官网授权",
}
ROLES = ("editor", "reviewer", "reader")
READ = ("discover", "read", "download", "history")
OPS = {
    "crosscheck": "shelf.crosscheck",
    "meeting": "shelf.meeting",
    "routine": "shelf.routine",
    "consult": "shelf.consult",
    "respond": "shelf.respond",
    "end_edit": "shelf.end-edit",
    "personal": "shelf.private",
    "archive": "archive.begin",
    "deposit": "shelf.deposit",
    "link": "shelf.link",
    "unlink": "shelf.unlink",
    "collect": "shelf.collect",
    "review": "review",
    "publish": "publish",
    "return": "shelf.return",
    "release": "shelf.release",
    "withdraw": "shelf.withdraw",
}


def exact(data, *keys):
    if type(data) is not dict or set(data) != set(keys):
        fail(400, "Unexpected fields")


def digest(obj):
    return sha(encode(obj).encode())


def plain(value, limit=120):
    scalar(value, limit)
    if any(unicodedata.category(c) in {"Cc", "Cs", "Cf", "Zl", "Zp"} for c in value):
        fail(400)
    return value.strip()


def canonical(title):
    return " ".join(unicodedata.normalize("NFKC", title).casefold().split())


def team(project, role):
    return project + "-" + role


def project_role(a, actor, project):
    if type(project) is not str or project not in COMPANIES:
        fail()
    # A connector can resolve a role while the resident reader is running.
    # Keep membership and all team checks on one committed view.
    with a.cv:
        a.member(actor, project)
        active = [r for r in ROLES if a._in_team(actor, team(project, r))]
        if len(active) != 1:
            fail()
        return active[0]


def _receipt(a, actor, op, nonce):
    row = a.one(
        "SELECT reply FROM receipts WHERE actor=? AND op=? AND nonce=?",
        (actor, op, nonce),
    )
    return json.loads(row[0]) if row else None


def _meta(a, actor, version):
    # Resolve only after version() or history() authorized this actor.
    if version["kind"] != "draft":
        source = a.one(
            "SELECT author,id FROM versions WHERE id=? AND doc=? AND kind='draft'",
            (version["source"], version["doc"]),
        )
    else:
        source = version
    if source is None:
        fail(409)
    entry = _receipt(a, source["author"], "shelf.origin", source["id"])
    if (
        not entry
        or entry["doc"] != version["doc"]
        or entry["digest"] != version["blob"]
    ):
        fail(409, "Missing original")
    return entry


def _document(a, actor, doc):
    a.need(actor, ident(doc), "discover", "read")
    if _receipt(a, "@library", "shelf.doc", doc) is None:
        fail()
    d = a.one("SELECT * FROM docs WHERE id=?", (doc,))
    return d, project_role(a, actor, d["project"])


def _rejection(a, version):
    row = a.one(
        "SELECT actor FROM changes WHERE target=? AND kind='shelf-return'", (version,)
    )
    return _receipt(a, row[0], "shelf.reason", version) if row else None


def _reviewer(a, doc, version, author):
    for row in a.db.execute(
        "SELECT actor FROM reviews WHERE draft=? ORDER BY rowid", (version,)
    ):
        who = row[0]
        if (
            who != author
            and a._in_team(who, team(doc["project"], "reviewer"))
            and a.allowed(who, doc["id"], "publish")
            and a.allowed(who, doc["id"], "read")
            and not a._in_team(who, team(doc["project"], "editor"))
        ):
            return who
    return None


def _state(a, actor, doc, v, role):
    entry = _meta(a, actor, v)
    source = v["id"] if v["kind"] == "draft" else v["source"]
    rejected = _rejection(a, source)
    reviewer = _reviewer(a, doc, source, entry["author"])
    if doc["head"] == v["id"]:
        status = "official"
    elif v["kind"] != "draft":
        status = "history"
    elif _receipt(a, "@library", "shelf.superseded", source):
        status = "superseded"
    elif rejected is not None:
        status = "returned"
    elif a.one(
        "SELECT 1 FROM versions WHERE doc=? AND source=? AND kind='published'",
        (doc["id"], v["id"]),
    ):
        status = "issued"
    elif v["parent"] != doc["head"]:
        status = "stale"
    else:
        if not a.allowed(entry["author"], doc["id"], "edit") or not a._in_team(
            entry["author"], team(doc["project"], "editor")
        ):
            status = "blocked"
        else:
            status = "reviewed" if reviewer else "pending"
    actions = []
    released = False
    if status == "official" and entry["category"] == "public":
        from office_public import approval

        released = bool(approval(a, v["id"]))
    if (
        role == "reviewer"
        and actor != entry["author"]
        and a.allowed(actor, doc["id"], "publish")
    ):
        if status == "pending":
            actions = ["review", "return"]
        elif status == "reviewed":
            actions = ["publish", "return"]
        elif status == "official" and entry["category"] == "public":
            actions = ["withdraw"] if released else ["release"]
    info = dict(
        **(
            {"resolution": entry["resolution"]}
            if role != "reader" and entry.get("resolution")
            else {}
        ),
        doc=doc["id"],
        version=v["id"],
        parent=v["parent"],
        title=doc["title"],
        company=doc["project"],
        category=entry["category"],
        origin=entry["origin"],
        name=entry["name"],
        digest=v["blob"],
        size=v["bytes"],
        author=entry["author"],
        reviewer=reviewer,
        created=v["created"],
        status=status,
        actions=actions,
        released=released,
        reason=(rejected or {}).get("reason"),
    )
    if entry["origin"] == "collection":
        from office_collection_review import library_state

        library_state(a, actor, doc, source, role, info, entry["locator"])
    return info


def _file(a, desk, actor, incoming, project):
    if type(incoming) is not dict:
        fail(400)
    if "archive" in incoming:
        from office_archive import original

        exact(incoming, "archive", "pin", "position")
        b, r, ref = original(
            a, actor, incoming["archive"], incoming["pin"], incoming["position"]
        )
        if b["project"] != project or r["version"]:
            fail(409)
        return r["path"].split("/")[-1], ref, "archive", [b["id"], r["position"]]
    if "file" in incoming:
        exact(incoming, "file", "size", "digest")
        name = _basename(incoming["file"])
        size, checksum = incoming["size"], incoming["digest"]
        if (
            type(size) is not int
            or not LIMIT < size <= MAX_FILE
            or len(name) > 140
            or not name.lower().endswith(
                (
                    ".txt",
                    ".md",
                    ".csv",
                    ".tsv",
                    ".docx",
                    ".xlsx",
                    ".pptx",
                    ".jpg",
                    ".jpeg",
                    ".png",
                    ".pdf",
                )
            )
            or type(checksum) is not str
            or not DIGEST.fullmatch(checksum)
        ):
            fail(400)
        return name, Attachment(checksum, size), "device", None
    if "body" in incoming:
        edited = incoming.get("edited") is True
        exact(incoming, "name", "body", *(["edited"] if edited else []))
        name = _basename(incoming["name"])
        _extract([{"name": name, "body": incoming["body"]}])
        raw = b64decode(incoming["body"])
        if edited and (
            not name.lower().endswith((".txt", ".md", ".csv", ".tsv"))
            or len(raw) > 64000
            or not raw.decode("utf-8").strip()
            or b"\0" in raw
        ):
            fail(400)
        return name, raw, "edited" if edited else "desktop", None
    if "turn" in incoming:
        exact(incoming, "turn", "index")
        turn = _id(incoming["turn"])
        i = incoming["index"]
        rec = desk._task(actor, turn)
        if not rec["source"]:
            fail(400)
        files = json.loads(a.workspace_get(actor, rec["source"]))
        if type(i) is not int or not 0 <= i < len(files):
            fail(400)
        f = files[i]
        _extract([f])
        return _basename(f["name"]), b64decode(f["body"]), "conversation", [turn, i]
    exact(incoming, "item")
    item = ident(incoming["item"])
    r = a._item(actor, item)
    origin = _receipt(a, actor, "shelf.inbound", item)
    imported = a.one(
        "SELECT 1 FROM changes WHERE kind='workspace-import' AND target=?", (item,)
    )
    # Drive-bound and task-bound work cannot be declassified through a private copy.
    if r["source_signature"] or r["task"] or (not origin and not imported):
        fail(403)
    if r["size"] > MAX_FILE or not _basename(r["title"]).lower().endswith(
        (
            ".txt",
            ".md",
            ".csv",
            ".tsv",
            ".docx",
            ".xlsx",
            ".pptx",
            ".jpg",
            ".jpeg",
            ".png",
            ".pdf",
        )
    ):
        fail(413)
    if _receipt(a, actor, "shelf.filed", item):
        fail(409)
    body = a.workspace_attachment(actor, item)
    if origin and origin["project"] != project:
        fail(403)
    if origin and origin["digest"] != (
        body.digest if isinstance(body, Attachment) else sha(body)
    ):
        fail(409)
    return _basename(r["title"]), body, origin["source"] if origin else "transfer", item


def _same(a, actor, project, category, checksum, title, *, require_title=False):
    # Only a current, readable head or the employee's own active draft.
    # A digest must not serve as a probe of another employee's private files.
    matches = {}
    for row in a.db.execute(
        """SELECT d.id,d.title,d.head,v.id AS candidate,v.kind FROM versions v
           JOIN docs d ON v.doc=d.id
           WHERE d.project=? AND v.blob=? AND
           (v.id=d.head OR (v.author=? AND v.kind='draft' AND v.parent IS d.head))""",
        (project, checksum, actor),
    ):
        try:
            doc, role = _document(a, actor, row["id"])
            a.need(actor, doc["id"], "edit")
            v = a.version(actor, doc["id"], row["candidate"], download=True)
        except Rejected:
            continue
        info = _state(a, actor, doc, v, role)
        if info["category"] == category and info["status"] in (
            "official",
            "pending",
            "reviewed",
        ):
            matches[row["id"]] = (doc, v["id"])
    same_name = [
        r for r in matches.values() if canonical(r[0]["title"]) == canonical(title)
    ]
    if len(same_name) == 1:
        return same_name[0]
    if require_title and not same_name:
        return None
    if len(matches) > 1:
        fail(409, "Please select the intended document")
    return next(iter(matches.values()), None)


def _receiver(a, actor, project):
    """An explicit send grant plus one current custodian, both assigned by the host."""
    if project_role(a, actor, project) != "reader":
        fail(403)
    assigned = list(
        a.db.execute(
            "SELECT person FROM team_members WHERE team=?",
            (team(project, "custodian"),),
        )
    )
    if len(assigned) != 1:
        fail(403)
    receiver = assigned[0][0]
    if receiver == actor or project_role(a, receiver, project) != "editor":
        fail(403)
    epochs = []
    for person, routes in (
        (actor, ("reader", "intake")),
        (receiver, ("editor", "custodian")),
    ):
        employee = a.staff.state(person)
        if not employee or not employee["active"]:
            fail(403)
        epochs.append(
            [employee["revision"]]
            + [a._route_epoch(person, team(project, r)) for r in routes]
        )
    return receiver, epochs


def _deposit(a, actor, info, parts, nonce):
    receiver = info["receiver"]
    results = []
    for row, body in parts:
        a._check_workspace(receiver, row["size"])
        # Short private copies remain readable to the curator for text review.
        data = body if isinstance(body, bytes) else None
        item = a._insert_workspace(
            receiver, row["name"], data, row["digest"], row["size"], a.now() + 7 * 86400
        )
        evidence = dict(
            project=info["company"],
            source="colleague",
            sender=actor,
            title=row["title"],
            category=info["category"],
            digest=row["digest"],
            size=row["size"],
            name=row["name"],
            origin=row["origin"],
            nonce=nonce,
        )
        a.remember(receiver, "shelf.inbound", item, evidence, lambda: evidence)
        a.event("shelf-received", item, receiver)
        a.event("shelf-sent", item, actor)
        results.append(dict(item=item, name=row["name"], digest=row["digest"]))
    return dict(receiver=receiver, project=info["company"], delivered=results)


def _prepare(a, desk, actor, data, receiver=None):
    exact(data, "kind", "project", "category", "entries")
    project, category = data["project"], data["category"]
    if receiver is None and project_role(a, actor, project) != "editor":
        fail(403)
    entries = data["entries"]
    if (
        type(category) is not str
        or category not in CATEGORIES
        or type(entries) is not list
        or not 1 <= len(entries) <= 4
    ):
        fail(400)
    if receiver and category == "public":
        fail(403)
    prepared, selected, total = [], set(), 0
    for row in entries:
        exact(row, "title", "source", "doc", "parent")
        if receiver and (
            row["doc"] is not None
            or row["parent"] is not None
            or type(row["source"]) is not dict
            or "copy" in row["source"]
            or "archive" in row["source"]
            or "collection" in row["source"]
            or "item" in row["source"]
            or "edited" in row["source"]
        ):
            fail(403)
        if type(row["source"]) is dict and "collection" in row["source"]:
            from office_collection_review import prepare

            if len(entries) != 1:
                fail(400)
            name, body, origin, locator = prepare(a, actor, project, category, row)
        elif type(row["source"]) is dict and "copy" in row["source"]:
            from office_copies import submission

            name, body, origin, locator = submission(
                a, actor, project, row["doc"], row["source"]
            )
        else:
            name, body, origin, locator = _file(a, desk, actor, row["source"], project)
        size = body.size if isinstance(body, Attachment) else len(body)
        if origin == "device":
            if len(entries) != 1:
                fail(413)
            a._check_workspace(receiver or actor, size)
        elif origin not in (
            "working",
            "transfer",
            "wedrive",
            "wecom",
            "colleague",
            "archive",
            "collection",
        ):
            total += size
        if total > LIMIT or not 0 < size <= MAX_FILE:
            fail(413)
        title = plain(row["title"])
        if canonical(title) in selected:
            fail(409)
        selected.add(canonical(title))
        doc, parent, epoch = row["doc"], row["parent"], None
        h, action = (body.digest if isinstance(body, Attachment) else sha(body)), "new"
        if any(r["digest"] == h for r, _ in prepared):
            fail(409, "Choose one copy of the same original")
        if category == "public":
            from office_public import parse_card

            if isinstance(body, bytes):
                parse_card(body)
            elif origin != "device" and size <= 2048:
                # Only scoped, stored references can be read before commit.
                # They receive the same strict field validation as inline cards.
                with a.store.verified(h, size) as blocks:
                    parse_card(b"".join(blocks))
            else:
                fail(413)
        submitted, matched, replaces = title, None, []
        if receiver:
            action = "deposit"
            a._check_workspace(receiver, size if origin == "device" else total)
        elif doc is None:
            if parent is not None:
                fail(400)
            same = _same(
                a, actor, project, category, h, title, require_title=origin == "collection"
            )
            if same:
                found, matched = same
                doc, parent = found["id"], found["head"]
                title, epoch, action = found["title"], found["epoch"], "identical"
            for d in a.db.execute(
                "SELECT id,title FROM docs WHERE project=?", (project,)
            ):
                if d["id"] != doc and canonical(d["title"]) == canonical(submitted):
                    fail(409, "Choose the existing title or a distinct title")
        else:
            d, _ = _document(a, actor, doc)
            a.need(actor, doc, "edit")
            if d["project"] != project or d["title"] != title or d["head"] != parent:
                fail(409)
            first = a.one(
                "SELECT * FROM versions WHERE doc=? ORDER BY rowid LIMIT 1", (doc,)
            )
            if first is None or _meta(a, actor, first)["category"] != category:
                fail(409)
            epoch, action = d["epoch"], "revision"
            if (
                parent is not None
                and a.version(actor, doc, parent, download=True)["blob"] == h
            ):
                matched, action = parent, "identical"
            # Explicit edits replace only the employee's unreviewed draft.
            for current in a.db.execute(
                "SELECT * FROM versions WHERE doc=? AND author=? AND parent IS ? AND kind='draft'",
                (doc, actor, parent),
            ):
                status = _state(a, actor, d, current, "editor")["status"]
                if status not in ("reviewed", "pending"):
                    continue
                if current["blob"] == h:
                    matched, action = current["id"], "identical"
                elif action != "identical":
                    if status == "reviewed":
                        fail(409, "A reviewed draft must be returned first")
                    replaces.append(current["id"])
            if action == "identical":
                replaces = []
        if doc and any(x["doc"] == doc for x, _ in prepared):
            fail(409)
        note = None
        if origin == "collection":
            from office_collection_review import match

            match(a, locator, matched or parent, action == "identical")
            note = locator["resolution"]
        if origin == "working":
            from office_copies import resolution

            note = resolution(a, locator)
        prepared.append(
            (
                dict(
                    **({"resolution": note} if note else {}),
                    name=name,
                    title=title,
                    submitted=submitted,
                    matched=matched,
                    replaces=replaces,
                    action=action,
                    doc=doc,
                    parent=parent,
                    epoch=epoch,
                    size=size,
                    digest=h,
                    origin=origin,
                    locator=locator,
                ),
                body,
            )
        )
    return prepared


def _safe(row):
    info = {k: v for k, v in row.items() if k not in ("epoch", "locator")}
    if row["origin"] == "collection":
        for field in ("scope", "effective", "location", "confirmedBy"):
            info[field] = row["locator"][field]
    return info


def _evidence(category):
    if category == "delivery":
        from office_delivery_notes import HANDOFF

        return HANDOFF
    if category == "collaboration":
        from office_memory import RECORD

        return RECORD
    fail(400)


def _proposal(a, desk, actor, login, intent):
    if type(intent) is not dict or intent.get("kind") not in ACTIONS:
        fail(400)
    kind = intent["kind"]
    if kind in ("meeting", "routine", "crosscheck"):
        from office_workflow import active

        if not active(a, actor):
            fail()
    if kind == "crosscheck":
        from office_memory import proposal

        fields, private, parts = proposal(a, actor, intent)
    elif kind == "meeting":
        from office_matters import proposal

        fields, private, parts = proposal(a, actor, intent)
    elif kind == "routine":
        from office_routines import proposal

        fields, private, parts = proposal(a, actor, intent)
    elif kind in ("consult", "respond"):
        from office_consult import proposal

        fields, private, parts = proposal(a, actor, intent)
    elif kind == "personal":
        from office_copies import private_proposal

        fields, private, parts = private_proposal(a, desk, actor, intent)
    elif kind == "end_edit":
        from office_copies import end_preview

        fields, private, parts = end_preview(a, actor, intent)
    elif kind in ("collect", "deposit"):
        receiver, epochs = (
            _receiver(a, actor, intent.get("project"))
            if kind == "deposit"
            else (None, [])
        )
        parts = _prepare(a, desk, actor, intent, receiver)
        fields = dict(
            company=intent["project"],
            category=intent["category"],
            entries=[_safe(row) for row, _ in parts],
        )
        category = intent["category"]
        if category in ("delivery", "collaboration"):
            from office_workflow import active

            if receiver or not active(a, actor):
                fail()
            notes = _evidence(category).inspect_submission(a, actor, parts)
            if len(notes) == 1:
                fields[category] = notes[0]
            else:
                for item, note in zip(fields["entries"], notes, strict=True):
                    item[category] = note
        private = [row for row, _ in parts]
        if receiver:
            fields["receiver"] = receiver
            private.append(epochs)
    else:
        exact(intent, "kind", "doc", "version", "reason")
        d, role = _document(a, actor, intent["doc"])
        v = a.version(actor, d["id"], ident(intent["version"]))
        info = _state(a, actor, d, v, role)
        if kind not in info["actions"]:
            fail(409, "The current version or role does not allow this operation")
        if kind in ("review", "publish"):
            if project_role(a, info["author"], d["project"]) != "editor":
                fail(409)
            a.need(info["author"], d["id"], "read", "edit")
        reason = None
        if kind in ("return", "withdraw"):
            reason = plain(intent["reason"], 280)
        elif intent["reason"] is not None:
            fail(400)
        fields = dict(
            company=info["company"],
            category=info["category"],
            entries=[info],
            reason=reason,
        )
        category = info["category"]
        if category in ("delivery", "collaboration") and kind in ("review", "publish"):
            from office_workflow import active

            if not active(a, actor):
                fail()
            fields[category] = _evidence(category).check(a, actor, d, v["id"])
        if kind in ("review", "publish", "return"):
            from office_consult import impact

            warning = impact(a, actor, d)
            if warning:
                fields["parallel"] = warning
        if kind == "release":
            from office_public import parse_card

            fields["card"] = parse_card(
                a.read(actor, d["id"], v["id"], max_bytes=LIMIT), a.now()
            )
        private, parts = [d["epoch"], d["head"]], []
        if kind in ("release", "withdraw"):
            from office_public import last_decision

            private.append(last_decision(a, v["id"]))
    fields.update(kind=kind, label=fields.get("decision", TITLES[kind]))
    fields["pin"] = digest(["shelf/1", actor, login, fields, private])
    return fields, parts


def preview(a, desk, actor, login, intent):
    with a.cv:
        return _proposal(a, desk, actor, login, intent)[0]


def _create(a, actor, project, title, category):
    d = a._new_document(actor, project, title)["doc"]
    a.db.execute("DELETE FROM grants WHERE doc=?", (d,))
    for role, extra in (
        ("editor", ("edit",)),
        ("reader", ()),
        ("reviewer", ("publish",)),
    ):
        a.db.executemany(
            "INSERT INTO grants(doc,whom,action) VALUES(?,?,?)",
            [(d, "g:" + team(project, role), action) for action in READ + extra],
        )
    a.remember(
        "@library",
        "shelf.doc",
        d,
        [project, category],
        lambda: dict(project=project, category=category),
    )
    a.event("shelf-create", d, actor)
    return d


def _collect(a, actor, info, parts):
    project, category = info["company"], info["category"]
    results = []
    for raw, body in parts:
        row = _safe(raw)
        doc = row["doc"]
        if not doc:
            doc = _create(a, actor, project, row["title"], category)
        version = None
        if row["action"] != "identical":
            if row["origin"] in ("archive", "working", "collection"):
                item = None
            elif row["origin"] in ("transfer", "wecom", "wedrive", "colleague"):
                item = raw["locator"]
            else:
                a._check_workspace(actor, row["size"])
                item = a._insert_workspace(
                    actor,
                    row["name"],
                    None,
                    row["digest"],
                    row["size"],
                    a.now() + 7 * 86400,
                )
            created = a._insert_draft(
                actor,
                doc,
                row["parent"],
                "workspace:" + item
                if item
                else (
                    "collection:" + raw["locator"]["pin"]
                    if row["origin"] == "collection"
                    else "working:" + raw["locator"]
                    if row["origin"] == "working"
                    else "archive:" + raw["locator"][0] + "/" + str(raw["locator"][1])
                ),
                row["digest"],
                row["size"],
                {"task": None, "source_signature": None} if item else None,
                _gate=lambda: a.need(actor, doc, "edit"),
            )
            version = created["draft"]
            meta = {**raw, "doc": doc, "category": category, "author": actor}
            a.remember(actor, "shelf.origin", version, meta, lambda: meta)
            for before in row["replaces"]:
                a.remember(
                    "@library",
                    "shelf.superseded",
                    before,
                    [version],
                    lambda: dict(latest=version),
                )
                a.event("shelf-superseded", before, actor)
            a.event("shelf-collect", version, actor)
        else:
            version = row["matched"]
            event = a.event("shelf-duplicate", version, actor)
            provenance = dict(
                doc=doc,
                version=version,
                title=row["submitted"],
                name=row["name"],
                source=row["origin"],
                locator=raw["locator"],
                digest=row["digest"],
            )
            a.remember(
                actor, "shelf.duplicate", str(event), provenance, lambda: provenance
            )
        if row["origin"] == "collection":
            from office_collection_review import filed

            filed(a, actor, raw, doc, version)
        if row["origin"] == "working":
            from office_copies import submitted

            submitted(a, actor, raw["locator"], version)
        if row["origin"] == "archive":
            batch = raw["locator"][0]
            event = a.event(
                "archive-filed", batch + "/" + row["digest"] + "/" + version, actor
            )
            a.db.execute(
                "INSERT INTO archive_filings VALUES(?,?,?,?,?)",
                (batch, row["digest"], doc, version, event),
            )
        if row["origin"] in ("transfer", "wedrive", "wecom", "colleague"):
            dest = dict(doc=doc, version=version, digest=row["digest"])
            a.remember(actor, "shelf.filed", raw["locator"], dest, lambda: dest)
        results.append(dict(doc=doc, version=version, action=row["action"]))
    return dict(entries=results)


def _proof(a, actor, nonce, pin):
    _id(nonce)
    if type(pin) is not str or not DIGEST.fullmatch(pin):
        fail(400)
    stamp = _receipt(a, actor, "shelf.command", nonce)
    if stamp and stamp["pin"] != pin:
        fail(409, "Request ID conflict")
    return stamp


def receipt(a, actor, nonce, pin):
    """Only evidence, never retry an unknown command or reveal another user's write."""
    with a.cv:
        stamp = _proof(a, actor, nonce, pin)
        if not stamp:
            return dict(state="unknown", id=nonce)
        result = _receipt(a, actor, OPS[stamp["kind"]], stamp["key"])
        if result is None:
            fail(503)
        if stamp["kind"] in ("meeting", "routine", "crosscheck"):
            if stamp["kind"] == "crosscheck":
                from office_memory import acknowledge

                acknowledge(a, actor, result)
            if stamp["kind"] == "meeting":
                from office_matters import acknowledge

                acknowledge(a, actor, result)
            # A personal receipt proves only the employee's own decision.
            # It never discloses a field, referent or an earlier condition.
            return dict(state="confirmed", id=nonce, kind=stamp["kind"], entries=[])
        if stamp["kind"] in ("personal", "end_edit"):
            from office_copies import acknowledge

            return dict(
                state="confirmed",
                id=nonce,
                kind=stamp["kind"],
                entries=[],
                copy=acknowledge(a, actor, result),
            )
        if stamp["kind"] == "archive":
            from office_archive import _batch, _info

            b = _batch(a, actor, result["id"], pin, writing=True)
            return dict(
                state="confirmed",
                id=nonce,
                kind="archive",
                entries=[],
                archive=_info(a, b),
            )
        if stamp["kind"] == "deposit":
            _receiver(a, actor, result["project"])
            return dict(
                state="confirmed",
                id=nonce,
                kind=stamp["kind"],
                entries=[],
                receiver=result["receiver"],
                count=len(result["delivered"]),
            )
        if stamp["kind"] in ("link", "unlink"):
            return dict(state="confirmed", id=nonce, kind=stamp["kind"], entries=[])
        rows = (
            result["entries"]
            if stamp["kind"] == "collect"
            else [
                dict(doc=stamp["doc"], version=result.get("version", stamp["version"]))
            ]
        )
        for row in rows:
            d, _ = _document(a, actor, row["doc"])
            if row["version"]:
                a.version(actor, d["id"], row["version"])
        return dict(state="confirmed", id=nonce, kind=stamp["kind"], entries=rows)


def commit(a, desk, actor, login, nonce, pin, intent, *, upload=None):
    # A unique request ID binds its exact preview in the same transaction as the
    # change. Reading a committed receipt needs fresh permission, never a rerun.
    with a.cv:
        if _proof(a, actor, nonce, pin):
            return receipt(a, actor, nonce, pin)
        plan, parts = _proposal(a, desk, actor, login, intent)
        if plan["pin"] != pin:
            fail(409, "Refresh the exact preview")
    kind = plan["kind"]
    key = digest(["shelf.commit", actor, nonce, pin])
    doc, version = intent.get("doc"), intent.get("version")
    stamp = dict(pin=pin, key=key, kind=kind, doc=doc, version=version)

    def gate():
        current, fresh = _proposal(a, desk, actor, login, intent)
        if current["pin"] != pin:
            fail(409)
        a.remember(actor, "shelf.command", nonce, stamp, lambda: stamp)
        event = a.event("shelf-" + kind + "-confirmed", nonce, actor)
        if kind == "review" and current["entries"][0]["origin"] == "collection":
            from office_collection_review import record_review

            record_review(a, actor, doc, version, event)
        if kind == "publish" and "collaboration" in current:
            from office_memory import publication

            publication(a, actor, current)
        if kind == "publish" and "delivery" in current:
            from office_matters import publication

            publication(a, actor, current)
        return fresh

    def save(fresh):
        if kind == "crosscheck":
            from office_memory import save as save_link

            return save_link(a, actor, plan)
        if kind == "meeting":
            from office_matters import save as meet

            return meet(a, actor, plan)
        if kind == "routine":
            from office_routines import save as record

            return record(a, actor, plan, intent, key)
        if kind in ("consult", "respond"):
            from office_consult import save as coordinate

            return coordinate(a, actor, plan)
        if kind == "personal":
            from office_copies import save as save_private

            return save_private(a, actor, fresh)
        if kind == "end_edit":
            from office_copies import end

            return end(a, actor, intent["item"])
        if kind == "deposit":
            return _deposit(a, actor, plan, fresh, nonce)
        if kind == "collect":
            return _collect(a, actor, plan, fresh)
        if kind == "return":
            reason = dict(reason=plan["reason"], reviewer=actor)
            a.remember(actor, "shelf.reason", version, reason, lambda: reason)
            a.event("shelf-return", version, actor)
        elif kind in ("release", "withdraw"):
            from office_public import decide

            decide(a, actor, doc, version, plan)
        else:
            fail(400)
        return dict(version=version)

    binary = len(parts) == 1 and parts[0][0]["origin"] == "device"
    if binary != (upload is not None):
        fail(400, "Original must accompany this handoff")
    if kind in ("review", "publish") and plan["entries"][0]["origin"] == "collection":
        source = plan["entries"][0]
        with a.collection_store(plan["company"]).verified(source["digest"], source["size"]):
            pass
    with ExitStack() as stack:
        for row, body in parts:
            if binary:
                if upload.remaining != row["size"]:
                    fail(409)
                stage = stack.enter_context(a.store.stage(upload))
                if (
                    upload.remaining
                    or stage.size != row["size"]
                    or stage.digest != row["digest"]
                ):
                    fail(409)
                stack.enter_context(a._link_staged(stage))
            elif row["origin"] == "collection":
                from office_collection_review import staged

                stack.enter_context(staged(a, plan["company"], body))
            elif isinstance(body, Attachment) or row["action"] == "identical":
                with a.store.verified(row["digest"], row["size"]):
                    pass
            else:
                stage = stack.enter_context(a.store.stage(io.BytesIO(body)))
                if stage.digest != row["digest"]:
                    fail(409)
                stack.enter_context(a._link_staged(stage))
        with a.cv:
            if _proof(a, actor, nonce, pin):
                return receipt(a, actor, nonce, pin)
            if kind == "review":
                a.review(actor, doc, version, key, _gate=gate)
            elif kind == "publish":
                a.publish(
                    actor, doc, version, plan["entries"][0]["parent"], key, _gate=gate
                )
            else:
                with a.tx():
                    fresh = gate()
                    a.remember(actor, OPS[kind], key, [pin], lambda: save(fresh))
    return receipt(a, actor, nonce, pin)


def file_view(a, actor, doc, version, *, original=False):
    with a.cv:
        d, role = _document(a, actor, doc)
        v = a.version(actor, d["id"], ident(version), download=original)
        info = _state(a, actor, d, v, role)
    if v["bytes"] > LIMIT and not original:
        return dict(entry=info, text=None, previous=None, previousDigest=None)
    body = a.read(actor, doc, version, download=original, max_bytes=LIMIT)
    if sha(body) != info["digest"]:
        fail(503)
    if original:
        return dict(
            name=info["name"], digest=info["digest"], body=b64encode(body).decode()
        )
    result = dict(entry=info, text=None, previous=None, previousDigest=None)
    if v["parent"]:
        with a.cv:
            older = a.version(actor, doc, v["parent"])
            result["previousDigest"] = older["blob"]
    if info["name"].lower().endswith((".txt", ".md", ".csv", ".tsv")):

        def text(data):
            if len(data) <= 64000 and b"\x00" not in data:
                try:
                    return data.decode("utf-8-sig")
                except UnicodeError:
                    pass

        result["text"] = text(body)
        if (
            v["parent"]
            and older["bytes"] <= 64000
            and _meta(a, actor, older)["name"]
            .lower()
            .endswith((".txt", ".md", ".csv", ".tsv"))
        ):
            result["previous"] = text(a.read(actor, doc, v["parent"], max_bytes=64000))
    return result


def _workspace_items(a, actor):
    before = None
    while True:
        page = a.workspace(actor, before)
        yield from page
        if len(page) < 100:
            return
        before = page[-1]["id"]


def inbox(a, actor):
    with a.cv:
        rows = []
        for item in _workspace_items(a, actor):
            if len(rows) >= 240:
                break
            if (
                item["task"]
                or item.get("origin") == "drive"
                or _receipt(a, actor, "shelf.filed", item["id"])
            ):
                continue
            origin = _receipt(a, actor, "shelf.inbound", item["id"])
            if not origin and item.get("origin") != "local-operator":
                continue
            if origin:
                try:
                    project_role(a, actor, origin["project"])
                except Rejected:
                    continue
            rows.append(
                dict(
                    item=item["id"],
                    name=item["title"],
                    size=item["size"],
                    sender=(origin or {}).get("sender"),
                    title=(origin or {}).get("title"),
                    category=(origin or {}).get("category"),
                    company=origin["project"] if origin else None,
                    expires=item["expires"],
                    source=origin["source"] if origin else "transfer",
                )
            )
        return rows


def inspect_item(a, actor, item):
    with a.cv:
        known = next((r for r in inbox(a, actor) if r["item"] == item), None)
        if known is None:
            fail()
        name, data, source, _ = _file(a, None, actor, {"item": item}, known["company"])
        excerpt = None
        if isinstance(data, Attachment):
            return dict(**known, digest=data.digest, text=None)
        if (
            len(data) <= 64000
            and name.lower().endswith((".md", ".csv", ".tsv", ".txt"))
            and b"\0" not in data
        ):
            try:
                excerpt = data.decode("utf-8-sig")
            except UnicodeError:
                pass
        return dict(**known, digest=sha(data), text=excerpt)


def library_page(a, actor, before=None, query="", category="", status="all"):
    if (
        type(query) is not str
        or len(query) > 120
        or type(category) is not str
        or (category and category not in CATEGORIES)
        or status
        not in (
            "all",
            "current",
            "attention",
            "pending",
            "reviewed",
            "returned",
            "official",
            "stale",
            "history",
            "issued",
            "superseded",
            "blocked",
        )
    ):
        fail(400)
    with a.cv:
        roles = {}
        for project in COMPANIES:
            try:
                roles[project] = project_role(a, actor, project)
            except Rejected:
                continue
        edge = 2**63 - 1
        if before is not None:
            r = a.one("SELECT rowid,doc FROM versions WHERE id=?", (_id(before),))
            if not r:
                fail()
            _document(a, actor, r["doc"])
            a.version(actor, r["doc"], before)
            edge = r["rowid"]
        attention = status == "attention"
        if not roles or (
            attention and not set(roles.values()).intersection({"editor", "reviewer"})
        ):
            return dict(entries=[], more=False, next=None)
        result = []
        search = canonical(query)
        for v in a.db.execute(
            """SELECT v.rowid AS seq,v.*, d.title,d.project,d.head,d.epoch FROM versions v
            JOIN docs d ON d.id=v.doc
            JOIN receipts r ON r.actor='@library' AND r.op='shelf.doc' AND r.nonce=d.id
            WHERE v.rowid<? AND d.project IN ('lib-jb','lib-prk') ORDER BY v.rowid DESC""",
            (edge,),
        ):
            role = roles.get(v["project"])
            if not role or (role == "reader" and v["kind"] == "draft"):
                continue
            if status == "official" and v["id"] != v["head"]:
                continue
            if attention:
                if v["kind"] != "draft" or role == "reader":
                    continue
                if role == "editor" and (
                    v["author"] != actor
                    or a.one(
                        "SELECT 1 FROM versions WHERE doc=? AND kind='draft' AND author=? AND rowid>? LIMIT 1",
                        (v["doc"], actor, v["seq"]),
                    )
                ):
                    continue
            try:
                a.need(actor, v["doc"], "discover", "history", "read")
                a.version(actor, v["doc"], v["id"])
            except Rejected:
                continue
            doc = dict(
                id=v["doc"],
                title=v["title"],
                project=v["project"],
                head=v["head"],
                epoch=v["epoch"],
            )
            info = _state(a, actor, doc, v, role)
            if category and info["category"] != category:
                continue
            if status == "current" and info["status"] in (
                "issued",
                "history",
                "stale",
                "superseded",
            ):
                continue
            if attention:
                if not (
                    {"publish", "review"}.intersection(info["actions"])
                    or (
                        role == "editor"
                        and info["author"] == actor
                        and info["status"] in ("returned", "stale")
                    )
                ):
                    continue
            elif status not in ("current", "all") and status != info["status"]:
                continue
            if search and not any(
                search in canonical(info[k])
                for k in ("title", "name", "digest", "version", "author")
            ):
                continue
            if len(result) == 120:
                return dict(entries=result, more=True, next=result[-1]["version"])
            result.append(info)
        return dict(entries=result, more=False, next=None)


def board(a, actor):
    from office_copies import mine

    with a.cv:
        projects = []
        for project, label in COMPANIES.items():
            try:
                role = project_role(a, actor, project)
            except Rejected:
                continue
            receiver = None
            if role == "reader":
                try:
                    receiver, _ = _receiver(a, actor, project)
                except Rejected:
                    pass
            archive = None
            if role == "editor" and a._in_team(actor, team(project, "custodian")):
                from office_archive import overview

                archive = overview(a, actor, project)
            projects.append(
                dict(
                    id=project,
                    label=label,
                    role=role,
                    receiver=receiver,
                    archive=archive,
                )
            )
        return dict(
            projects=projects,
            categories={
                key: value
                for key, value in CATEGORIES.items()
                if key not in ("delivery", "collaboration")
                or actor in getattr(getattr(a, "_presence", None), "actors", ())
            },
            mine=mine(a, actor),
            inbox=inbox(a, actor),
            **library_page(a, actor),
        )
