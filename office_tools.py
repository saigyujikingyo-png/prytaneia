"""Small built-in deterministic tools. There is no code runner or network connector."""

import base64
import decimal
import os

from central import encode, ident, integer
from office_files import fail, finite, key, scalar, sha
from office_storage import MAX_FILE, private_dir, regular

TOOL_FIELDS = {
    "head": {"doc"},
    "read": {"doc"},
    "search": {"project", "query"},
    "diff": {"doc", "left", "right"},
    "sum": {"values"},
}
TOOL_ACTION = {"head": "discover", "read": "read", "diff": "history"}
MAX_WORKSPACE = 4 << 20


class LocalFixtureSink:
    """A simulated destination, created only when a trusted operator explicitly enables it."""

    def __init__(self, root):
        self.root = private_dir(root)

    def submit(self, proposal, packet):
        name = self.root / ident(proposal)
        with open(name, "xb") as f:
            f.write(packet)
            f.flush()
            os.fsync(f.fileno())
        from office_storage import fsync_dir

        fsync_dir(self.root)
        return sha(packet)

    def lookup(self, proposal):
        try:
            with regular(self.root / ident(proposal)) as f:
                return sha(f.read(4 << 20))
        except FileNotFoundError:
            return None


class Tools:
    def _workspace_signature(self, actor, task):
        self._owned(actor, integer(task, 1))
        w, topics = self._work_info(task)
        if (
            not w
            or w["state"] in {"closed", "expired", "exhausted"}
            or w["deadline"] <= self.now()
        ):
            fail()
        self._valid_until(w["deadline"])
        sig, _, _ = self._work_signature(w, topics, require=True)
        if sig in {"waiting", "blocked"}:
            fail()
        return encode([w["version"], sig])

    def _workspace_visible(self, actor, row):
        if row["task"] is None:
            return True
        from central import Rejected

        try:
            return (
                self._workspace_signature(actor, row["task"]) == row["source_signature"]
            )
        except Rejected:
            return False

    def workspace_put(self, actor, title, body, ttl, nonce, task=None):
        scalar(title)
        if (
            not isinstance(body, bytes)
            or len(body) > MAX_FILE
            or not 1 <= finite(ttl) <= 86400
        ):
            fail(400, "Invalid workspace item")
        with self.tx():
            sig = self._workspace_signature(actor, task) if task is not None else None

            def save():
                n = self.one(
                    "SELECT coalesce(sum(length(bytes)),0) FROM workspaces WHERE owner=?",
                    (actor,),
                )[0]
                if n + len(body) > MAX_WORKSPACE:
                    fail(429, "Workspace quota reached")
                i = key()
                self.db.execute(
                    "INSERT INTO workspaces VALUES(?,?,?,?,?,?,?)",
                    (i, actor, task, title, body, self.now() + ttl, sig),
                )
                self.event("workspace-put", i, actor)
                return {"item": i}

            return self.remember(
                actor, "workspace.put", nonce, [title, sha(body), ttl, task], save
            )

    def workspace(self, actor):
        with self.cv:
            return [
                {k: r[k] for k in ("id", "title", "task", "expires", "size")}
                for r in self.db.execute(
                    "SELECT id,title,task,expires,source_signature,length(bytes) AS size FROM workspaces WHERE owner=? AND expires>? ORDER BY rowid DESC LIMIT 100",
                    (actor, self.now()),
                )
                if self._workspace_visible(actor, r)
            ]

    def workspace_get(self, actor, item):
        with self.cv:
            r = self.one(
                "SELECT bytes,task,source_signature FROM workspaces WHERE id=? AND owner=? AND expires>?",
                (item, actor, self.now()),
            )
            if not r or not self._workspace_visible(actor, r):
                fail()
            return bytes(r[0])

    def workspace_draft(self, actor, item, doc, parent, nonce):
        import io

        def validate():
            row = self.one(
                "SELECT * FROM workspaces WHERE id=? AND owner=? AND expires>?",
                (item, actor, self.now()),
            )
            if row is None or not self._workspace_visible(actor, row):
                fail()
            self._valid_until(row["expires"])
            if row["task"] is not None:
                work, _ = self._work_info(row["task"])
                if work["doc"] != doc:
                    fail(403, "Derived material belongs to its source document")
            return row

        with self.cv:
            body = bytes(validate()["bytes"])
        return self.draft(
            actor,
            doc,
            io.BytesIO(body),
            parent,
            "workspace:" + item,
            nonce,
            source_check=validate,
        )

    def workspace_clear(self, actor, item, nonce):
        with self.tx():

            def save():
                self.db.execute(
                    "DELETE FROM workspaces WHERE id=? AND owner=?", (item, actor)
                )
                self.event("workspace-clear", item, actor)
                return {"cleared": True}

            return self.remember(actor, "workspace.clear", nonce, [item], save)

    def clean_workspace(self):
        with self.tx():
            return self.db.execute(
                "DELETE FROM workspaces WHERE expires<=?", (self.now(),)
            ).rowcount

    def inventory(self, approved_root, name):
        ident(name)
        root = private_dir(approved_root)
        with regular(root / name) as f:
            data = f.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            fail(413, "Import limit exceeded")
        return {"format": 1, "file": name, "size": len(data), "sha256": sha(data)}

    def import_fixture(self, actor, approved_root, name, nonce, manifest=None):
        # Local operator chooses the root. No HTTP operation accepts filesystem paths.
        ident(name)
        root = private_dir(approved_root)
        with regular(root / name) as f:
            data = f.read(MAX_FILE + 1)
        current = {"format": 1, "file": name, "size": len(data), "sha256": sha(data)}
        if manifest is not None and manifest != current:
            fail(409, "Content changed since inventory")
        return self.workspace_put(actor, name, data, 86400, nonce)

    def discover_tools(self, actor, doc):
        with self.cv:
            self.need(actor, doc, "discover")
            return {
                n: sorted(fields)
                for n, fields in TOOL_FIELDS.items()
                if n not in TOOL_ACTION or self.allowed(actor, doc, TOOL_ACTION[n])
            }

    def _batch_context(self, actor, task, expires):
        w, topics = self._work_info(task)
        if not w or w["owner"] != actor:
            fail()
        if w["state"] in ("closed", "expired", "exhausted") or self.now() >= min(
            expires, w["deadline"]
        ):
            fail(409, "Task scope expired")
        self._valid_until(min(expires, w["deadline"]))
        sig, selected, _ = self._work_signature(w, topics, require=True)
        if sig == "blocked":
            fail()
        # A revoke/regrant may leave identical document bytes. The task revision
        # distinguishes two such scopes even if the source digest is unchanged.
        return w["doc"], w["subject"], w["selector"], w["version"], sig, selected

    def _batch_sources(self, actor, scope, name, args):
        doc, project, selector, _, _, selected = scope
        if (
            set(args) != TOOL_FIELDS[name]
            or ("doc" in args and args["doc"] != doc)
            or ("project" in args and args["project"] != project)
        ):
            fail(403, "Outside task scope")
        if name == "sum":
            return []
        if name in ("head", "search"):
            self.need(actor, doc, "discover")
        elif not selected:
            fail(409, "No formal source")
        if name == "diff":
            self.need(actor, doc, "history")
            pair = [ident(args["left"]), ident(args["right"])]
            if selector != "latest" or selected not in pair:
                fail(403, "Comparison outside task scope")
            for version in pair:
                if self.version(actor, doc, version)["kind"] == "draft":
                    fail(403, "Formal versions required")
            return pair
        return [selected] if selected else []

    @staticmethod
    def _sum(values):
        import re

        if (
            not isinstance(values, list)
            or not 1 <= len(values) <= 64
            or any(
                not isinstance(v, str)
                or not re.fullmatch(r"-?[0-9]{1,16}(\.[0-9]{1,8})?", v)
                for v in values
            )
        ):
            fail(400, "Invalid decimal values")
        # 16 integer digits + 2 carry digits for 64 terms + 8 fractional.
        with decimal.localcontext(decimal.Context(prec=26)):
            return str(sum(map(decimal.Decimal, values)))

    def tool_batch(self, actor, task, intent, expires, calls):
        integer(task, 1)
        if (
            intent != "read"
            or not isinstance(calls, list)
            or not 1 <= len(calls) <= 8
            or not self.now() < finite(expires) <= self.now() + 300
        ):
            fail(400, "Invalid tool batch")
        with self.cv:
            scope = self._batch_context(actor, task, expires)
        doc, _, _, _, _, selected = scope

        def recheck():
            if self._batch_context(actor, task, expires) != scope:
                fail(409, "Task evidence changed")

        out, evidence = [], []
        for call in calls:
            if (
                not isinstance(call, dict)
                or set(call) != {"tool", "args"}
                or not isinstance(call["tool"], str)
                or call["tool"] not in TOOL_FIELDS
                or not isinstance(call["args"], dict)
            ):
                fail(400, "Unknown tool or shape")
            name, args = call["tool"], dict(call["args"])
            with self.cv:
                recheck()
                sources = self._batch_sources(actor, scope, name, args)
                if name == "search":
                    title = self.one("SELECT title FROM docs WHERE id=?", (doc,))[0]
            if name == "sum":
                value = self._sum(args["values"])
            elif name == "head":
                value = selected
            elif name == "read":
                try:
                    value = self.read(actor, doc, selected).decode("utf-8")
                except UnicodeError:
                    fail(415, "Text source required")
            elif name == "diff":
                value = self.diff(actor, **args)
            else:
                query = scalar(args["query"], 200)
                value = (
                    [dict(id=doc, title=title, head=selected)]
                    if query.casefold() in title.casefold()
                    else []
                )
            if len(encode(value).encode()) > 32768:
                fail(413, "Tool result exceeds budget")
            evidence.append((name, args, sources))
            out.append({"tool": name, "value": value, "version": selected})

        # One successful-batch receipt. No lock spans file reads or arithmetic.
        with self.tx():
            recheck()
            for name, args, sources in evidence:
                self._batch_sources(actor, scope, name, args)
                self.db.execute(
                    "INSERT INTO tool_audit(actor,task,op,sources,at) VALUES(?,?,?,?,?)",
                    (actor, task, name, encode(sources), self.now()),
                )
        return out

    def fixture_source(self, source, project, revision, value, online=True):
        """Offline fixture owner controls the canonical revision. No arbitrary imports."""
        ident(source)
        ident(project)
        integer(revision, 1)
        scalar(value, 4000)
        if type(online) is not bool:
            fail(400, "Expected a boolean source status")
        with self.tx():
            old = self.one("SELECT * FROM connectors WHERE id=?", (source,))
            if old:
                if (
                    old["project"] != project
                    or revision < old["revision"]
                    or (old["revision"] == revision and old["value"] != value)
                ):
                    fail(409, "Non-monotonic source revision")
                if old["revision"] == revision and old["online"] == online:
                    return
            self.db.execute(
                """INSERT INTO connectors VALUES(?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,
                   value=excluded.value, online=excluded.online""",
                (source, project, revision, value, online),
            )
            # The response guard must see interruptions, even offline -> online
            # at an unchanged revision. Keep source contents out of the journal.
            self.event("source-change", source, "local-operator")

    def _connector(self, actor, source):
        row = self.one(
            "SELECT project,revision,online FROM connectors WHERE id=?",
            (ident(source),),
        )
        if not row:
            fail()
        self.member(actor, row["project"])
        old = self.one(
            "SELECT cursor FROM syncs WHERE actor=? AND source=?", (actor, source)
        )
        position = old[0] if old else 0
        if row["online"] != 1 or not 0 <= position <= row["revision"]:
            fail(409, "Source or cursor uncertain")
        return row, position

    def sync_status(self, actor, source):
        """Return only this person's committed local position, never the source body."""
        with self.cv:
            _, position = self._connector(actor, source)
            return {"source": source, "cursor": position}

    def sync(self, actor, source, cursor):
        with self.tx():
            row, position = self._connector(actor, source)
            if integer(cursor) != position:
                fail(409, "Source or cursor uncertain")
            self.db.execute(
                "INSERT OR REPLACE INTO syncs VALUES(?,?,?)",
                (actor, source, row["revision"]),
            )
            payload = self.one(
                "SELECT value FROM connectors WHERE id=? AND revision=? AND online=1",
                (source, row["revision"]),
            )
            if not payload:
                fail(409, "Source or cursor uncertain")
            return {"source": source, "cursor": row["revision"], "value": payload[0]}

    def propose(self, actor, doc, v, dest, purpose, body, expiry, nonce):
        ident(v)
        if (
            dest not in ("fixture:inbox", "fixture:restricted")
            or not self.now() < finite(expiry) <= self.now() + 3600
        ):
            fail(400, "Only bounded local fixture destinations are supported")
        scalar(body, 8192)
        scalar(purpose, 200)
        with self.tx():
            self.need(actor, doc, "read", "download", "edit")
            r = self.version(actor, doc, v)
            if (
                r["kind"] == "draft"
                or self.one("SELECT head FROM docs WHERE id=?", (doc,))[0] != v
            ):
                fail(409, "Current formal version required")
            expiry = float(expiry)
            self._valid_until(expiry)
            data = [actor, doc, v, r["blob"], dest, purpose, body, expiry]
            digest = sha(encode(data).encode())

            def save():
                i = key()
                self.db.execute(
                    "INSERT INTO proposals VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
                    (
                        i,
                        actor,
                        doc,
                        v,
                        dest,
                        purpose,
                        body.encode(),
                        digest,
                        expiry,
                        "high" if dest.endswith("restricted") else "normal",
                        "pending",
                    ),
                )
                self.event("proposal", doc, actor)
                return {"proposal": i, "digest": digest}

            return self.remember(actor, "propose", nonce, data, save)

    def _proposal(self, actor, i):
        r = self.one("SELECT * FROM proposals WHERE id=? AND actor=?", (i, actor))
        if not r:
            fail()
        self.need(actor, r["doc"], "read", "download", "edit")
        if (
            self.now() >= r["expires"]
            or self.one("SELECT head FROM docs WHERE id=?", (r["doc"],))[0]
            != r["version"]
        ):
            fail(409, "Proposal expired or superseded")
        self._valid_until(r["expires"])
        version = self.version(actor, r["doc"], r["version"], download=True)
        now_digest = sha(
            encode(
                [
                    actor,
                    r["doc"],
                    r["version"],
                    version["blob"],
                    r["dest"],
                    r["purpose"],
                    bytes(r["payload"]).decode(),
                    float(r["expires"]),
                ]
            ).encode()
        )
        if r["digest"] != now_digest:
            fail(409, "Approval contents changed")
        return r

    def preview(self, actor, i):
        with self.cv:
            r = self._proposal(actor, i)
            return {
                **{
                    k: r[k]
                    for k in (
                        "id",
                        "actor",
                        "doc",
                        "version",
                        "dest",
                        "purpose",
                        "digest",
                        "expires",
                        "risk",
                        "state",
                    )
                },
                "body": bytes(r["payload"]).decode(),
            }

    def approve(self, actor, i, digest, nonce):
        with self.tx():
            r = self._proposal(actor, i)
            self.need(actor, r["doc"], "publish")

            def save():
                if (
                    r["digest"] != digest
                    or r["state"] != "pending"
                    or r["risk"] != "normal"
                ):
                    fail(
                        409,
                        "Exact proposal approval or independent risk review unavailable",
                    )
                self.db.execute(
                    "UPDATE proposals SET state='approved' WHERE id=?", (i,)
                )
                self.event("approve", r["doc"], actor)
                return {"approved": i, "digest": digest}

            return self.remember(actor, "approve", nonce, [i, digest], save)

    def _packet(self, r, attachment):
        return encode(
            dict(
                actor=r["actor"],
                destination=r["dest"],
                purpose=r["purpose"],
                doc=r["doc"],
                version=r["version"],
                body=bytes(r["payload"]).decode(),
                attachment=base64.b64encode(attachment).decode(),
                expiry=r["expires"],
                approved=r["digest"],
            )
        ).encode()

    def deliver(self, actor, i, digest, sink):
        if type(sink) is not LocalFixtureSink:
            fail(503, "Local fixture unavailable")
        with self.cv:
            r = self._proposal(actor, i)
        attachment = self.read(actor, r["doc"], r["version"], download=True)
        packet = self._packet(r, attachment)
        with self.tx():
            r = self._proposal(actor, i)
            self.need(actor, r["doc"], "publish")
            if r["digest"] != digest:
                fail(409, "Digest mismatch")
            if r["state"] == "delivered":
                return {"receipt": r["terminal"]}
            if r["state"] != "approved" or r["risk"] != "normal":
                fail(409, "Cannot send; inspect proposal state")
            self.db.execute("UPDATE proposals SET state='inflight' WHERE id=?", (i,))
            self.event("dispatch", r["doc"], actor)
        try:
            receipt = sink.submit(i, packet)
            self.fault("effect_before_ack")
            if receipt != sha(packet):
                raise ValueError("Unverified receipt")
        except Exception:
            with self.tx(settlement=True):
                self.db.execute("UPDATE proposals SET state='unknown' WHERE id=?", (i,))
            fail(503, "Delivery unknown; reconcile manually")
        with self.tx(settlement=True):
            self.db.execute(
                "UPDATE proposals SET state='delivered',terminal=? WHERE id=?",
                (receipt, i),
            )
        with self.cv:
            self._proposal(actor, i)
            return {"receipt": receipt}

    def reconcile_effect(self, actor, i, sink):
        if type(sink) is not LocalFixtureSink:
            fail(503, "Fixture unavailable")
        with self.cv:
            r = self._proposal(actor, i)
        packet = self._packet(
            r, self.read(actor, r["doc"], r["version"], download=True)
        )
        observed = sink.lookup(i)
        with self.tx():
            r = self._proposal(actor, i)
            self.need(actor, r["doc"], "publish")
            if r["state"] != "unknown" or observed != sha(packet):
                fail(409, "No matching independent receipt")
            self.db.execute(
                "UPDATE proposals SET state='delivered',terminal=? WHERE id=?",
                (observed, i),
            )
            self.event("manual-reconciliation", r["doc"], actor)
            return {"receipt": observed}
