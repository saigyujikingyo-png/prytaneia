"""AegisCore inventory preview adapter for synthetic, read-only hosts.

The host independently supplies a catalog entry, dispatch identity, version
and validity. None can come from the worksheet, a model, or an HTTP caller.
A preview can alert. It cannot authorize a release or reserve inventory.
"""

from dataclasses import asdict, dataclass, replace
from decimal import Context, Decimal, localcontext
import json
import stat
from typing import Callable

import office_supply as supply
from central import encode, ident, integer
from office_erp import _validate_value
from office_files import fail, finite, sha
from office_wedrive import digest, read_json
from office_stock_groups import Consent, scheduled as is_scheduled, checked_line


PREVIEW_PATH = "/api/inventory/availability/preview"


@dataclass(frozen=True)
class Item:
    company: str
    resource: str
    order: str
    sku: str
    warehouse: str
    unit: str

    @property
    def catalog(self):
        for v in asdict(self).values():
            ident(v)
        if len(self.company) > 32 or len(self.sku) > 64 or len(self.unit) > 32:
            fail(400, "Unsupported preview identifier length")
        return sha(encode(["availability.v1", asdict(self)]).encode())


@dataclass(frozen=True)
class Preview:
    # Only the body goes into the inventory preflight. Correlation metadata
    # belongs to the approved adapter, not to the provider's request schema.
    body: str
    binding: str
    operation: str = "inventory/availability/preview"

    @property
    def fingerprint(self):
        return sha(encode(asdict(self)).encode())


@dataclass(frozen=True)
class Snapshot:
    request_sha256: str
    revision: int
    valid_until: float
    body: bytes
    check_source: Callable[[], None] | None = None
    authority: str | None = None
    consent: Consent | None = None
    delivery: str | None = None
    plan: str | None = None


_KEYS = set(
    """company_code can_fulfill status required_quantity available_quantity
shortage_quantity unit matched_lot_count matched_bucket_count unknown_movement_count
unit_mismatch_count messages buckets""".split()
)
_BUCKET = set(
    """lot_id lot_no batch_no product_id product_code product_name product_sku_id
sku_code specification warehouse_id warehouse_code warehouse_name location quantity
unit production_date expiry_date""".split()
)


def _quantity(v):
    try:
        _validate_value("quantity", v)
    except ValueError:
        fail(502, "Missing exact decimal")
    return Decimal(v)


def _validate(condition):
    if not condition:
        fail(502, "Inconsistent inventory preview")


def preview_arguments(body):
    """One exact outbound question. Disallow wider provider-side filters."""
    data = read_json(body, 1024)
    _validate(
        set(data)
        == {"company_code", "sku_code", "warehouse_code", "required_quantity", "unit"}
        and encode(data).encode() == body
        and len(ident(data["company_code"])) <= 32
        and len(ident(data["sku_code"])) <= 64
        and ident(data["warehouse_code"])
        and len(ident(data["unit"])) <= 32
        and _quantity(data["required_quantity"]) > 0
    )
    return data


def project(request, reply):
    """Bind a verified ERP snapshot to this request before using its contents."""
    _validate(
        isinstance(reply, Snapshot) and reply.request_sha256 == request.fingerprint
    )
    integer(reply.revision, 1)
    return inspect_preview(request.body.encode(), reply.body)


def stock_through(body):
    """Conservative ceiling for an already validated usable stock preview."""
    return min(
        (b["expiry_date"] for b in read_json(body)["buckets"] if b["expiry_date"]),
        default=None,
    )


def inspect_preview(question, body):
    """Decode only. This cannot attest a revision, authorize use or publish."""
    with localcontext(Context(prec=32)):
        return _project(preview_arguments(question), read_json(body))


def _project(q, data):
    _validate(
        set(data) == _KEYS
        and data["company_code"] == q["company_code"]
        and data["unit"] == q["unit"]
        and type(data["can_fulfill"]) is bool
        and type(data["messages"]) is list
        and all(type(m) is str for m in data["messages"])
    )
    need, have, short = (
        _quantity(data[k])
        for k in ("required_quantity", "available_quantity", "shortage_quantity")
    )
    _validate(
        need == _quantity(q["required_quantity"])
        and short == max(need - have, Decimal(0))
    )
    lots, count, unknown, mismatch = (
        integer(data[k])
        for k in (
            "matched_lot_count",
            "matched_bucket_count",
            "unknown_movement_count",
            "unit_mismatch_count",
        )
    )
    buckets = data["buckets"]
    _validate(type(buckets) is list and len(buckets) == count <= 1024)
    lots_by_id = {}
    warehouses = set()
    products = set()
    places = set()
    total = Decimal(0)
    for b in buckets:
        _validate(
            type(b) is dict
            and set(b) == _BUCKET
            and type(b["lot_no"]) is str
            and bool(b["lot_no"].strip())
            and b.get("sku_code") == q["sku_code"]
            and b.get("warehouse_code") == q["warehouse_code"]
            and b.get("unit") == q["unit"]
        )
        for name in ("product_id", "product_sku_id"):
            if b[name] is not None:
                integer(b[name], 1)
        for name in (
            "batch_no",
            "product_code",
            "product_name",
            "specification",
            "warehouse_name",
            "location",
        ):
            _validate(b[name] is None or type(b[name]) is str)
        for name in ("production_date", "expiry_date"):
            if b[name] is not None:
                try:
                    _validate_value("date", b[name])
                except ValueError:
                    fail(502, "Invalid preview date")
        loc = b["location"]
        lot = integer(b.get("lot_id"), 1)
        point = (lot, integer(b.get("warehouse_id"), 1), loc)
        _validate(point not in places)
        reference = tuple(
            b[k]
            for k in (
                "lot_no",
                "batch_no",
                "product_id",
                "product_sku_id",
                "production_date",
                "expiry_date",
            )
        )
        _validate(lots_by_id.setdefault(lot, reference) == reference)
        # A single SKU in this company cannot stand for two products across lots.
        products.add((b["product_id"], b["product_sku_id"], b["product_code"]))
        warehouses.add(point[1])
        places.add(point)
        n = _quantity(b.get("quantity"))
        _validate(n > 0)
        total += n
    _validate(
        total == have
        and len(lots_by_id) <= lots
        and len(warehouses) <= 1
        and len(products) <= 1
    )
    if (
        not buckets
        or unknown
        or mismatch
        or data["status"]
        in (
            "blocked_no_matching_lot",
            "blocked_no_available_inventory",
            "warning_unknown_movements",
            "warning_unit_mismatch",
        )
    ):
        return None
    expected = "blocked_insufficient_inventory" if short else "ready"
    _validate(data["status"] == expected and data["can_fulfill"] == (not short))
    return dict(
        quantity=data["available_quantity"], unit=q["unit"], review_required=False
    )


def _mark(app, digest, size):
    """Detect replacement while a verified comparison is on display."""
    try:
        info = app.store.path(digest).lstat()
    except OSError:
        fail(409, "Original unavailable")
    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
        fail(409, "Original size or type changed")
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class Source:
    run: str
    scan: str
    event: int
    stamp: tuple[int, int, int, int]

    @classmethod
    def current(cls, app, grant, run):
        """Read only the current metadata, including the immutable file identity."""
        # The receiving coordinator can check evidence liveness only. The
        # source login stays on the issuer side and no raw material is returned.
        issuer = app.erp._desk(grant.workspace).login
        r, f, _, _ = app.drive._job(grant.access.principal, run, issuer=issuer)
        rule = app.erp._rule(grant)
        current = app._latest_field(
            grant.access.version, rule["topic"], metadata_only=True
        )
        if (
            r["state"] != "complete"
            or not r["item"]
            or not current
            or not current["confirmed"]
        ):
            fail(409, "Source or confirmed field changed")
        if not app.one(
            """SELECT 1 FROM workspaces w JOIN workspace_objects o ON o.item=w.id
                  WHERE w.owner=? AND w.id=? AND w.source_signature=? AND w.expires>?
                    AND o.blob=? AND o.size=?""",
            (
                grant.access.principal,
                r["item"],
                "drive:" + run,
                app.now(),
                r["pin"],
                r["bytes"],
            ),
        ):
            fail(409, "No longer available")
        return cls(run, f["scan"], current["id"], _mark(app, r["pin"], r["bytes"])), r[
            "pin"
        ]

    def verify(self, app, grant):
        """Check the same source before a peer claims work and after a read."""
        live, original = self.current(app, grant, self.run)
        if live != self:
            fail(409, "Source or confirmed field changed")
        return original


def _prepare(app, token, scope, run, item):
    actor = app.identity(token)
    erp = app.erp
    w, g = erp._authorized(ident(scope))
    a = g.access
    r, f, folder, _ = app.drive._job(actor, run)
    login = sha(token.encode())
    if (
        w.login != login
        or f["login"] != login
        or (actor, item.company, item.catalog, item.resource, "inventory.available")
        != (a.principal, a.organization, a.catalog, a.resource, a.view)
        or (folder.company, folder.document, folder.purpose)
        != (a.organization, a.document, a.purpose)
        or not g.target
        or g.onward
        or g.notice
        or g.preview
        or scope in erp._facts
        or scope in erp._gaps
    ):
        fail(409, "Require a fresh matching read-only grant")
    report = app.drive.report(actor, run)
    row = report.get("order")
    if (
        report["disposition"] != "candidate"
        or report["original_sha256"] != r["pin"]
        or not row
        or any(
            row[k] != getattr(item, k) for k in ("sku", "warehouse", "order", "unit")
        )
    ):
        fail(409, "Order and approved object do not match")
    rule = erp._rule(g)
    spec = json.loads(rule["erp"])
    field = app._latest_field(a.version, rule["topic"])
    if (
        rule["topic"] != "stock.required"
        or spec.get("unit") != row["unit"]
        or "dependencies" in spec
        or not field
        or not field["confirmed"]
        or field["text"] != row["quantity"]
    ):
        fail(
            409, "Confirm the same quantity and unit against the official version first"
        )
    app.need(actor, a.document, "read", "publish")
    source = Source(run, f["scan"], field["id"], _mark(app, r["pin"], r["bytes"]))
    query = Preview(
        encode(
            dict(
                company_code=item.company,
                sku_code=item.sku,
                warehouse_code=item.warehouse,
                required_quantity=row["quantity"],
                unit=item.unit,
            )
        ),
        sha(encode([scope, g.binding, asdict(a), asdict(source), r["pin"]]).encode()),
    )
    bound = replace(g, preview=source)
    erp._grants[scope] = bound
    erp._changed()
    return bound, query, min(f["expires"], a.expires), r["pin"], r["bytes"]


def _record(app, actor, run, grant, query, reply, verified, stock=None):
    """Advance the inventory reference or persist a contradiction.

    A recheck of identical evidence leaves previous live comparisons intact.
    If both sources attest to different bytes under the same version, neither
    value is usable. Keep the conflict across restarts until a newer revision.
    """
    op = "erp.inventory.preview"
    entry = dict(
        run=run,
        question=query.fingerprint,
        response=sha(reply.body),
        revision=reply.revision,
        event=grant.preview.event,
        verified=verified,
    )
    if reply.plan is not None:
        entry["supply_digest"] = sha(reply.plan.encode())
    if reply.delivery:
        entry["delivery_sha256"] = digest(reply.delivery)
    if stock is not None:
        entry["stock_group"] = stock.audit()
    head = None
    if reply.authority is not None:
        entry["authority"] = digest(reply.authority)
        prior = app.one(
            """SELECT t.id,t.op,t.sources FROM inventory_heads h
                      JOIN tool_audit t ON t.id=h.receipt WHERE h.source=?""",
            (reply.authority,),
        )
        if prior:
            old = json.loads(prior["sources"])
            if reply.revision < old["revision"]:
                fail(409, "Earlier inventory revision")
            if reply.revision == old["revision"]:
                if prior["op"] == "erp.inventory.disputed":
                    fail(409, "Require a newer inventory revision")
                if entry["response"] == old["response"] and entry.get(
                    "supply_digest"
                ) == old.get("supply_digest"):
                    head = prior["id"]
                else:
                    op = "erp.inventory.disputed"
                    entry["verified"] = False
    row = app.db.execute(
        "INSERT INTO tool_audit(actor,task,op,sources,at) VALUES(?,NULL,?,?,?)",
        (actor, op, encode(entry), app.now()),
    ).lastrowid
    if reply.authority is not None and head is None:
        head = row
        app.db.execute(
            """INSERT INTO inventory_heads VALUES(?,?) ON CONFLICT(source)
            DO UPDATE SET receipt=excluded.receipt""",
            (reply.authority, row),
        )
    return head, op == "erp.inventory.disputed"


def check(app, token, scope, run, item, read):
    """Consume a fresh personal scope once. The port implements only preview.

    A failure cannot leave an older value active. A new attempt needs fresh
    authorization. Keep only hashes and the check disposition in the audit.
    """
    erp = app.erp
    with app.cv:
        grant, query, until, digest, size = _prepare(app, token, scope, run, item)
    try:
        # The store verifies the whole immutable object before yielding.
        # Do not occupy the database writer during that pass or the provider read.
        with app.store.verified(digest, size):
            with app.cv:
                if erp._authorized(scope)[1] is not grant:
                    fail(409, "Comparison superseded")
        reply = read(query)
        projection = project(query, reply)
        if grant.delivery != reply.delivery or (
            grant.delivery
            and (not reply.authority or reply.consent or not reply.check_source)
        ):
            fail(409, "Wrong inventory notice scope")
        estimate = None
        scheduled = is_scheduled(reply.consent)
        if (grant.joint or scheduled) != (reply.plan is not None) or (
            scheduled and (not reply.authority or not reply.check_source)
        ):
            fail(409, "Wrong supply scope")
        if grant.joint:
            try:
                estimate = supply.assess(
                    json.loads(reply.plan),
                    query=preview_arguments(query.body.encode()),
                    document=grant.access.document,
                    revision=reply.revision,
                    available=projection["quantity"] if projection else None,
                    available_through=stock_through(reply.body) if projection else None,
                )
            except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
                fail(502, "Inconsistent supply evidence")
        stock = None
        if projection is not None and reply.consent is not None:
            stock = checked_line(grant, scope, query, reply, digest)
        with app.cv:
            _, live = erp._authorized(scope)
            if live is not grant or not app.now() < finite(reply.valid_until) <= until:
                fail(409, "Expired or superseded preview")
            actor = grant.access.principal
            with app.tx(check_source=reply.check_source):
                app.need(actor, grant.access.document, "read", "publish")
                app._valid_until(reply.valid_until)
                receipt, disputed = _record(
                    app, actor, run, grant, query, reply, projection is not None, stock
                )
            # Persist a verified contradiction before refusing the current read.
            if disputed:
                fail(409, "Inventory changed under same revision")
            if receipt is not None:
                grant = replace(
                    grant, inventory_receipt=receipt, stock=stock, estimate=estimate
                )
                erp._grants[scope] = grant
            erp.post(
                *grant.channel,
                1,
                scope=scope,
                revision=reply.revision if projection else None,
                data=projection,
                status="ok" if projection else "review_required",
                valid_until=reply.valid_until,
                snapshot=True,
                preview=grant.preview,
            )
            return erp.read(actor, scope, sha(token.encode())).body
    except BaseException as exc:
        with app.cv:
            if erp._grants.get(scope) is grant:
                erp.revoke(scope)
        if isinstance(exc, PermissionError):
            fail(403, "Inventory read declined")
        if isinstance(exc, OSError):
            fail(503, "No complete inventory response")
        raise
