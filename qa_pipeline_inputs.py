"""Public synthetic connector shapes. No business data, account or external endpoint."""

from decimal import Decimal
import json

from central import encode
from office_availability import Item, Snapshot
from office_documents import HEADER
from office_files import sha
from office_wedrive import Reply, Original


ITEM = Item("factory", "item-42", "001257", "P-01", "C2", "kg")
VALUES = ("001257", "P-01", "C2", "42", "kg", "2030-01-02", "420", "CNY")
CSV = ("\n".join(",".join(row) for row in (HEADER, VALUES)) + "\n").encode()


def entry(data=CSV, **overrides):
    return (
        dict(
            fileid="doc1",
            file_type=2,
            file_status=1,
            spaceid="room",
            fatherid="folder",
            file_name="Order.csv",
            file_size=len(data),
            mtime=1850000000,
        )
        | overrides
    )


def listing(*entries, next_start=None, **changes):
    return encode(
        dict(
            errcode=0,
            errmsg="ok",
            has_more=next_start is not None,
            next_start=next_start,
            file_list={"item": list(entries)},
        )
        | changes
    ).encode()


def page(raw, exit_code=0):
    return lambda q: Reply(q.fingerprint, raw, exit_code)


def content(data=CSV):
    def read(request):
        args = json.loads(request.arguments)
        i, n = args["offset"], args["length"]
        return Reply(request.fingerprint, data[i : i + n])

    return read


def scan_file(
    app,
    actor,
    feed,
    nonce,
    data=CSV,
    *,
    name="Order.csv",
    stamp=1850000000,
    remote="doc1",
):
    d = app.drive
    scan = d.scan(actor, feed, nonce)["run"]
    raw = listing(entry(data, file_name=name, mtime=stamp, fileid=remote))
    d.step(actor, scan, reader=page(raw))
    row = d.catalog(actor, feed, scan)["entries"][0]
    return scan, Original(row["remote"], row["edition"], row["bytes"], sha(data))


def preview(available="9", **changes):
    n = Decimal(available)
    ok = n >= 42
    row = dict(
        lot_id=12,
        lot_no="LOT-12",
        batch_no=None,
        product_id=11,
        product_code="synthetic",
        product_name=None,
        product_sku_id=42,
        specification=None,
        warehouse_name=None,
        production_date=None,
        expiry_date=None,
        sku_code="P-01",
        warehouse_id=7,
        warehouse_code="C2",
        quantity=available,
        unit="kg",
        location="private-A",
    )
    return (
        dict(
            company_code="factory",
            can_fulfill=ok,
            status="ready" if ok else "blocked_insufficient_inventory",
            required_quantity="42.00",
            available_quantity=available,
            shortage_quantity=str(max(42 - n, Decimal(0))),
            unit="kg",
            matched_lot_count=1,
            matched_bucket_count=1,
            unknown_movement_count=0,
            unit_mismatch_count=0,
            messages=["private reference"],
            buckets=[row],
        )
        | changes
    )


def receipt(query, valid_until, **params):
    return Snapshot(
        query.fingerprint, 11, valid_until, encode(preview(**params)).encode()
    )
