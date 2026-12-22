"""A disposable *provider-owned* synthetic store for the interoperability test.

The three tables below belong only to this fixture. No Office tables, employee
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
from office_inventory_source import Authority, Observation, Permit, bind


def _present(row):
    if not row:
        raise PermissionError("Missing source record")
    return row


class Book:
    """One synthetic employee, one approved query and one stock revision stream."""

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
                permit TEXT, spent INTEGER DEFAULT 0,
                withdrawal INTEGER UNIQUE CHECK(withdrawal>0))""")
            db.execute("""CREATE TABLE observations(
                attempt TEXT PRIMARY KEY, revision INTEGER, response_hash TEXT,
                seen REAL, valid REAL, confirmed INTEGER DEFAULT 0)""")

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

    def change(self, body):
        with self.transaction() as db:
            db.execute("UPDATE source SET revision=revision+1, body=?", (body,))
            rows = db.execute("""SELECT handle FROM leases JOIN observations USING(attempt)
                WHERE confirmed AND withdrawal IS NULL ORDER BY leases.rowid""").fetchall()
            self._withdraw(db, [handle for (handle,) in rows])

    def authorize(self, right):
        replacement = encode(asdict(right)) if right else None
        with self.transaction() as db:
            if db.execute("SELECT authority FROM source").fetchone()[0] == replacement:
                return
            db.execute("UPDATE source SET authority=?", (replacement,))
            rows = db.execute(
                "SELECT handle FROM leases WHERE withdrawal IS NULL ORDER BY rowid"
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
    def _current(db):
        raw = db.execute("SELECT authority FROM source").fetchone()[0]
        return Authority(**json.loads(_present(raw)))

    def issue(self, fields):
        """After caller authentication. Duplicate attempts and handles are terminal."""
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            permit = bind(self._current(db), fields, now=self.clock())
            try:
                db.execute(
                    "INSERT INTO leases(token_hash,attempt,handle,permit) VALUES(?,?,?,?)",
                    (
                        sha(token.encode()),
                        permit.attempt,
                        permit.inventory_scope,
                        encode(asdict(permit)),
                    ),
                )
            except sqlite3.IntegrityError:
                raise PermissionError("Duplicate lease") from None
        return dict(**permit.claims(), access_token=token)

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
                "SELECT permit FROM leases WHERE token_hash=? AND spent=1 AND withdrawal IS NULL",
                (credential,),
            ).fetchone()
            grant = Permit(**json.loads(_present(row)[0]))
            grant.question(self._current(db), method, path, body, now=self.clock())
            revision, raw = db.execute("SELECT revision,body FROM source").fetchone()
            now = self.clock()
            event = grant.observe(
                self._current(db),
                body,
                raw,
                revision=revision,
                now=now,
                valid_until=min(grant.expires - 1, now + 30),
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
        return raw, revision

    def verify(self, fields):
        # Reopen the committed source. No expected digest, version or stock
        # answer may come from the client or the serving connection.
        with self.transaction() as db:
            row = db.execute(
                """SELECT l.permit, o.revision,o.response_hash,o.seen,o.valid
                     FROM leases l JOIN observations o USING(attempt)
                    WHERE l.attempt=? AND l.spent AND l.withdrawal IS NULL AND NOT o.confirmed""",
                (fields.get("attempt"),),
            ).fetchone()
            permit = Permit(**json.loads(_present(row)[0]))
            observed = Observation(permit, *row[1:])
            current = self._current(db)
            revision, raw = db.execute("SELECT revision,body FROM source").fetchone()
            proof = observed.proof(
                current, fields, now=self.clock(), current_revision=revision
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
