"""Small built-in deterministic tools. There is no code runner or network connector."""

import base64
import decimal
import io
import os
from contextlib import ExitStack

from central import Rejected, encode, ident, integer
from office_files import fail, finite, key, scalar, sha
from office_storage import Attachment, MAX_FILE, MAX_INLINE, private_dir, regular
from office_intake import approved_folder, fingerprint, selected_file

TOOL_FIELDS = {
    "head": {"doc"},
    "read": {"doc"},
    "search": {"project", "query"},
    "diff": {"doc", "left", "right"},
    "sum": {"values"},
}
TOOL_ACTION = {"head": "discover", "read": "read", "diff": "history"}
MAX_WORKSPACE = 2 * MAX_FILE
WORKSPACE_FROM = "FROM workspaces w LEFT JOIN workspace_objects o ON o.item=w.id"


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
            sig = row["source_signature"]
            if sig is None:
                return True
            return sig.startswith("drive:") and self.drive.visible(actor, sig)
        from central import Rejected

        try:
            return (
                self._workspace_signature(actor, row["task"]) == row["source_signature"]
            )
        except Rejected:
            return False

    def workspace_put(self, actor, title, body, ttl, nonce, task=None):
        if not isinstance(body, bytes):
            fail(400, "Invalid workspace item")
        if len(body) > MAX_FILE:
            fail(413, "File limit exceeded")
        if len(body) > MAX_INLINE:
            return self.workspace_stream(
                actor, title, io.BytesIO(body), ttl, nonce, task
            )
        return self._save_item(
            actor, title, ttl, nonce, task, body, sha(body), len(body)
        )

    def workspace_stream(
        self, actor, title, body, ttl, nonce, task=None, *, manifest=None
    ):
        scalar(title)
        ident(nonce)
        if not 1 <= finite(ttl) <= 86400:
            fail(400, "Invalid workspace item")
        with self.cv:
            initial = (
                self._workspace_signature(actor, task) if task is not None else None
            )
        with self.store.stage(body) as staged:
            return self._save_staged_item(
                actor, title, ttl, nonce, task, manifest, initial, staged
            )

    def _save_staged_item(
        self,
        actor,
        title,
        ttl,
        nonce,
        task,
        manifest,
        initial,
        staged,
        *,
        imported=False,
    ):
        if manifest is not None and encode(manifest) != encode(
            {
                "format": 1,
                "file": title,
                "size": staged.size,
                "sha256": staged.digest,
            }
        ):
            fail(409, "Content changed since inventory")
        if staged.size <= MAX_INLINE:
            with regular(staged.path) as f:
                data = f.read(staged.size + 1)
            if len(data) != staged.size or sha(data) != staged.digest:
                fail(503, "Workspace staging changed")
            return self._save_item(
                actor,
                title,
                ttl,
                nonce,
                task,
                data,
                staged.digest,
                staged.size,
                expected=initial,
                imported=imported,
            )
        with self._link_staged(staged) as (digest, size):
            return self._save_item(
                actor,
                title,
                ttl,
                nonce,
                task,
                None,
                digest,
                size,
                expected=initial,
                imported=imported,
            )

    def _save_item(
        self,
        actor,
        title,
        ttl,
        nonce,
        task,
        data,
        digest,
        size,
        *,
        expected=None,
        imported=False,
    ):
        scalar(title)
        if not 1 <= finite(ttl) <= 86400:
            fail(400, "Invalid workspace item")
        with self.tx():
            sig = self._workspace_signature(actor, task) if task is not None else None
            if expected is not None and expected != sig:
                fail(409, "Workspace source changed during upload")

            def save():
                self._check_workspace(actor, size)
                item = self._insert_workspace(
                    actor,
                    title,
                    data,
                    digest,
                    size,
                    self.now() + ttl,
                    task,
                    sig,
                    imported=imported,
                )
                return {"item": item}

            return self.remember(
                actor, "workspace.put", nonce, [title, digest, ttl, task], save
            )

    def _workspace_available(self, actor):
        used = self.one(
            "SELECT coalesce(sum(coalesce(o.size,length(w.bytes))),0) "
            + WORKSPACE_FROM
            + " WHERE w.owner=?",
            (actor,),
        )[0]
        return MAX_WORKSPACE - used

    def _check_workspace(self, actor, size):
        if size > self._workspace_available(actor):
            fail(429, "Workspace quota reached")

    def _insert_workspace(
        self,
        actor,
        title,
        data,
        digest,
        size,
        expires,
        task=None,
        sig=None,
        *,
        imported=False,
    ):
        # The caller holds the ledger transaction and charged the logical bytes.
        i = key()
        self.db.execute(
            "INSERT INTO workspaces VALUES(?,?,?,?,?,?,?)",
            (i, actor, task, title, data or b"", expires, sig),
        )
        if data is None:
            self.db.execute(
                "INSERT INTO workspace_objects VALUES(?,?,?)", (i, digest, size)
            )
        if imported:
            self.event("workspace-import", i, "local-operator")
        else:
            self.event("workspace-put", i, actor)
        return i

    def workspace(self, actor, before=None):
        with self.cv:
            sql = (
                "SELECT w.id,w.title,w.task,w.expires,w.source_signature,"
                "EXISTS(SELECT 1 FROM changes c WHERE c.kind='workspace-import' AND c.target=w.id) AS imported,"
                "coalesce(o.size,length(w.bytes)) AS size "
                + WORKSPACE_FROM
                + " WHERE w.owner=? AND w.expires>?"
            )
            args = [actor, self.now()]
            if before is not None:
                cursor = self.one(
                    "SELECT rowid,task,source_signature FROM workspaces WHERE id=? AND owner=? AND expires>?",
                    (ident(before), *args),
                )
                if cursor is None or not self._workspace_visible(actor, cursor):
                    fail()
                sql += " AND w.rowid<?"
                args.append(cursor["rowid"])
            page = []
            for r in self.db.execute(sql + " ORDER BY w.rowid DESC", args):
                if self._workspace_visible(actor, r):
                    entry = {
                        k: r[k] for k in ("id", "title", "task", "expires", "size")
                    }
                    if r["imported"]:
                        entry["origin"] = "local-operator"
                    elif r["task"] is None and r["source_signature"]:
                        entry["origin"] = "drive"
                    page.append(entry)
                    if len(page) == 100:
                        break
            return page

    def _item(self, actor, item):
        r = self.one(
            "SELECT w.*,o.blob,coalesce(o.size,length(w.bytes)) AS size "
            + WORKSPACE_FROM
            + " WHERE w.id=? AND w.owner=? AND w.expires>?",
            (ident(item), actor, self.now()),
        )
        if r is None or not self._workspace_visible(actor, r):
            fail()
        self._valid_until(r["expires"])
        return r

    def workspace_attachment(self, actor, item):
        with self.cv:
            r = self._item(actor, item)
            if r["blob"] is None:
                return bytes(r["bytes"])
            return Attachment(r["blob"], r["size"])

    def workspace_get(self, actor, item, *, max_bytes=MAX_FILE):
        source = self.workspace_attachment(actor, item)
        if isinstance(source, bytes):
            return source
        if source.size > max_bytes:
            fail(413, "Use binary workspace download")
        data = self.store.read(source.digest)
        if len(data) != source.size or self.workspace_attachment(actor, item) != source:
            fail(409, "Workspace source changed")
        return data

    def _draft_origin(self, actor, item, doc):
        row = self._item(actor, item)
        if row["task"] is None and row["source_signature"]:
            fail(403, "Source-scoped imports cannot become independent drafts")
        if row["task"] is not None:
            work, _ = self._work_info(row["task"])
            if work["doc"] != doc:
                fail(403, "Derived material belongs to its source document")
        return row

    def workspace_draft(self, actor, item, doc, parent, nonce):
        def validate():
            return self._draft_origin(actor, item, doc)

        if parent is not None:
            ident(parent)
        with self.cv:
            self.need(actor, doc, "edit")
            row = validate()
            epoch = self.one("SELECT epoch FROM docs WHERE id=?", (doc,))[0]
        source = "workspace:" + item
        if row["blob"] is None:
            return self.draft(
                actor,
                doc,
                io.BytesIO(row["bytes"]),
                parent,
                source,
                nonce,
                source_check=validate,
            )
        # The workspace already owns immutable bytes. Promote a verified
        # reference, then recheck the source and destination in the same write.
        with self.store.lock:
            with self.store.verified(row["blob"], row["size"]):
                pass
            return self._record_draft(
                actor,
                doc,
                parent,
                source,
                nonce,
                validate,
                row["blob"],
                row["size"],
                epoch,
            )

    def workspace_clear(self, actor, item, nonce):
        with self.tx():

            def save():
                # A desk copy has a scoped, previewed end-edit action. A
                # generic clear must not erase it, even with a known item ID.
                if self.one(
                    "SELECT 1 FROM workspaces WHERE id=? AND owner=? AND source_signature LIKE 'desk-copy:%'",
                    (item, actor),
                ):
                    fail()
                self.drive.clearing(actor, item)
                self.db.execute(
                    "DELETE FROM workspaces WHERE id=? AND owner=?", (item, actor)
                )
                self.event("workspace-clear", item, actor)
                return {"cleared": True}

            return self.remember(actor, "workspace.clear", nonce, [item], save)

    def clean_workspace(self):
        with self.tx():
            removed = self.db.execute(
                "DELETE FROM workspaces WHERE expires<=?", (self.now(),)
            ).rowcount
            if removed:
                # Expiry followed by deletion can leave the same number of
                # expired rows. Invalidate in-flight inline JSON responses too.
                self.event("workspace-expire", "workspaces", "local-operator")
            return removed

    def inventory(self, approved_root, name):
        with approved_folder(self.store, approved_root) as folder:
            return fingerprint(folder, name)

    def import_fixture(self, actor, approved_root, name, nonce, manifest=None):
        # Local operator chooses the root. No HTTP operation accepts filesystem paths.
        ident(nonce)
        with ExitStack() as stack:
            with (
                approved_folder(self.store, approved_root) as folder,
                selected_file(folder, name) as f,
            ):
                staged = stack.enter_context(self.store.stage(f))
            return self._save_staged_item(
                actor, name, 86400, nonce, None, manifest, None, staged, imported=True
            )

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
                    value = self.read(actor, doc, selected, max_bytes=32768).decode(
                        "utf-8"
                    )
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
            if r["bytes"] > MAX_INLINE:
                fail(413, "Fixture attachment exceeds the delivery budget")
            expiry = float(expiry)
            self._valid_until(expiry)
            data = [actor, doc, v, r["blob"], dest, purpose, body, expiry]
            data.extend(self._delivery_basis(actor, r, purpose))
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

    def _proposal(self, actor, i, *, reconciling=False):
        r = self.one("SELECT * FROM proposals WHERE id=? AND actor=?", (i, actor))
        if not r:
            fail()
        self.need(actor, r["doc"], "read", "download", "edit")
        if reconciling:
            if r["state"] != "unknown":
                fail(409, "No outstanding receipt")
            self.need(actor, r["doc"], "publish")
        # Only a managed plan grants historical lookup. Ordinary proposals
        # still require the live version and their original time window.
        historical = reconciling and self._plan(r["doc"]) is not None
        if not historical:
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
                    *self._delivery_basis(
                        actor, version, r["purpose"], historical=historical
                    ),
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
        attachment = self.read(
            actor, r["doc"], r["version"], download=True, max_bytes=MAX_INLINE
        )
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
            if self._plan(r["doc"]):
                duplicate = self.one(
                    """SELECT 1 FROM proposals WHERE doc=? AND
                       (state IN ('unknown','inflight') OR
                        (state='delivered' AND version=? AND dest=?))""",
                    (r["doc"], r["version"], r["dest"]),
                )
            else:
                # Retrying with a fresh approval or expiry carries the same
                # notice. Reserve it in the same transaction as the intent.
                duplicate = self.one(
                    """SELECT 1 FROM proposals WHERE doc=? AND version=?
                       AND actor=? AND dest=? AND purpose=? AND payload=?
                       AND state IN ('inflight','unknown','delivered') LIMIT 1""",
                    (
                        r["doc"],
                        r["version"],
                        actor,
                        r["dest"],
                        r["purpose"],
                        r["payload"],
                    ),
                )
            if duplicate:
                fail(409, "Matching delivery exists. Check its receipt")
            self.db.execute("UPDATE proposals SET state='inflight' WHERE id=?", (i,))
            self.event("dispatch", r["doc"], actor)
        # The durable intent prevents a second worker from sending. Reserve
        # these bytes against live evidence once more before handing them to
        # the local sink. Do not hold the writer lock across filesystem I/O.
        try:
            with self.cv:
                current = self._proposal(actor, i)
                self.need(actor, current["doc"], "publish")
                if current["state"] != "inflight" or current["digest"] != digest:
                    fail(409, "Dispatch changed")
                check = self._session_check.get()
                if check:
                    check(False)
        except Rejected:
            # This path has provably never entered submit. Once submit has
            # started, any failure still requires independent reconciliation.
            with self.tx(settlement=True):
                self.db.execute(
                    "UPDATE proposals SET state='not_submitted' WHERE id=? AND state='inflight'",
                    (i,),
                )
                self.event("dispatch.stopped", r["doc"], actor)
            raise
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
            r = self._proposal(actor, i, reconciling=True)
        packet = self._packet(
            r,
            self.read(
                actor, r["doc"], r["version"], download=True, max_bytes=MAX_INLINE
            ),
        )
        observed = sink.lookup(i)
        with self.tx():
            r = self._proposal(actor, i, reconciling=True)
            if observed != sha(packet):
                fail(409, "No matching independent receipt")
            self.db.execute(
                "UPDATE proposals SET state='delivered',terminal=? WHERE id=?",
                (observed, i),
            )
            self.event("manual-reconciliation", r["doc"], actor)
            return {"receipt": observed}
