"""Offline views/1 experiment with counted synthetic effects and no live adapters.

The host alone binds synthetic rows, orders and grants, and controls the fake
plugins. request() is the only client interface. No tokens, sockets or model.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time


class Denied(ValueError):
    """Bounded reason code without any submitted data."""


def _need(value, code="invalid"):
    if not value:
        raise Denied(code)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _text(value, pattern):
    _need(type(value) is str and re.fullmatch(pattern, value))


def _version(value):
    _need(type(value) is int and 0 < value < 2**53)


def _time(value):
    _need(type(value) in (int, float) and 0 <= value < 2**53)
    return float(value)


@dataclass(frozen=True, repr=False)
class Grant:
    employee: str
    company: str
    session: str
    channel: str
    generation: int
    authorization: int  # version, never a credential
    expires_at: int | float
    rights: tuple[str, ...] = ("stock.read",)


@dataclass(frozen=True, repr=False)
class StockRow:
    ref: str
    revision: int
    product: str
    batch: str
    warehouse: str
    spec: str
    available: str | None
    unit: str
    company: str


@dataclass(frozen=True, repr=False)
class Order:
    """Independent native authority. No order is inferred from stock."""
    number: str
    revision: int
    company: str
    ref: str
    quantity: str
    unit: str


_REF = r"[0-9a-f]{32}"
_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}"
_CELL = r"[\w一-鿿 ()（）./·%×+-]{1,100}"
_NUMBER = r"(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,12})?"
_RIGHT = {"erp": "erp.review", "wecom": "wecom.remind", "mail": "mail.read"}
_TARGETS = {
    "erp": {"": "原单核对"},
    "wecom": {"buyer1": "合成采购甲", "buyer2": "合成采购乙"},
    "mail": {"supplier1": "supplier1@example.invalid", "supplier2": "supplier2@example.invalid"},
}
_WORDS = {"": "您好，请告知可供规格和预计交期。谢谢。", "lead_time": "您好，请核实预计交货日期。谢谢。"}
_GUIDES = {"guide1": 1, "guide2": 2}
_LABELS = {
    "prepared": "待本人核对", "confirmed": "已核对，尚未提交", "submitting": "提交中，等待查证",
    "accepted": "中央提醒已受理", "committed": "合成原单及流水已核实",
    "local_draft": "仅保存本地草稿", "unknown": "结果待核对，请勿重复提交",
    "rejected": "已拒绝", "stale": "已失效，请重新核对", "cancelled": "已取消",
}
_PENDING = ("prepared", "confirmed")
_UNCERTAIN = ("submitting", "unknown")


def _identity(grant):
    _need(type(grant) is Grant)
    _text(grant.employee, _ID)
    _text(grant.company, r"[A-Z]{2,8}|甲|乙")
    _text(grant.session, _ID)
    _need(grant.channel in ("desk", "wecom"))
    _version(grant.generation)
    _version(grant.authorization)
    _time(grant.expires_at)
    _need(type(grant.rights) is tuple and all(type(x) is str for x in grant.rights)
          and len(set(grant.rights)) == len(grant.rights)
          and set(grant.rights) <= {"stock.read", *_RIGHT.values()})
    return _hash([grant.employee, grant.company]), _hash(asdict(grant))


def _source(grant, row, order):
    _need(type(row) is StockRow and row.company == grant.company)
    _text(row.ref, _REF)
    _version(row.revision)
    for cell in (row.product, row.batch, row.spec, row.unit, row.warehouse):
        _text(cell, _CELL)
        _need(cell.strip() == cell and cell != "待核实")
    if row.available is not None:
        _text(row.available, "-?" + _NUMBER)
    if order is not None:
        _need(type(order) is Order and order.company == row.company and order.ref == row.ref
              and order.unit == row.unit)
        _text(order.number, _ID)
        _version(order.revision)
        _text(order.quantity, _NUMBER)
        _need(re.search("[1-9]", order.quantity))
    return {"row": asdict(row), "order": asdict(order) if order else None}


def _target(action, recipient):
    _need(type(action) is str and action in _RIGHT, "unsupported")
    _need(type(recipient) is str and recipient in _TARGETS[action], "recipient_denied")
    return _TARGETS[action][recipient]


def _project(action, recipient, wording, attachment, source):
    """Project explicitly for the destination. Never forward the stock object."""
    target = _target(action, recipient)
    _need(type(wording) is str and type(attachment) is str)
    if action == "mail":
        _need(wording in _WORDS and (not attachment or attachment in _GUIDES))
        files = [{"name": "合成询价说明.pdf", "version": _GUIDES[attachment]}] if attachment else []
        return dict(account="desk@example.invalid", recipient=target, body=_WORDS[wording],
                    attachments=files, destination="local_only")
    _need(not wording and not attachment)
    if action == "wecom":
        return dict(account="central", recipient=target, attachments=[],
                    body="请回到 Hestia AI 工作区，打开「今日待办」核对。")
    order = source["order"]
    _need(order is not None, "native_review_required")
    row = source["row"]
    return dict(number=order["number"], revision=order["revision"], product=row["product"],
                batch=row["batch"], warehouse=row["warehouse"], spec=row["spec"],
                quantity=order["quantity"], unit=order["unit"], before="待核对", after="按原单登记",
                risk="仅演练一张已有合成单，须核对原单及流水")


_SCHEMA = """
CREATE TABLE subjects(
 owner TEXT PRIMARY KEY, grant_id TEXT, generation INTEGER, auth INTEGER, enabled INTEGER);
CREATE TABLE sources(ref TEXT PRIMARY KEY, owner TEXT, grant_id TEXT, source TEXT);
CREATE TABLE plugins(action TEXT PRIMARY KEY, enabled INTEGER, online INTEGER, mode TEXT);
CREATE TABLE recipients(action TEXT, name TEXT, allowed INTEGER, PRIMARY KEY(action,name));
CREATE TABLE previews(
 operation TEXT PRIMARY KEY, ticket_hash TEXT UNIQUE, trace TEXT UNIQUE, owner TEXT,
 grant_id TEXT, ref TEXT, revision INTEGER, source_hash TEXT, action TEXT,
 recipient TEXT, wording TEXT, attachment TEXT, expires REAL, business TEXT,
 digest TEXT, state TEXT);
CREATE TABLE outbox(operation TEXT PRIMARY KEY REFERENCES previews, phase TEXT, payload TEXT);
CREATE TABLE calls(
 operation TEXT PRIMARY KEY REFERENCES outbox, action TEXT, receipt TEXT, local_draft TEXT,
 lookups INTEGER NOT NULL DEFAULT 0);
CREATE TABLE audit(seq INTEGER PRIMARY KEY, trace TEXT, action TEXT, revision INTEGER, state TEXT);
CREATE INDEX by_business ON previews(action,business,state);
"""
_APP_ID = 0x56573145


class Effects:
    """Use a separate disposable test file. A new connection per transaction."""

    def __init__(self, path, *, clock=time.time):
        self.path = Path(path).absolute()
        self.clock = clock
        _need(not self.path.is_symlink() and (not self.path.exists() or self.path.is_file()))
        with self._tx(initialize=True) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] == 0:
                _need(not db.execute("SELECT 1 FROM sqlite_master").fetchone(), "foreign_fixture")
                db.execute(f"PRAGMA application_id={_APP_ID}")
                for sql in _SCHEMA.split(";"):
                    if sql.strip():
                        db.execute(sql)
                for action, targets in _TARGETS.items():
                    db.execute("INSERT INTO plugins VALUES(?,1,1,'ok')", (action,))
                    for name in targets:
                        db.execute("INSERT INTO recipients VALUES(?,?,1)", (action, name))

    @contextmanager
    def _tx(self, *, initialize=False):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            _need(app == _APP_ID or (initialize and app == 0), "foreign_fixture")
            yield db
            db.commit()
        finally:
            db.close()

    def _authorize(self, db, grant, action=None):
        owner, key = _identity(grant)
        _need(grant.expires_at > _time(self.clock()), "expired")
        now = db.execute("SELECT grant_id FROM subjects WHERE owner=? AND enabled=1", (owner,)).fetchone()
        _need(now and now[0] == key and "stock.read" in grant.rights, "unauthorized")
        if action is not None:
            _need(_RIGHT[action] in grant.rights, "unauthorized")
        return owner, key

    @staticmethod
    def _mark(db, op, state):
        db.execute("UPDATE previews SET state=? WHERE operation=?", (state, op))
        db.execute("""INSERT INTO audit(trace,action,revision,state)
                   SELECT trace,action,revision,state FROM previews WHERE operation=?""", (op,))
        if state in ("stale", "cancelled"):
            db.execute("UPDATE outbox SET phase='withdrawn',payload=NULL WHERE operation=?", (op,))

    def _invalidate(self, db, **filters):
        _need(set(filters) <= {"owner", "ref", "action", "recipient", "business"})
        query = "SELECT operation FROM previews WHERE state IN ('prepared','confirmed')"
        for key in filters:
            query += f" AND {key}=?"
        for item in db.execute(query, tuple(filters.values())).fetchall():
            self._mark(db, item[0], "stale")

    def bind(self, grant, row, *, order=None):
        """Host only. Refresh row, order, role and connection together, never from JSON."""
        owner, key = _identity(grant)
        source = _source(grant, row, order)
        with self._tx() as db:
            _need(grant.expires_at > _time(self.clock()) and "stock.read" in grant.rights, "unauthorized")
            current = db.execute("SELECT * FROM subjects WHERE owner=?", (owner,)).fetchone()
            if current and (not current["enabled"] or current["grant_id"] != key):
                _need(grant.generation >= current["generation"] and grant.authorization >= current["auth"]
                      and (grant.generation > current["generation"] or grant.authorization > current["auth"]),
                      "older_grant")
                self._invalidate(db, owner=owner)
            old = db.execute("SELECT * FROM sources WHERE ref=?", (row.ref,)).fetchone()
            if old:
                _need(old["owner"] == owner, "wrong_source")
                prev = json.loads(old["source"])
                _need(source["row"] == prev["row"] or row.revision > prev["row"]["revision"], "older_row")
                if source["order"] and prev["order"] and source["order"] != prev["order"]:
                    _need(order.number == prev["order"]["number"] and order.revision > prev["order"]["revision"],
                          "older_order")
                if source != prev:
                    self._invalidate(db, ref=row.ref)
            db.execute("INSERT OR REPLACE INTO subjects VALUES(?,?,?,?,1)",
                       (owner, key, grant.generation, grant.authorization))
            db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?)", (row.ref, owner, key, _json(source)))

    def revoke(self, grant):
        with self._tx() as db:
            owner, _ = self._authorize(db, grant)
            db.execute("UPDATE subjects SET enabled=0 WHERE owner=?", (owner,))
            self._invalidate(db, owner=owner)

    def configure(self, action, *, enabled=None, online=None, mode=None):
        """Fixture policy and fault injection. Not reachable through request()."""
        _need(type(action) is str and action in _RIGHT)
        _need(all(x is None or type(x) is bool for x in (online, enabled)))
        _need(mode in (None, "ok", "rejected", "timeout", "lost_ack", "interrupted")
              or (action == "erp" and mode in ("draft_only", "wrong_document")))
        with self._tx() as db:
            db.execute("""UPDATE plugins SET enabled=coalesce(?,enabled), online=coalesce(?,online),
                       mode=coalesce(?,mode) WHERE action=?""", (enabled, online, mode, action))
            if online is False or enabled is False:
                self._invalidate(db, action=action)

    def pause(self):
        """Stop all new effects and pending confirmations, retaining readback."""
        with self._tx() as db:
            db.execute("UPDATE plugins SET enabled=0")
            self._invalidate(db)

    def allow_recipient(self, action, recipient, allowed):
        _target(action, recipient)
        _need(type(allowed) is bool and action != "erp")
        with self._tx() as db:
            db.execute("UPDATE recipients SET allowed=? WHERE action=? AND name=?", (allowed, action, recipient))
            if not allowed:
                self._invalidate(db, action=action, recipient=recipient)

    def connections(self):
        with self._tx() as db:
            return {r["action"]: {"enabled": bool(r["enabled"]), "online": bool(r["online"])}
                    for r in db.execute("SELECT * FROM plugins")}

    def _ready(self, db, grant, ref, action, recipient):
        _text(ref, _REF)
        _target(action, recipient)
        owner, key = self._authorize(db, grant, action)
        plugin = db.execute("SELECT * FROM plugins WHERE action=?", (action,)).fetchone()
        _need(plugin["enabled"], "disabled")
        _need(plugin["online"], "offline")
        _need(db.execute("SELECT 1 FROM recipients WHERE action=? AND name=? AND allowed=1",
                         (action, recipient)).fetchone(), "recipient_denied")
        item = db.execute("SELECT source FROM sources WHERE ref=? AND owner=? AND grant_id=?",
                          (ref, owner, key)).fetchone()
        _need(item, "wrong_source")
        return json.loads(item[0]), key, owner

    def prepare(self, grant, ref, action, *, recipient="", wording="", attachment=""):
        with self._tx() as db:
            source, key, owner = self._ready(db, grant, ref, action, recipient)
            payload = _project(action, recipient, wording, attachment, source)
            row = source["row"]
            # Reopening a card or changing a recipient cannot bypass unresolved delivery.
            business = _hash([grant.company, source["order"]["number"]] if action == "erp" else
                             [grant.company, row["product"], row["batch"], row["spec"], row["warehouse"]])
            conflicts = db.execute("""SELECT state FROM previews WHERE (business=? OR ref=?)
                                  AND action=? AND (owner=? OR action='erp')""",
                                   (business, ref, action, owner))
            _need(not any(v[0] in _UNCERTAIN or (action == "erp" and v[0] == "committed")
                          for v in conflicts), "check_existing_result")
            self._invalidate(db, owner=owner, business=business, action=action)
            ticket, trace = secrets.token_hex(24), secrets.token_hex(12)
            revision = row["revision"]
            expires = min(float(grant.expires_at), _time(self.clock()) + 60)
            op = _hash([key, action, ref, revision, _hash(ticket)])
            preview = dict(company=grant.company, action=action, revision=revision,
                           expires_at=expires, payload=payload, synthetic=True)
            digest = _hash([op, _hash(source), preview])
            db.execute("INSERT INTO previews VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (op, _hash(ticket), trace, owner, key, ref, revision, _hash(source), action,
                        recipient, wording, attachment, expires, business, digest, "prepared"))
            self._mark(db, op, "prepared")
            return dict(ticket=ticket, digest=digest, operation=op, preview=preview, state="prepared")

    def _find(self, db, grant, value, *, by_ticket=False):
        _text(value, r"[0-9a-f]{48}" if by_ticket else r"[0-9a-f]{64}")
        owner, key = self._authorize(db, grant)
        field = "ticket_hash" if by_ticket else "operation"
        p = db.execute(f"SELECT * FROM previews WHERE owner=? AND {field}=?",
                       (owner, _hash(value) if by_ticket else value)).fetchone()
        _need(p and (not by_ticket or p["grant_id"] == key), "unavailable")
        self._authorize(db, grant, p["action"])
        return p

    def _validate(self, db, grant, p):
        source, key, _ = self._ready(db, grant, p["ref"], p["action"], p["recipient"])
        _need(key == p["grant_id"] and _hash(source) == p["source_hash"], "stale")
        _need(_time(self.clock()) < p["expires"], "expired")
        payload = _project(p["action"], p["recipient"], p["wording"], p["attachment"], source)
        preview = dict(company=grant.company, action=p["action"], revision=p["revision"],
                       expires_at=p["expires"], payload=payload, synthetic=True)
        _need(_hash([p["operation"], _hash(source), preview]) == p["digest"], "changed")
        return payload

    @staticmethod
    def _receipt(p, state=None):
        state = state or p["state"]
        return dict(operation=p["operation"], action=p["action"], state=state,
                    label=_LABELS[state], synthetic=True)

    def reserve(self, grant, ticket, digest):
        """Consume a reviewed ticket and enqueue its exact payload in one transaction."""
        _text(digest, r"[0-9a-f]{64}")
        with self._tx() as db:
            p = self._find(db, grant, ticket, by_ticket=True)
            _need(hmac.compare_digest(p["digest"], digest), "changed")
            _need(p["state"] not in ("stale", "cancelled"), "stale")
            if p["state"] != "prepared":
                return self._receipt(p), False
            payload = self._validate(db, grant, p)
            self._mark(db, p["operation"], "confirmed")
            db.execute("INSERT INTO outbox VALUES(?,'pending',?)", (p["operation"], _json(payload)))
            return self._receipt(p, "confirmed"), True

    def confirm(self, grant, ticket, digest):
        receipt, fresh = self.reserve(grant, ticket, digest)
        if not fresh:
            return receipt
        return self.dispatch(grant, receipt["operation"])

    def cancel(self, grant, ticket):
        with self._tx() as db:
            p = self._find(db, grant, ticket, by_ticket=True)
            if p["state"] in _PENDING:
                self._mark(db, p["operation"], "cancelled")
                return self._receipt(p, "cancelled")
            return self._receipt(p)

    def counts(self, *, lookups=False):
        with self._tx() as db:
            column = "sum(lookups)" if lookups else "count(*)"
            return dict.fromkeys(_RIGHT, 0) | dict(db.execute(f"SELECT action,{column} FROM calls GROUP BY action"))

    def audit(self):
        with self._tx() as db:
            return [dict(r) for r in db.execute("SELECT trace,action,revision,state FROM audit ORDER BY seq")]

    @staticmethod
    def _proof(p, payload):
        """Expected evidence for this operation, not just an HTTP success flag."""
        if p["action"] == "erp":
            return {"number": payload["number"], "revision": payload["revision"],
                    "ledger": "SYN-" + p["trace"], "operation": p["operation"]}
        if p["action"] == "wecom":
            return {"acceptance": "SYN-" + p["trace"], "operation": p["operation"]}
        return {"draft_hash": _hash(payload), "operation": p["operation"]}

    def dispatch(self, grant, operation):
        """Host only. The fake sink and final revocation check share a write lock."""
        with self._tx() as db:
            p = self._find(db, grant, operation)
            _need(p["state"] not in ("stale", "cancelled", "prepared"), "not_confirmed")
            if p["state"] != "confirmed":
                return self._receipt(p)
            payload = self._validate(db, grant, p)
            pending = db.execute("SELECT payload FROM outbox WHERE operation=? AND phase='pending'",
                                 (operation,)).fetchone()
            _need(pending and pending[0] == _json(payload), "changed")
            if p["action"] == "erp":
                # An existing order may have been opened by a second synthetic reviewer.
                other = db.execute("""SELECT 1 FROM previews WHERE business=? AND action='erp'
                                    AND state IN ('submitting','unknown','committed')""",
                                   (p["business"],)).fetchone()
                _need(not other, "check_existing_result")
            mode = db.execute("SELECT mode FROM plugins WHERE action=?", (p["action"],)).fetchone()[0]
            self._mark(db, operation, "submitting")
            if p["action"] == "erp":
                self._invalidate(db, action="erp", business=p["business"])
            db.execute("UPDATE outbox SET phase='claimed' WHERE operation=?", (operation,))
            proof = self._proof(p, payload)
            if mode == "draft_only":
                del proof["ledger"]
            elif mode == "wrong_document":
                proof["number"] += "-other"
            elif mode == "rejected":
                proof = {"refused": operation}
            elif mode == "timeout":
                proof = None
            draft = _json(payload) if p["action"] == "mail" and mode not in ("rejected", "timeout") else None
            db.execute("INSERT INTO calls(operation,action,receipt,local_draft) VALUES(?,?,?,?)",
                       (operation, p["action"], _json(proof), draft))
        # Deliberately separate the fake handoff from recording its response.
        if mode == "interrupted":
            raise InterruptedError("simulated_interruption")
        return self._settle(grant, operation, lookup=False, lost=(mode == "lost_ack"))

    def _settle(self, grant, operation, *, lookup, lost=False):
        with self._tx() as db:
            p = self._find(db, grant, operation)
            state = p["state"]
            if state in _PENDING and _time(self.clock()) >= p["expires"]:
                state = "stale"
            if state in _UNCERTAIN:
                online = db.execute("SELECT online FROM plugins WHERE action=?", (p["action"],)).fetchone()[0]
                state = "unknown"
                if online and not lost:
                    if lookup:
                        db.execute("UPDATE calls SET lookups=lookups+1 WHERE operation=?", (operation,))
                    item = db.execute("""SELECT payload,receipt,local_draft FROM calls JOIN outbox USING(operation)
                                       WHERE operation=?""", (operation,)).fetchone()
                    if item:
                        payload, proof = json.loads(item["payload"]), json.loads(item["receipt"])
                        if proof == {"refused": operation}:
                            state = "rejected"
                        elif _json(proof) == _json(self._proof(p, payload)):
                            if p["action"] == "erp":
                                state = "committed"
                            elif p["action"] == "wecom":
                                state = "accepted"
                            elif item["local_draft"] == item["payload"]:
                                state = "local_draft"
                if state != "unknown":
                    db.execute("UPDATE outbox SET phase='settled',payload=NULL WHERE operation=?", (operation,))
            if state != p["state"]:
                self._mark(db, operation, state)
            return self._receipt(p, state)

    def recover(self, grant, operation):
        """Check only the original operation. No prepare, token issuance or delivery."""
        return self._settle(grant, operation, lookup=True)

    def draft(self, grant, operation):
        with self._tx() as db:
            p = self._find(db, grant, operation)
            _need(p["state"] == "local_draft" and p["action"] == "mail", "unavailable")
            _need(db.execute("SELECT 1 FROM recipients WHERE action='mail' AND name=? AND allowed=1",
                             (p["recipient"],)).fetchone(), "recipient_denied")
            return json.loads(db.execute("SELECT local_draft FROM calls WHERE operation=?", (operation,)).fetchone()[0])

    def request(self, grant, raw, *, verify_only=False):
        """Separate test protocol. Never forward it to an ERP/Desk action endpoint."""
        def strict(pairs):
            obj = dict(pairs)
            _need(len(pairs) == len(obj))
            return obj

        _need(type(verify_only) is bool and type(raw) is str and len(raw) <= 1500)
        try:
            event = json.loads(raw, object_pairs_hook=strict)
        except (ValueError, RecursionError):
            raise Denied("invalid") from None
        _need(type(event) is dict and type(event.get("v")) is int and event["v"] == 1)
        name = event.get("event")
        fields = {
            "prepare": {"ref", "action", "recipient", "wording", "attachment"},
            "confirm": {"ticket", "digest"}, "recover": {"operation"}, "cancel": {"ticket"},
        }
        _need(type(name) is str and name in fields and set(event) == fields[name] | {"v", "event"})
        _need(not verify_only or name == "recover", "lookup_only")
        if name == "prepare":
            return self.prepare(grant, event["ref"], event["action"], recipient=event["recipient"],
                                wording=event["wording"], attachment=event["attachment"])
        if name == "confirm":
            return self.confirm(grant, event["ticket"], event["digest"])
        if name == "cancel":
            return self.cancel(grant, event["ticket"])
        return self.recover(grant, event["operation"])
