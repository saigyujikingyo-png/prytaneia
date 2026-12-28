"""Document authority and field-level responses. All mutations use Central's transaction."""

import difflib
import hashlib
import hmac
import json
import math
import os
import secrets
import time
import uuid
from contextlib import contextmanager

from central import Rejected, encode, ident
from office_storage import (
    Attachment,
    DIGEST,
    MAX_FILE,
    MAX_INLINE,
    fsync_dir,
    referenced_blobs,
)

ACTIONS = frozenset("discover read download edit publish grant history".split())
MAX_ACTIVE = 256


def key():
    return uuid.uuid4().hex


def fail(status=404, message="Resource unavailable"):
    raise Rejected(status, message)


def scalar(s, maximum=160):
    if not isinstance(s, str) or len(s) > maximum or not s.strip() or "\x00" in s:
        fail(400, "Invalid text")
    return s


def finite(n):
    if (
        type(n) not in (float, int)
        or (type(n) is int and not -(2**63) <= n < 2**63)
        or not math.isfinite(n)
    ):
        fail(400, "Invalid time")
    return n


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Files:
    def _revoke_claim(self, task, reason):
        claim = self.native_claims.get(task)
        if claim is None:
            return
        signal = claim[1]
        if self._pending_revocations is None:
            # An elapsed deadline observed by the worker loop needs no user command.
            signal.revoke(reason)
        else:
            self._pending_revocations.append((signal, reason))

    @contextmanager
    def tx(self, *, settlement=False, check_source=None):
        with self.cv:
            # Only recording the outcome of a previously committed send can
            # outlive the initiating session. No new effect is admitted here.
            check = None if settlement else self._session_check.get()
            if check:
                check(False)
            self.db.execute("BEGIN IMMEDIATE")
            pending = self._pending_revocations = []
            erp_revision = self.erp.serial
            self._write_deadline = math.inf
            try:
                yield
                self.fault("before_commit")
                if check_source is not None:
                    # Latest local owner signal, after staging and before publication.
                    # Must never perform network I/O while the writer is held.
                    check_source()
                if check:
                    check(True)
                if not settlement and self.erp.serial != erp_revision:
                    fail(409, "Source changed during transaction")
                if self.now() >= self._write_deadline:
                    fail(409, "Command authority or evidence expired")
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
            finally:
                self._pending_revocations = None
                self._write_deadline = None
            for signal, reason in pending:
                signal.revoke(reason)
            self.fault("after_commit")
            self.cv.notify_all()

    def one(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()

    def checkpoint(self):
        return self.one("SELECT coalesce(max(id),0) FROM changes")[0]

    def event(self, kind, target, actor):
        return self.db.execute(
            "INSERT INTO changes(kind,target,actor,at) VALUES(?,?,?,?)",
            (kind, target, actor, self.now()),
        ).lastrowid

    def _receipt(self, actor, op, nonce, data):
        ident(nonce)
        digest = sha(encode(data).encode())
        old = self.one(
            "SELECT digest,reply FROM receipts WHERE actor=? AND op=? AND nonce=?",
            (actor, op, nonce),
        )
        if old:
            if not hmac.compare_digest(digest, old[0]):
                fail(409, "Command identity conflict")
            return digest, json.loads(old[1])
        return digest, None

    def remember(self, actor, op, nonce, data, fn):
        digest, receipt = self._receipt(actor, op, nonce, data)
        if receipt is not None:
            return receipt
        result = fn()
        self.db.execute(
            "INSERT INTO receipts VALUES(?,?,?,?,?)",
            (actor, op, nonce, digest, encode(result)),
        )
        return result

    def member(self, actor, project):
        if not self.one(
            "SELECT 1 FROM members WHERE person=? AND project=?", (actor, project)
        ):
            fail()

    def _active_grant(self, actor, doc, action):
        # Independent grants are alternatives. Keep the longest valid one,
        # preferring an unbounded authorization over any fixed expiry.
        return self.one(
            """
        SELECT g.expires FROM docs d JOIN members m ON m.project=d.project
        JOIN grants g ON g.doc=d.id
        WHERE m.person=? AND d.id=? AND g.action=? AND (g.expires IS NULL OR g.expires>?)
        AND (g.whom='p:'||m.person OR g.whom IN
        (SELECT 'g:'||tm.team FROM team_members tm JOIN teams t ON t.id=tm.team
         WHERE tm.person=m.person AND t.project=d.project))
        ORDER BY g.expires IS NULL DESC, g.expires DESC LIMIT 1""",
            (actor, doc, action, self.now()),
        )

    def allowed(self, actor, doc, action):
        return self._active_grant(actor, doc, action) is not None

    def _valid_until(self, deadline):
        # Files.tx holds the sole writer lock. Track only time bounds used
        # to admit this command, never expiries on unrelated resources.
        if self._write_deadline is not None:
            self._write_deadline = min(self._write_deadline, deadline)

    def _grant_deadline(self, actor, doc, *actions):
        """Current rights only. A read while counting offers is not a write fence."""
        until = math.inf
        for action in actions:
            grant = self._active_grant(actor, doc, action)
            if grant is None:
                fail()
            if grant[0] is not None:
                until = min(until, grant[0])
        return until

    def need(self, actor, doc, *actions):
        until = self._grant_deadline(actor, doc, *actions)
        self._valid_until(until)
        return until

    def _require_unmanaged(self, person):
        if self.staff.state(person):
            fail(409, "Managed employee requires a staff plan")

    def seed(self, people, projects, groups=()):
        """Trusted offline provisioning, never an HTTP operation. Returns tokens only at creation."""
        tokens = {}
        with self.tx():
            for person in people:
                self.db.execute("INSERT INTO persons VALUES(?)", (ident(person),))
                tok = secrets.token_urlsafe(32)
                self.db.execute(
                    "INSERT INTO auth VALUES(?,?,?)",
                    (sha(tok.encode()), person, self.now() + 8 * 3600),
                )
                tokens[person] = tok
            for project, members in projects.items():
                self.db.execute("INSERT INTO projects VALUES(?)", (ident(project),))
                for p in members:
                    self._require_unmanaged(p)
                    self.db.execute("INSERT INTO members VALUES(?,?)", (p, project))
            for group, project, members in groups:
                self.db.execute(
                    "INSERT INTO teams VALUES(?,?)", (ident(group), project)
                )
                for p in members:
                    self.member(p, project)
                    self._require_unmanaged(p)
                    self.db.execute(
                        "INSERT INTO team_members(person,team) VALUES(?,?)", (p, group)
                    )
            self.event("provision", "operator", "operator")
        return tokens

    def rotate_token(self, person):
        ident(person)
        with self.tx():
            if not self.one("SELECT id FROM persons WHERE id=?", (person,)):
                fail()
            row = self.staff.state(person)
            if row and not row["active"]:
                fail(403, "Inactive account")
            self.db.execute("DELETE FROM auth WHERE person=?", (person,))
            token = secrets.token_urlsafe(32)
            self.db.execute(
                "INSERT INTO auth VALUES(?,?,?)",
                (sha(token.encode()), person, self.now() + 28800),
            )
            self.event("token-rotation", person, "local-operator")
            return token

    def identity(self, token):
        with self.cv:
            if not isinstance(token, str) or len(token) > 128:
                fail(401, "Authentication required")
            row = self.one(
                "SELECT person FROM auth WHERE token=? AND expires>?",
                (sha(token.encode()), self.now()),
            )
            if not row:
                fail(401, "Authentication required")
            return row[0]

    def _before_grant(self, doc, whom, action):
        """Observe the old authority before restoring access to existing work.

        A timer may lapse between sweeps, even during a running attempt. If the
        replacement hides that gap the old source signature would look current.
        Use the normal revision transition inside this same writer transaction.
        """
        if action not in ("read", "history"):
            return
        owners = self.db.execute(
            """SELECT DISTINCT t.owner
               FROM work w JOIN tasks t ON t.id=w.task JOIN docs d ON d.id=w.doc
               WHERE w.doc=? AND t.state NOT IN ('closed','expired','exhausted')
                 AND w.last_sig NOT IN ('blocked','waiting','expired')
                 AND (?='read' OR (w.selector='exact' AND w.pinned<>d.head))
                 AND (?='p:'||t.owner OR EXISTS (
                     SELECT 1 FROM team_members tm
                     WHERE tm.person=t.owner AND ?='g:'||tm.team))
               ORDER BY t.owner""",
            (doc, action, whom, whom),
        ).fetchall()
        for (owner,) in owners:
            prior = self._active_grant(owner, doc, action)
            if prior is None:
                self.reconcile(doc, self.checkpoint(), owner=owner)
            elif prior[0] is not None:
                # Reject an overlapping renewal if its last bridge to the old
                # authority expires before the final writer check.
                self._valid_until(prior[0])

    def _join_team(self, person, group, event):
        for doc, action in self.db.execute(
            """SELECT doc,action FROM grants WHERE whom=?
               AND action IN ('read','history') AND (expires IS NULL OR expires>?)""",
            ("g:" + group, self.now()),
        ).fetchall():
            self._before_grant(doc, "p:" + person, action)
        self.db.execute(
            "INSERT INTO team_members(person,team,joined) VALUES(?,?,?)",
            (person, group, event),
        )

    def _team_documents(self, group):
        rows = self.db.execute(
            """SELECT doc FROM grants WHERE whom=?
               UNION SELECT source FROM release_slots WHERE team=?
               UNION SELECT doc FROM release_plans WHERE reviewers=? OR recipients=?""",
            ("g:" + group, group, group, group),
        ).fetchall()
        return {r[0] for r in rows}

    def membership(self, operator, person, group, active):
        # Offline API only; operating-system access to the exclusive service is the operator boundary.
        if operator != "local-operator" or type(active) is not bool:
            fail(403, "Offline operator required")
        with self.tx():
            t = self.one("SELECT project FROM teams WHERE id=?", (group,))
            if not t:
                fail()
            self.member(person, t[0])
            if self._in_team(person, group) == active:
                return
            self._require_unmanaged(person)
            event = self.event("membership", group, operator)
            if active:
                self._join_team(person, group, event)
            else:
                self.db.execute(
                    "DELETE FROM team_members WHERE person=? AND team=?",
                    (person, group),
                )
            for d in sorted(self._team_documents(group)):
                self.db.execute("UPDATE docs SET epoch=epoch+1 WHERE id=?", (d,))
                self.reconcile(d, event, owner=person)

    def _new_document(self, actor, project, title):
        """Caller owns a transaction and has checked project membership."""
        doc = key()
        self.db.execute(
            "INSERT INTO docs(id,project,title) VALUES(?,?,?)", (doc, project, title)
        )
        self.db.executemany(
            "INSERT INTO grants(doc,whom,action) VALUES(?,?,?)",
            [(doc, "p:" + actor, action) for action in ACTIONS],
        )
        self.event("create", doc, actor)
        return {"doc": doc}

    def create(self, actor, project, title, nonce):
        title = scalar(title)
        with self.tx():
            self.member(actor, project)
            result = self.remember(
                actor,
                "create",
                nonce,
                [project, title],
                lambda: self._new_document(actor, project, title),
            )
            self.need(actor, result["doc"], "discover")
            return result

    def rule(self, actor, doc, whom, action, active, expires, nonce):
        if (
            not isinstance(action, str)
            or action not in ACTIONS
            or type(active) is not bool
            or not isinstance(whom, str)
            or whom[:2] not in ("p:", "g:")
        ):
            fail(400, "Invalid grant")
        ident(whom[2:])
        if expires is not None:
            finite(expires)
        with self.tx():
            until = self.need(actor, doc, "grant", action)
            project = self.one("SELECT project FROM docs WHERE id=?", (doc,))[0]
            if whom.startswith("p:"):
                self.member(whom[2:], project)
            elif not self.one(
                "SELECT 1 FROM teams WHERE id=? AND project=?", (whom[2:], project)
            ):
                fail()

            def save():
                if active:
                    if until < math.inf and (expires is None or expires > until):
                        fail(403, "Grant exceeds delegation lifetime")
                    if expires is not None:
                        if expires <= self.now():
                            fail(400, "Expiry has passed")
                        self._valid_until(expires)
                    self._before_grant(doc, whom, action)
                    self.db.execute(
                        "INSERT OR REPLACE INTO grants VALUES(?,?,?,?)",
                        (doc, whom, action, expires),
                    )
                else:
                    self.db.execute(
                        "DELETE FROM grants WHERE doc=? AND whom=? AND action=?",
                        (doc, whom, action),
                    )
                self.db.execute("UPDATE docs SET epoch=epoch+1 WHERE id=?", (doc,))
                e = self.event("policy", doc, actor)
                self.reconcile(doc, e)
                return {"recorded": True}

            return self.remember(
                actor, "grant", nonce, [doc, whom, action, active, expires], save
            )

    def request_access(self, actor, doc, action, nonce):
        if not isinstance(action, str) or action not in ACTIONS:
            fail(400, "Unknown action")
        ident(doc)
        with self.tx():

            def save():
                # Identical receipt for unknown, foreign-project and genuine targets.
                d = self.one("SELECT project FROM docs WHERE id=?", (doc,))
                if d and self.one(
                    "SELECT 1 FROM members WHERE person=? AND project=?", (actor, d[0])
                ):
                    self.db.execute(
                        "INSERT INTO requests VALUES(?,?,?,?,?)",
                        (key(), doc, actor, action, "pending"),
                    )
                    self.event("request", doc, actor)
                return {"submitted": True}

            return self.remember(actor, "access.request", nonce, [doc, action], save)

    def requests(self, actor, doc):
        with self.cv:
            self.need(actor, doc, "grant")
            return [
                dict(r)
                for r in self.db.execute(
                    "SELECT id,actor,action,state FROM requests WHERE doc=? ORDER BY rowid DESC LIMIT 100",
                    (doc,),
                )
            ]

    def decide(self, actor, doc, request, approve, nonce):
        if type(approve) is not bool:
            fail(400, "Expected decision")
        with self.tx():
            self.need(actor, doc, "grant")
            r = self.one("SELECT * FROM requests WHERE id=? AND doc=?", (request, doc))
            if not r:
                fail()
            until = self.need(actor, doc, "grant", r["action"])

            def save():
                if r["state"] != "pending":
                    fail(409, "Request already decided")
                if approve:
                    exp = min(self.now() + 86400, until)
                    self._valid_until(exp)
                    self._before_grant(doc, "p:" + r["actor"], r["action"])
                    # A short approval must not reduce a stronger direct grant.
                    changed = self.db.execute(
                        """INSERT INTO grants VALUES(?,?,?,?)
                        ON CONFLICT(doc,whom,action) DO UPDATE SET expires=excluded.expires
                        WHERE grants.expires IS NOT NULL AND grants.expires < excluded.expires""",
                        (doc, "p:" + r["actor"], r["action"], exp),
                    ).rowcount
                    if changed:
                        self.db.execute(
                            "UPDATE docs SET epoch=epoch+1 WHERE id=?", (doc,)
                        )
                self.db.execute(
                    "UPDATE requests SET state=? WHERE id=?",
                    ("approved" if approve else "declined", request),
                )
                e = self.event("decision", doc, actor)
                self.reconcile(doc, e)
                return {"approved": approve}

            return self.remember(
                actor, "access.decide", nonce, [doc, request, approve], save
            )

    def listing(self, actor, project, query=""):
        if not isinstance(query, str) or len(query) > 200:
            fail(400, "Invalid query")
        with self.cv:
            self.member(actor, project)
            rows = self.db.execute(
                "SELECT id,title,head FROM docs WHERE project=? ORDER BY id", (project,)
            )
            return [
                dict(r)
                for r in rows
                if self.allowed(actor, r["id"], "discover")
                and query.casefold() in r["title"].casefold()
            ][:100]

    @contextmanager
    def _link_staged(self, staged):
        # Keep the object writer lock through commit. A nonce replay, rejected
        # quota or stale parent need not leave 250 MiB behind. An exception
        # after commit must never remove a now-referenced object.
        with self.store.lock:
            target = self.store.path(staged.digest)
            fresh = not os.path.lexists(target)
            try:
                yield self.store.install(staged)
            finally:
                if fresh and target.is_file():
                    with self.cv:
                        live = self.one(
                            """SELECT 1 FROM versions WHERE blob=?
                               UNION ALL SELECT 1 FROM workspace_objects WHERE blob=?
                               UNION ALL SELECT 1 FROM drive_parts WHERE blob=?
                               UNION ALL SELECT 1 FROM archive_assets a JOIN archive_batches b ON b.id=a.batch
                               WHERE a.blob=? AND a.received IS NOT NULL AND b.state<>'abandoned'
                               LIMIT 1""",
                            (staged.digest,)*4,
                        )
                        if not live and self.one(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='form_v1'"
                        ):
                            live = self.one(
                                "SELECT 1 FROM form_v1 WHERE blob=? LIMIT 1",
                                (staged.digest,),
                            )
                    if not live:
                        self.store.discard(target)
                        fsync_dir(self.store.objects)

    def draft(self, actor, doc, stream, parent, source, nonce, *, source_check=None):
        source = scalar(source)
        if parent is not None:
            ident(parent)
        if source.startswith("merge:"):
            fail(400, "Merge origins are assigned by the service")
        if source.startswith("workspace:") != (source_check is not None):
            fail(400, "Workspace origins are assigned by the service")
        with self.cv:
            self.need(actor, doc, "edit")
            epoch = self.one("SELECT epoch FROM docs WHERE id=?", (doc,))[0]
        ident(nonce)
        with (
            self.store.stage(stream) as staged,
            self._link_staged(staged) as (digest, size),
        ):
            return self._record_draft(
                actor, doc, parent, source, nonce, source_check, digest, size, epoch
            )

    def _record_draft(
        self, actor, doc, parent, source, nonce, source_check, digest, size, epoch
    ):
        # The object lock covers the transition from installed bytes to a durable reference.
        with self.tx():
            self.need(actor, doc, "edit")
            if epoch != self.one("SELECT epoch FROM docs WHERE id=?", (doc,))[0]:
                fail(409, "Document policy changed during upload")
            origin = source_check() if source_check is not None else None
            if origin is not None and (
                (origin["blob"] or sha(origin["bytes"])) != digest
                or origin["size"] != size
            ):
                fail(409, "Workspace contents changed")

            def save():
                return self._insert_draft(
                    actor, doc, parent, source, digest, size, origin
                )

            return self.remember(
                actor, "draft", nonce, [doc, parent, source, digest, size], save
            )

    def _check_library(self, doc, gate):
        # Opt-in shelves use restricted release authority. The generic editor,
        # review, restore and publish verbs cannot bypass their desk checks.
        if self.one("SELECT 1 FROM receipts WHERE actor='@library' AND op='shelf.doc' AND nonce=?", (doc,)):
            if gate is None:
                fail(409, "Use the reviewed library workflow")
            gate()

    def _insert_draft(self, actor, doc, parent, source, digest, size, origin, *, _gate=None):
        """The caller has verified the live source, object and policy in this write."""
        self._check_library(doc, _gate)
        self.need(actor, doc, "edit")
        if self.one("SELECT head FROM docs WHERE id=?", (doc,))[0] != parent:
            fail(409, "Formal head changed")
        if self.one("SELECT count(*) FROM versions WHERE doc=?", (doc,))[0] >= 4096:
            fail(429, "Version budget reached")
        v = key()
        self.db.execute(
            "INSERT INTO versions VALUES(?,?,?,?,?,?,?,?,?)",
            (
                v,
                doc,
                parent,
                source,
                actor,
                "draft",
                digest,
                size,
                self.now(),
            ),
        )
        if origin is not None:
            self.db.execute(
                "INSERT INTO draft_basis VALUES(?,?,?)",
                (v, origin["task"], origin["source_signature"]),
            )
        self.event("draft", doc, actor)
        return {"draft": v}

    def _current_draft(self, actor, row):
        if not row["source"].startswith("workspace:"):
            return True
        basis = self.one(
            "SELECT task,source_signature FROM draft_basis WHERE draft=?", (row["id"],)
        )
        if basis is None:
            # Pre-upgrade workspace reference whose origin could not be proven.
            return False
        if basis["task"] is None:
            return True
        try:
            signature = self._workspace_signature(row["author"], basis["task"])
        except Rejected:
            return False
        w, _ = self._work_info(basis["task"])
        if w["doc"] != row["doc"] or signature != basis["source_signature"]:
            return False
        if (
            w["selector"] == "exact"
            and w["pinned"]
            != self.one("SELECT head FROM docs WHERE id=?", (w["doc"],))[0]
        ):
            # A reviewer also needs history permission for historical evidence.
            self.need(actor, row["doc"], "history")
        return True

    def version(self, actor, doc, v=None, *, download=False):
        self.need(actor, doc, "download" if download else "read")
        head = self.one("SELECT head FROM docs WHERE id=?", (doc,))[0]
        v = head if v is None else ident(v)
        r = self.one("SELECT * FROM versions WHERE id=? AND doc=?", (v, doc))
        if not r:
            fail()
        if r["kind"] == "draft":
            if not (
                (r["author"] == actor and self.allowed(actor, doc, "edit"))
                or self.allowed(actor, doc, "publish")
            ) or not self._current_draft(actor, r):
                fail()
        elif v != head:
            self.need(actor, doc, "history")
        return r

    def attachment(self, actor, doc, v=None):
        with self.cv:
            r = self.version(actor, doc, v, download=True)
            epoch, head = self.one("SELECT epoch,head FROM docs WHERE id=?", (doc,))
            # This service holds one exclusive SQLite connection. Only a
            # formal head has exactly one timed dependency, its download grant.
            unchanged = None
            if r["kind"] in ("published", "restore") and r["id"] == head:
                until = self.need(actor, doc, "download")
                unchanged = (self.db.total_changes, until)
            return Attachment(r["blob"], r["bytes"], (r["id"], epoch), unchanged)

    def read(self, actor, doc, v=None, *, download=False, max_bytes=MAX_FILE):
        with self.cv:
            r = self.version(actor, doc, v, download=download)
            if r["bytes"] > max_bytes:
                fail(413, "Content exceeds inline budget. Use authorized download.")
            blob, version = r["blob"], r["id"]
        data = self.store.read(blob)
        if len(data) != r["bytes"]:
            fail(503, "Object size mismatch")
        with self.cv:
            current = self.version(actor, doc, v, download=download)
            if current["id"] != version:
                fail(409, "Latest version changed during read")
        return data

    def history(self, actor, doc):
        with self.cv:
            self.need(actor, doc, "read", "history")
            rows = self.db.execute(
                "SELECT id,parent,source,author,kind,created FROM versions WHERE doc=? ORDER BY rowid DESC LIMIT 200",
                (doc,),
            )
            visible = []
            for r in rows:
                if r["kind"] == "draft":
                    try:
                        self.version(actor, doc, r["id"])
                    except Rejected:
                        continue
                visible.append(dict(r))
            return visible

    def review(self, actor, doc, draft, nonce, *, basis=None, assignment=None, _gate=None):
        ident(draft)
        with self.tx():
            self._check_library(doc, _gate)
            self.need(actor, doc, "read", "publish")
            r = self.version(actor, doc, draft)
            if r["kind"] != "draft":
                fail()

            def save():
                if assignment is not None:
                    self._assigned_review(actor, assignment, doc, draft, basis)
                self.db.execute(
                    "INSERT OR IGNORE INTO reviews VALUES(?,?,?)",
                    (draft, actor, self.now()),
                )
                self._review_evidence(actor, doc, draft, basis)
                event = self.event("review", doc, actor)
                self.db.execute(
                    """UPDATE review_assignments
                    SET stage=CASE WHEN id=? THEN 'reviewed' ELSE 'superseded' END,
                        revision=? WHERE draft=? AND stage IN ('invited','accepted')""",
                    (assignment, event, draft),
                )
                return {"reviewed": draft}

            command = [doc, draft] if basis is None else [doc, draft, basis]
            if assignment is not None:
                command.append({"assignment": ident(assignment)})
            return self.remember(actor, "review", nonce, command, save)

    def publish(self, actor, doc, v, expected, nonce, *, restore=False, impact=None, _gate=None):
        ident(v)
        if expected is not None:
            ident(expected)
        op = "restore" if restore else "publish"
        command = [doc, v, expected]
        if impact is not None:
            if restore or not isinstance(impact, str) or not DIGEST.fullmatch(impact):
                fail(400, "Expected a publication impact pin")
            command.append({"impact": impact})

        def authorize():
            self.need(actor, doc, "read", "publish")
            if restore:
                self.need(actor, doc, "history")
            _, settled = self._receipt(actor, op, nonce, command)
            if settled is not None:
                # The successful publication may itself have superseded the
                # source task. Authorize the published result, not a stale draft.
                self.version(actor, doc, settled["version"])
            return settled

        with self.cv:
            settled = authorize()
            if settled is not None:
                return settled
            r = self.version(actor, doc, v)
        # Verify immutable bytes before entering the DB transaction.
        verified = None
        if r["bytes"] <= MAX_INLINE:
            verified = self.store.read(r["blob"])
            if len(verified) != r["bytes"]:
                fail(503, "Object size mismatch")
        else:
            with self.store.verified(r["blob"], r["bytes"]):
                pass
        with self.tx():
            self._check_library(doc, _gate)
            settled = authorize()
            if settled is not None:
                return settled
            r = self.version(actor, doc, v)

            def save():
                head = self.one("SELECT head FROM docs WHERE id=?", (doc,))[0]
                if head != expected or (not restore and r["parent"] != head):
                    fail(409, "Formal head changed")
                if restore and r["kind"] == "draft":
                    fail(409, "Restore requires a published version")
                if not restore and (
                    r["kind"] != "draft"
                    or not self.one("SELECT 1 FROM reviews WHERE draft=?", (v,))
                ):
                    fail(409, "Review required")
                if impact is not None:
                    current = self._impact(actor, doc, r, verified, writing=True)
                    if current["pin"] != impact:
                        fail(409, "Visible uses changed. Refresh the impact preview")
                self._publication_guard(actor, doc, v, restore)
                new = key()
                self.db.execute(
                    "INSERT INTO versions VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        new,
                        doc,
                        head,
                        v,
                        actor,
                        "restore" if restore else "published",
                        r["blob"],
                        r["bytes"],
                        self.now(),
                    ),
                )
                e = self.event("publish", doc, actor)
                self._check_record_publication(doc, new, e, verified, restore)
                self.db.execute("UPDATE docs SET head=? WHERE id=?", (new, doc))
                self.reconcile(doc, e)
                return {"version": new}

            return self.remember(actor, op, nonce, command, save)

    def diff(self, actor, doc, left, right):
        ident(left)
        ident(right)
        with self.cv:
            rows = [self.version(actor, doc, v) for v in (left, right)]
        if any(r["bytes"] > MAX_INLINE for r in rows):
            for r in rows:
                with self.store.verified(r["blob"], r["bytes"]):
                    pass
            with self.cv:
                self.version(actor, doc, left)
                self.version(actor, doc, right)
            return {"type": "binary", "equal": rows[0]["blob"] == rows[1]["blob"]}
        a = self.read(actor, doc, left)
        b = self.read(actor, doc, right)
        try:
            if b"\x00" in a + b:
                raise UnicodeError()
            result = {
                "type": "text",
                "lines": list(
                    difflib.unified_diff(
                        a.decode().splitlines()[:300],
                        b.decode().splitlines()[:300],
                        n=2,
                    )
                )[:300],
                "limited": True,
            }
        except UnicodeError:
            result = {"type": "binary", "equal": a == b}
        with self.cv:
            self.version(actor, doc, left)
            self.version(actor, doc, right)
        return result

    def collect_orphans(self, grace=3600):
        if finite(grace) < 60:
            fail(400, "Minimum grace is 60 seconds")
        from office_collection_store import PROJECTS, references

        with self.store.lock, self.cv:
            stores = [(self.store, referenced_blobs(self.db))]
            collections = references(self.db)
            for project in PROJECTS:
                if (self.store.root / "collections" / project).exists():
                    stores.append((self.collection_store(project),
                                   {key for p, key, _ in collections if p == project}))
            removed = 0
            for store, keep in stores:
                for directory in (store.objects, store.staging):
                    for path in directory.iterdir():
                        if (
                            path not in store.active_staging
                            and path.name not in keep
                            and time.time() - path.lstat().st_mtime >= grace
                        ):
                            if directory == store.objects:
                                store.discard(path)
                            else:
                                path.unlink()
                            removed += 1
            return removed
