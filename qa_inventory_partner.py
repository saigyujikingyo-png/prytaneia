"""A disposable *provider-owned* synthetic store for the interoperability test.

These tables belong only to this fixture. No Office tables, employee
credentials, business connections, external endpoints or long-lived secrets.
"""

from contextlib import closing, contextmanager
from dataclasses import asdict
import json
import secrets
import sqlite3
import time

from central import encode
from office_files import sha
from office_inventory_source import Authority, GroupRight, Observation, Permit, bind


def _present(row):
    if not row:
        raise PermissionError("Missing source record")
    return row


class Book:
    """One fixture with independent employee rights and a common withdrawal log."""

    def __init__(self, path, *, clock=time.time):
        self.path = path
        self.clock = clock

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def create(self, right, body):
        self.path.touch(mode=0o600, exist_ok=False)
        with self.transaction() as db:
            db.execute(
                "CREATE TABLE source(id INTEGER PRIMARY KEY, authority TEXT, revision INTEGER, body BLOB)"
            )
            db.execute(
                "INSERT INTO source VALUES(1,?,1,?)", (encode(asdict(right)), body)
            )
            db.execute("""CREATE TABLE leases(
                token_hash TEXT PRIMARY KEY, attempt TEXT UNIQUE, handle TEXT UNIQUE,
                permit TEXT, source INTEGER NOT NULL, spent INTEGER DEFAULT 0,
                withdrawal INTEGER UNIQUE CHECK(withdrawal>0))""")
            db.execute("""CREATE TABLE observations(
                attempt TEXT PRIMARY KEY, revision INTEGER, response_hash TEXT,
                seen REAL, valid REAL, confirmed INTEGER DEFAULT 0)""")
            db.execute(
                "CREATE TABLE consents(handle TEXT PRIMARY KEY, approval TEXT NOT NULL)"
            )

    @staticmethod
    def _withdraw(db, handles):
        # Store the position on the lease itself. BEGIN IMMEDIATE serializes
        # writers. If this fails the stock or rights change rolls back too.
        position = db.execute("SELECT count(withdrawal) FROM leases").fetchone()[0]
        for handle in handles:
            position += 1
            _present(
                db.execute(
                    "UPDATE leases SET withdrawal=? WHERE handle=? AND withdrawal IS NULL",
                    (position, handle),
                ).rowcount
            )

    def change(self, body, *, source=1):
        with self.transaction() as db:
            _present(
                db.execute(
                    "UPDATE source SET revision=revision+1, body=? WHERE id=?",
                    (body, source),
                ).rowcount
            )
            rows = db.execute(
                """SELECT handle FROM leases JOIN observations USING(attempt)
                WHERE source=? AND confirmed AND withdrawal IS NULL ORDER BY leases.rowid""",
                (source,),
            ).fetchall()
            self._withdraw(db, [handle for (handle,) in rows])

    def authorize(self, right, *, source=1):
        replacement = encode(asdict(right)) if right else None
        with self.transaction() as db:
            if (
                _present(
                    db.execute(
                        "SELECT authority FROM source WHERE id=?", (source,)
                    ).fetchone()
                )[0]
                == replacement
            ):
                return
            db.execute(
                "UPDATE source SET authority=? WHERE id=?", (replacement, source)
            )
            rows = db.execute(
                "SELECT handle FROM leases WHERE source=? AND withdrawal IS NULL ORDER BY rowid",
                (source,),
            ).fetchall()
            self._withdraw(db, [handle for (handle,) in rows])

    def revoke(self, handle):
        with self.transaction() as db:
            row = db.execute(
                "SELECT withdrawal FROM leases WHERE handle=?", (handle,)
            ).fetchone()
            if _present(row)[0] is None:
                self._withdraw(db, [handle])

    def withdrawals(self):
        """Replay the committed order, including after an owner restart."""
        with self.transaction() as db:
            rows = db.execute("""SELECT withdrawal, handle FROM leases
                WHERE withdrawal IS NOT NULL ORDER BY withdrawal""").fetchall()
        _present(all(n == expected for expected, (n, _) in enumerate(rows, 1)))
        return [handle for _, handle in rows]

    @staticmethod
    def _current(db, source=1):
        raw = _present(
            db.execute("SELECT authority FROM source WHERE id=?", (source,)).fetchone()
        )[0]
        return Authority(**json.loads(_present(raw)))

    @staticmethod
    def _group(db, handle, source):
        row = db.execute(
            "SELECT approval FROM consents WHERE handle=?", (handle,)
        ).fetchone()
        if not row:
            return None
        group = GroupRight(**json.loads(row[0]))
        revision = db.execute(
            "SELECT revision FROM source WHERE id=?", (source,)
        ).fetchone()
        _present(_present(revision)[0] == group.revision)
        return group

    def issue(self, fields, *, source=1):
        """After caller authentication. Duplicate attempts and handles are terminal."""
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            permit = bind(
                self._current(db, source),
                fields,
                now=self.clock(),
                group_for=lambda handle: self._group(db, handle, source),
            )
            try:
                db.execute(
                    "INSERT INTO leases(token_hash,attempt,handle,permit,source) VALUES(?,?,?,?,?)",
                    (
                        sha(token.encode()),
                        permit.attempt,
                        permit.inventory_scope,
                        encode(asdict(permit)),
                        source,
                    ),
                )
            except sqlite3.IntegrityError:
                raise PermissionError("Duplicate lease") from None
        return dict(**permit.claims(), access_token=token)

    def packet(self, grant, revision):
        raise PermissionError("No synthetic plan enabled")

    def read(self, token, method, path, body, *, after_claim=None):
        # COMMIT before consulting stock. A crash or invalid body burns this use.
        credential = sha(token.encode())
        with self.transaction() as db:
            _present(
                db.execute(
                    "UPDATE leases SET spent=1 WHERE token_hash=? AND spent=0 AND withdrawal IS NULL",
                    (credential,),
                ).rowcount
            )
        if after_claim:
            after_claim()
        with self.transaction() as db:
            row = db.execute(
                "SELECT permit,source FROM leases WHERE token_hash=? AND spent=1 AND withdrawal IS NULL",
                (credential,),
            ).fetchone()
            grant = Permit(**json.loads(_present(row)[0]))
            current = self._current(db, row[1])
            group = self._group(db, grant.inventory_scope, row[1])
            grant.question(current, method, path, body, now=self.clock(), group=group)
            revision, raw = db.execute(
                "SELECT revision,body FROM source WHERE id=?", (row[-1],)
            ).fetchone()
            now = self.clock()
            event = grant.observe(
                current,
                body,
                raw,
                revision=revision,
                now=now,
                valid_until=min(grant.expires - 1, now + 30),
                group=group,
            )
            db.execute(
                "INSERT INTO observations VALUES(?,?,?,?,?,0)",
                (
                    grant.attempt,
                    revision,
                    event.response_sha256,
                    event.recorded,
                    event.valid_until,
                ),
            )
            if grant.joint or grant.schedule:
                return raw, revision, sha(encode(self.packet(grant, revision)).encode())
        return raw, revision

    def verify(self, fields):
        # Reopen the committed source. No expected digest, version or stock
        # answer may come from the client or the serving connection.
        with self.transaction() as db:
            row = db.execute(
                """SELECT l.permit, o.revision,o.response_hash,o.seen,o.valid,l.source
                     FROM leases l JOIN observations o USING(attempt)
                    WHERE l.attempt=? AND l.spent AND l.withdrawal IS NULL AND NOT o.confirmed""",
                (fields.get("attempt"),),
            ).fetchone()
            permit = Permit(**json.loads(_present(row)[0]))
            observed = Observation(permit, *row[1:5])
            current = self._current(db, row[-1])
            revision, raw = db.execute(
                "SELECT revision,body FROM source WHERE id=?", (row[-1],)
            ).fetchone()
            proof = observed.proof(
                current,
                fields,
                now=self.clock(),
                current_revision=revision,
                group=self._group(db, permit.inventory_scope, row[-1]),
                plan=self.packet(permit, revision)
                if permit.joint or permit.schedule
                else None,
            )
            _present(sha(raw) == proof["response_sha256"])
            db.execute(
                "UPDATE observations SET confirmed=1 WHERE attempt=?", (permit.attempt,)
            )
        return proof

    def counts(self):
        with self.transaction() as db:
            issued, spent, revoked = db.execute(
                "SELECT count(*),total(spent),count(withdrawal) FROM leases"
            ).fetchone()
            recorded, verified = db.execute(
                "SELECT count(*),total(confirmed) FROM observations"
            ).fetchone()
        return dict(
            issued=issued,
            spent=int(spent),
            revoked=int(revoked),
            recorded=recorded,
            verified=int(verified),
        )
