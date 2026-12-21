"""Bound, read-only drive intake in the existing Office authority.

The trusted operator binds a scoped provider. Only pure reads, hash checks and
local parsing can resume. A job ID conveys no authority. No network operation,
document engine or staged write runs under the SQLite writer.
"""

from contextvars import ContextVar
from dataclasses import asdict
import io
import json

from central import Rejected, encode, ident
from office_files import fail, finite, key, sha
from office_intake import _basename
from office_wedrive import (
    CHUNK,
    Folder,
    Original,
    page_request,
    parse_page,
    read_request,
)


_LOCAL = object()
MAX_TRIES = 3
MAX_PAGES = 256
ACTIVE = ("page", "read", "assemble", "inspect")


class _Parts:
    """One verified, bounded chunk at a time, including after recovery."""

    def __init__(self, store, parts):
        self.store = store
        self.parts = iter(parts)
        self.position = 0
        self.buffer = io.BytesIO()

    def read(self, n):
        if data := self.buffer.read(n):
            return data
        part = next(self.parts, None)
        if part is None:
            return b""
        if part["offset"] != self.position:
            fail(409, "Missing transfer segment")
        data = self.store.read(part["blob"])
        if len(data) != part["bytes"] or not 0 < len(data) <= CHUNK:
            fail(409, "Invalid transfer segment")
        self.position += len(data)
        self.buffer = io.BytesIO(data)
        return self.buffer.read(n)


class Drive:
    def __init__(self, app):
        self.app = app
        # Reopen on a fresh process only after an independent current-right check.
        self.login = ContextVar("drive_login", default=_LOCAL)
        self.bound = set()
        self.busy = set()
        self.inspecting = None

    def authorize(self, token, folder, expires):
        """Trusted host only. Rebinding requires precisely the same live login,
        grant generation, scope, document version, policy and original expiry.
        """
        a = self.app
        folder.validate()
        channel = folder.channel()
        with a.tx():
            actor = a.identity(token)
            if a.staff.state(actor):
                link = a.staff.source(token, "wedrive", folder.company, folder.document)
                if link["subject"] != folder.userid:
                    fail(403, "No matching drive account")
            login = sha(token.encode())
            until = a.one("SELECT expires FROM auth WHERE token=?", (login,))[0]
            if actor != folder.employee or not a.now() < finite(expires) <= min(
                until, a.now() + 28800
            ):
                fail(403, "Invalid source authorization")
            version, epoch = a.erp._document(folder.document, folder.company)
            if expires > a.need(actor, folder.document, "read"):
                fail(403, "Grant exceeds document authority")
            a._valid_until(expires)
            prior = a.one(
                "SELECT * FROM drive_feeds WHERE channel=? ORDER BY generation DESC LIMIT 1",
                (channel,),
            )
            scope = encode(asdict(folder))
            if prior and prior["generation"] >= folder.generation:
                if prior["revoked"] or (login, scope, version, epoch, expires) != tuple(
                    prior[k] for k in ("login", "scope", "version", "epoch", "expires")
                ):
                    fail(409, "Use a new source grant")
                feed = prior["id"]
            else:
                if prior and not prior["revoked"]:
                    self._close(prior["id"])
                feed = key()
                a.db.execute(
                    """INSERT INTO drive_feeds(id,channel,generation,owner,login,scope,version,epoch,expires)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        feed,
                        channel,
                        folder.generation,
                        actor,
                        login,
                        scope,
                        version,
                        epoch,
                        expires,
                    ),
                )
            a.event("drive-authorize", feed, "local-operator")
        with a.cv:
            if prior and prior["id"] != feed:
                self.bound.discard(prior["id"])
            self.bound.add(feed)
        return feed

    def _access(self, actor, feed, *, issuer=None):
        a = self.app
        row = a.one(
            """SELECT f.* FROM drive_feeds f JOIN auth x
            ON x.token=f.login AND x.person=f.owner AND x.expires>=f.expires
            WHERE f.id=? AND f.owner=? AND f.revoked IS NULL AND f.expires>?""",
            (ident(feed), actor, a.now()),
        )
        if (
            row is None
            or feed not in self.bound
            or (self.login.get() if issuer is None else issuer)
            not in (_LOCAL, row["login"])
        ):
            fail()
        folder = Folder(**json.loads(row["scope"]))
        a.need(actor, folder.document, "read")
        a._valid_until(row["expires"])
        if a.erp._document(folder.document, folder.company) != (
            row["version"],
            row["epoch"],
        ):
            fail()
        return row, folder

    def _invalidate(self, run, reason="retired"):
        a = self.app
        row = a.one("SELECT * FROM drive_runs WHERE id=?", (run,))
        if not row or row["state"] in ("cancelled", "retired"):
            return
        rev = a.event("drive-" + reason, run, "local-operator")
        a.db.execute("DELETE FROM drive_parts WHERE run=?", (run,))
        a.db.execute("DELETE FROM workspaces WHERE id=?", (row["item"],))
        a.db.execute(
            "UPDATE drive_runs SET revision=?,state=?,item=NULL,report=NULL,cursor=NULL WHERE id=?",
            (rev, reason, run),
        )

    def _close(self, feed):
        a = self.app
        if not a.one(
            "SELECT 1 FROM drive_feeds WHERE id=? AND revoked IS NULL", (feed,)
        ):
            return
        rev = a.event("drive-revoke", feed, "local-operator")
        a.db.execute("UPDATE drive_feeds SET revoked=? WHERE id=?", (rev, feed))
        for row in a.db.execute(
            "SELECT id FROM drive_runs WHERE feed=? AND state NOT IN ('retired','cancelled')",
            (feed,),
        ).fetchall():
            self._invalidate(row["id"])
        a.db.execute("DELETE FROM drive_entries WHERE feed=?", (feed,))

    def withdraw(self, feed):
        """Owner notice, outside the employee request surface; can arrive late."""
        with self.app.tx():
            self._close(ident(feed))
        with self.app.cv:
            self.bound.discard(feed)

    def expire(self):
        """Local housekeeping. Do not expire a grant just because the host restarted."""
        a = self.app
        with a.tx():
            rows = a.db.execute(
                """SELECT f.id FROM drive_feeds f WHERE revoked IS NULL
                AND (expires<=? OR NOT EXISTS(SELECT 1 FROM auth x WHERE x.token=f.login)
                OR NOT EXISTS(SELECT 1 FROM versions v JOIN docs d ON v.doc=d.id
                    WHERE v.id=f.version AND d.head=f.version AND d.epoch=f.epoch))""",
                (a.now(),),
            ).fetchall()
            for r in rows:
                self._close(r[0])
        with a.cv:
            self.bound.difference_update(r[0] for r in rows)
        return len(rows)

    def scan(self, actor, feed, nonce):
        a = self.app
        with a.tx():
            f, folder = self._access(actor, feed)

            def begin():
                old = f["scan"] and a.one(
                    "SELECT state FROM drive_runs WHERE id=?", (f["scan"],)
                )
                if old and old["state"] == "page":
                    fail(409, "A scan is still open")
                run = key()
                ev = a.event("drive-scan", run, actor)
                a.db.execute(
                    "INSERT INTO drive_runs(id,feed,state,cursor,opened,revision) VALUES(?,?,'page',?,?,?)",
                    (run, feed, "0" if folder.mode == "directory" else "", ev, ev),
                )
                a.db.execute("UPDATE drive_feeds SET scan=? WHERE id=?", (run, feed))
                return {"run": run}

            return a.remember(actor, "drive.scan", nonce, [feed], begin)

    def _catalog(self, feed):
        scan = feed["scan"]
        if not self.app.one(
            "SELECT 1 FROM drive_runs WHERE id=? AND feed=? AND state='complete' AND remote IS NULL",
            (scan, feed["id"]),
        ):
            fail(409, "Inventory is not complete")
        return scan

    def catalog(self, actor, feed, scan, after=""):
        a = self.app
        with a.cv:
            f, folder = self._access(actor, feed)
            if (
                self._catalog(f) != ident(scan)
                or type(after) is not str
                or len(after) > 256
            ):
                fail(409, "Catalog changed")
            rows = a.db.execute(
                """SELECT remote,name,kind,bytes,edition,delta FROM drive_entries
                WHERE feed=? AND seen=? AND remote>? ORDER BY remote LIMIT 101""",
                (feed, scan, after),
            ).fetchall()
            return dict(
                scan=scan,
                coverage=folder.mode,
                not_seen=a.one(
                    "SELECT count(*) FROM drive_entries WHERE feed=? AND delta='not_seen'",
                    (feed,),
                )[0],
                entries=[dict(r) for r in rows[:100]],
                next=rows[99]["remote"] if len(rows) > 100 else None,
            )

    def _entry(self, f, remote):
        return self.app.one(
            "SELECT * FROM drive_entries WHERE feed=? AND seen=? AND remote=? AND kind='file'",
            (f["id"], self._catalog(f), remote),
        )

    def select(self, actor, feed, scan, original, nonce):
        """Operator-verified expected SHA-256 is independent of directory metadata."""
        original.validate()
        a = self.app
        with a.tx():
            f, folder = self._access(actor, feed)
            entry = self._entry(f, original.remote)
            if (
                folder.mode != "directory"
                or scan != f["scan"]
                or not entry
                or (entry["edition"], entry["bytes"])
                != (original.revision, original.size)
            ):
                fail(409, "Original is not in the approved directory version")
            _basename(entry["name"])

            def begin():
                old = a.one(
                    """SELECT * FROM drive_runs WHERE feed=? AND remote=?
                    AND state NOT IN ('cancelled','retired','blocked')""",
                    (feed, original.remote),
                )
                if old:
                    if (
                        old["pin"] == original.sha256
                        and old["edition"] == original.revision
                    ):
                        return {"run": old["id"]}
                    self._invalidate(old["id"])
                self._reserve(actor, original.size)
                run = key()
                ev = a.event("drive-select", run, actor)
                a.db.execute(
                    """INSERT INTO drive_runs(id,feed,remote,edition,pin,bytes,state,opened,revision)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        run,
                        feed,
                        original.remote,
                        original.revision,
                        original.sha256,
                        original.size,
                        "read",
                        ev,
                        ev,
                    ),
                )
                return {"run": run}

            reply = a.remember(
                actor, "drive.select", nonce, [feed, scan, asdict(original)], begin
            )
            if a.one("SELECT state FROM drive_runs WHERE id=?", (reply["run"],))[0] in (
                "cancelled",
                "retired",
                "blocked",
            ):
                fail(409, "Original request closed. Select again with a fresh nonce.")
            return reply

    def _reserve(self, actor, size):
        a = self.app
        reserved = a.one(
            """SELECT coalesce(sum(r.bytes),0),count(*) FROM drive_runs r
            JOIN drive_feeds f ON r.feed=f.id WHERE f.owner=? AND r.state IN ('read','assemble')""",
            (actor,),
        )
        if reserved[1] >= 64:
            fail(429, "Too many outstanding transfers")
        a._check_workspace(actor, size + reserved[0])

    def _job(self, actor, run, *, issuer=None):
        a = self.app
        row = a.one("SELECT * FROM drive_runs WHERE id=?", (ident(run),))
        if not row:
            fail()
        f, scope = self._access(actor, row["feed"], issuer=issuer)
        entry = None
        if row["remote"] and row["state"] not in ("cancelled", "retired", "blocked"):
            entry = self._entry(f, row["remote"])
            if (
                not entry
                or entry["edition"] != row["edition"]
                or entry["bytes"] != row["bytes"]
            ):
                fail()
        return row, f, scope, entry

    def expected_original(self, token, run):
        """Recover a trusted download's manifest without retaining an export path.

        A fresh process must first rebind the scoped feed. The expected digest
        is not an admission receipt and is not exposed on the employee API.
        """
        with self.app.cv:
            actor = self.app.identity(token)
            row, _, _, _ = self._job(actor, run, issuer=sha(token.encode()))
            if row["state"] != "read":
                fail(409, "No pending source read")
            return Original(row["remote"], row["edition"], row["bytes"], row["pin"])

    def visible(self, actor, signature):
        try:
            row, _, _, _ = self._job(actor, signature.split(":", 1)[1])
            return row["item"] is not None and row["state"] in ("inspect", "complete")
        except Rejected:
            return False

    def clearing(self, actor, item):
        r = self.app.one(
            """SELECT r.id,f.login FROM drive_runs r JOIN drive_feeds f ON r.feed=f.id
                 WHERE f.owner=? AND r.item=?""",
            (actor, item),
        )
        if r:
            if self.login.get() not in (_LOCAL, r["login"]):
                fail()
            self._invalidate(r[0], "cancelled")

    def cancel(self, actor, run, nonce):
        a = self.app
        with a.tx():
            r = a.one(
                """SELECT r.*,f.owner,f.login FROM drive_runs r JOIN drive_feeds f ON r.feed=f.id
                        WHERE r.id=? AND f.owner=?""",
                (ident(run), actor),
            )
            if not r or self.login.get() not in (_LOCAL, r["login"]):
                fail()

            def stop():
                if r["state"] == "complete" and r["remote"] is None:
                    fail(409, "Scan already sealed")
                self._invalidate(run, "cancelled")
                return {"cancelled": True}

            return a.remember(actor, "drive.cancel", nonce, [run], stop)

    def status(self, actor, run):
        with self.app.cv:
            r, f, scope, _ = self._job(actor, run)
            return dict(
                run=r["id"],
                scan=f["scan"],
                feed=r["feed"],
                coverage=scope.mode,
                state=r["state"],
                progress=r["progress"],
                unit="bytes" if r["remote"] else "pages",
                size=r["bytes"],
                step_attempts=r["tries"],
                error=r["error"],
                revision=r["revision"],
                item=r["item"],
                original_sha256=r["pin"] if r["item"] else None,
            )

    def mine(self, actor, before=None):
        with self.app.cv:
            cursor = 2**63 - 1
            if before is not None:
                row, _, _, _ = self._job(actor, before)
                cursor = row["opened"]
            items = []
            for row in self.app.db.execute(
                """SELECT r.id FROM drive_runs r JOIN drive_feeds f ON f.id=r.feed
                WHERE f.owner=? AND f.revoked IS NULL AND f.expires>? AND r.opened<?
                  AND r.state NOT IN ('retired','cancelled') ORDER BY r.opened DESC""",
                (actor, self.app.now(), cursor),
            ):
                try:
                    items.append(self.status(actor, row[0]))
                except Rejected:
                    continue
                if len(items) == 51:
                    break
            return dict(
                items=items[:50], before=items[49]["run"] if len(items) > 50 else None
            )

    def report(self, actor, run):
        with self.app.cv:
            r, _, _, _ = self._job(actor, run)
            if r["state"] != "complete" or not r["item"] or not r["report"]:
                fail()
            self.app._item(actor, r["item"])
            return json.loads(r["report"])

    def _claim(self, actor, run, reader, reviewer):
        a = self.app
        with a.tx():
            r, f, scope, entry = self._job(actor, run)
            state = r["state"]
            if state not in ACTIVE:
                return None
            if (state in ("read", "page") and reader is None) or (
                state == "inspect" and reviewer is None
            ):
                fail(503, "Trusted input adapter is missing")
            if r["tries"] >= MAX_TRIES:
                self._invalidate(run, "blocked")
                a.db.execute(
                    "UPDATE drive_runs SET error='retry-limit' WHERE id=?", (run,)
                )
                return None
            rev = a.event("drive-claim", run, actor)
            a.db.execute(
                "UPDATE drive_runs SET revision=?,tries=tries+1,error=NULL WHERE id=?",
                (rev, run),
            )
            parts = None
            if state == "assemble":
                parts = a.db.execute(
                    "SELECT * FROM drive_parts WHERE run=? ORDER BY offset", (run,)
                ).fetchall()
            return r, f, scope, entry, rev, parts

    def _current(self, actor, claim):
        before, feed, _, _, rev, _ = claim
        now, f, _, _ = self._job(actor, before["id"])
        if now["revision"] != rev or f["scan"] != feed["scan"]:
            fail(409, "Read superseded")
        return now

    def _failed(self, actor, claim, code, *, retry):
        a = self.app
        with a.tx():
            r = self._current(actor, claim)
            run = r["id"]
            if not retry or r["tries"] >= MAX_TRIES:
                self._invalidate(run, "blocked")
            ev = a.event("drive-error", run, actor)
            a.db.execute(
                "UPDATE drive_runs SET error=?,revision=? WHERE id=?", (code, ev, run)
            )

    def _save_page(self, r, next_cursor, entries, body_sha):
        a = self.app
        run, feed = r["id"], r["feed"]

        def visited(cursor):
            return a.one(
                "SELECT 1 FROM drive_pages WHERE run=? AND position=?",
                (run, sha(cursor.encode())),
            )

        if visited(r["cursor"]) or (
            next_cursor is not None
            and (
                r["progress"] + 1 >= MAX_PAGES
                or next_cursor == r["cursor"]
                or visited(next_cursor)
            )
        ):
            fail(409, "Cursor loop or inventory too large")
        a.db.execute(
            "INSERT INTO drive_pages VALUES(?,?,?)",
            (run, sha(r["cursor"].encode()), body_sha),
        )
        for e in entries:
            old = a.one(
                "SELECT * FROM drive_entries WHERE feed=? AND remote=?",
                (feed, e.remote),
            )
            if old and old["seen"] == run:
                fail(409, "Repeated object across pages")
            if e.removed:
                delta = "removed"
            elif not old or old["kind"] == "removed":
                delta = "new"
            elif old["delta"] == "not_seen":
                delta = "reappeared"
            elif old["edition"] == e.revision:
                delta = "same_metadata"
            else:
                delta = "changed"
            if delta != "same_metadata":
                for prior in a.db.execute(
                    """SELECT id FROM drive_runs WHERE feed=? AND remote=?
                        AND state NOT IN ('retired','cancelled')""",
                    (feed, e.remote),
                ).fetchall():
                    self._invalidate(prior[0])
            a.db.execute(
                """INSERT INTO drive_entries VALUES(?,?,?,?,?,?,?,?)
                           ON CONFLICT(feed,remote) DO UPDATE SET
                            seen=excluded.seen,name=excluded.name,kind=excluded.kind,
                            bytes=excluded.bytes,edition=excluded.edition,delta=excluded.delta""",
                (feed, e.remote, run, e.name, e.kind, e.size, e.revision, delta),
            )
        if next_cursor is None:
            # Absence is not a deletion signal. Invalidate reads but preserve
            # distinct missing evidence until explicitly listed again.
            for missing in a.db.execute(
                """SELECT j.id FROM drive_runs j
                      JOIN drive_entries d ON d.feed=j.feed AND d.remote=j.remote
                      WHERE j.feed=? AND d.seen<>? AND j.state NOT IN ('retired','cancelled')""",
                (feed, run),
            ).fetchall():
                self._invalidate(missing[0])
            a.db.execute(
                "UPDATE drive_entries SET delta='not_seen' WHERE feed=? AND seen<>? AND kind<>'removed'",
                (feed, run),
            )
        a.db.execute(
            "UPDATE drive_runs SET cursor=?,progress=progress+1 WHERE id=?",
            (next_cursor, run),
        )
        return "page" if next_cursor is not None else "complete"

    def _advance(self, r, state):
        a = self.app
        rev = a.event("drive-" + state, r["id"], "local-operator")
        a.db.execute(
            "UPDATE drive_runs SET revision=?,state=?,tries=0,error=NULL WHERE id=?",
            (rev, state, r["id"]),
        )

    def _save(self, actor, claim, stream, *, final, check_source=None):
        a = self.app
        job, feed, _, entry, _, _ = claim
        run = job["id"]
        with a.store.stage(stream) as staged:
            if final and (staged.digest != job["pin"] or staged.size != job["bytes"]):
                fail(409, "Whole-file verification failed")
            with (
                a._link_staged(staged) as (digest, size),
                a.tx(check_source=check_source),
            ):
                r = self._current(actor, claim)
                if final:
                    a._check_workspace(actor, size)
                    item = a._insert_workspace(
                        actor,
                        entry["name"],
                        None,
                        digest,
                        size,
                        feed["expires"],
                        sig="drive:" + run,
                    )
                    a.db.execute("UPDATE drive_runs SET item=? WHERE id=?", (item, run))
                    a.db.execute("DELETE FROM drive_parts WHERE run=?", (run,))
                    self._advance(r, "inspect")
                else:
                    offset = r["progress"]
                    if size != min(CHUNK, r["bytes"] - offset):
                        fail(409, "Transfer length changed")
                    a.db.execute(
                        "INSERT INTO drive_parts VALUES(?,?,?,?)",
                        (run, offset, digest, size),
                    )
                    a.db.execute(
                        "UPDATE drive_runs SET progress=progress+? WHERE id=?",
                        (size, run),
                    )
                    self._advance(
                        r, "assemble" if offset + size == r["bytes"] else "read"
                    )
                a.fault("drive-before-checkpoint")

    def _execute(self, actor, claim, reader, reviewer):
        a = self.app
        r, _, scope, entry, rev, parts = claim
        run = r["id"]
        if r["state"] == "page":
            request = page_request(scope, str(rev) + "." + run, r["cursor"])
            reply = reader(request)
            cursor, entries = parse_page(request, reply)
            with a.tx(check_source=reply.check_source):
                self._current(actor, claim)
                state = self._save_page(r, cursor, entries, sha(reply.body))
                self._advance(r, state)
                a.fault("drive-before-checkpoint")
        elif r["state"] == "read":
            pin = Original(r["remote"], r["edition"], r["bytes"], r["pin"])
            request = read_request(scope, str(rev) + "." + run, pin, r["progress"])
            reply = reader(request)
            block = reply.checked(request)
            if len(block) != min(r["bytes"] - r["progress"], CHUNK):
                raise ConnectionError("Incomplete source block")
            self._save(
                actor,
                claim,
                io.BytesIO(block),
                final=False,
                check_source=reply.check_source,
            )
        elif r["state"] == "assemble":
            self._save(actor, claim, _Parts(a.store, parts), final=True)
        elif r["state"] == "inspect":
            from office_documents import inspect_original

            with a.store.verified(r["pin"], r["bytes"]) as blocks:
                report = inspect_original(
                    reviewer, entry["name"], r["pin"], r["bytes"], blocks, store=a.store
                )
            with a.tx():
                self._current(actor, claim)
                a._item(actor, r["item"])
                a.db.execute(
                    "UPDATE drive_runs SET report=? WHERE id=?", (encode(report), run)
                )
                self._advance(r, "complete")
                a.fault("drive-before-checkpoint")

    def resume(
        self,
        actor,
        run,
        *,
        reader=None,
        reviewer=None,
        limit=64,
        expected_revision=None,
    ):
        """Allow fair scheduling by the embedder. Stop on the first interruption.

        The host can supply a later continuation under the same authorization.
        No retry loop, automatic network action or hidden background service.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_PAGES:
            fail(400, "Invalid work budget")
        state = self.status(actor, run)
        if expected_revision is not None and expected_revision != state["revision"]:
            fail(409, "Read changed before start")
        for _ in range(limit):
            if state["state"] not in ACTIVE:
                break
            if state["state"] == "inspect" and reviewer is None:
                break
            if state["state"] in ("read", "page") and reader is None:
                break
            state = self.step(
                actor,
                run,
                reader=reader,
                reviewer=reviewer,
                expected_revision=state["revision"],
            )
            if state["error"]:
                break
        return state

    def step(self, actor, run, *, reader=None, reviewer=None, expected_revision=None):
        """One page, one new chunk, one assembly or one bounded inspection.

        A claim is charged before the call. Only the current claim may publish.
        A failed connection can be retried by the host. A missing terminal
        receipt from an external write is never an input to this driver.
        """
        a = self.app
        ident(run)
        with a.cv:
            row, _, _, _ = self._job(actor, run)
            if expected_revision is not None and row["revision"] != expected_revision:
                fail(409, "Read changed before claim")
            if run in self.busy:
                fail(409, "Read already in progress")
            # Bound the resident parser cost without a second queue. A caller
            # that yields here spends no attempts and can pick up the same job.
            if row["state"] == "inspect":
                if self.inspecting is not None:
                    fail(429, "Document reader busy")
                self.inspecting = run
            self.busy.add(run)
        try:
            claim = self._claim(actor, run, reader, reviewer)
            if claim is not None:
                a.fault("drive-after-claim")
                # A committed claim is a crash checkpoint, never a capability.
                # Recheck immediately before invoking a trusted read port.
                with a.cv:
                    self._current(actor, claim)
                try:
                    self._execute(actor, claim, reader, reviewer)
                except PermissionError:
                    self.withdraw(claim[1]["id"])
                    fail(403, "Source no longer authorized")
                except OSError:
                    self._failed(actor, claim, "read-interrupted", retry=True)
                except Rejected as exc:
                    self._failed(
                        actor,
                        claim,
                        "verification-failed",
                        retry=exc.status in (429, 503, 507),
                    )
                    raise
                a.fault("drive-after-checkpoint")
            return self.status(actor, run)
        finally:
            with a.cv:
                self.busy.discard(run)
                if self.inspecting == run:
                    self.inspecting = None
