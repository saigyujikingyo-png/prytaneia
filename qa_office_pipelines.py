"""One synthetic order, ten local identities, no external requests.

The deterministic CSV path uses only the standard library. --doc generates a
real XLSX with the optional, isolated document environment and processes it
through the same HTTP/ledger/preview path.
"""

import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_authority import Office, Offline
from office_availability import check
from office_documents import Sandbox
from office_files import sha
from office_wedrive import Download, Folder, Original, Reply
from qa_backend import require
from qa_coordination import Client, loopback
from qa_pipeline_inputs import ITEM, CSV, VALUES, entry, listing, page, receipt

TEAM = (
    "qa",
    "lead",
    "editor",
    "viewer",
    "planner",
    "clerk",
    "buyer",
    "engineer",
    "bookkeeper",
    "manager",
)


def open_office(root):
    return Office(root / "service", Offline(), workers=0, clock=lambda: 1000.0)


def start(root):
    a = open_office(root)
    try:
        tokens = a.seed(
            TEAM,
            {
                "works": ["qa", "planner", "clerk"],
                "sales": ["lead", "editor", "viewer"],
            },
            [
                ("quality", "works", ["qa"]),
                ("approval", "sales", ["lead"]),
                ("desk", "sales", ["lead", "editor"]),
            ],
        )
        c = Client(tokens)
        with loopback(a, c, None):
            source = c.call("qa", "create", project="works", title="Order")["doc"]
            version = c.issue("qa", source, "Review the approved quantity for 001257")
            target = c.call("lead", "create", project="sales", title="Offer")["doc"]
            for user, right in (
                ("editor", "read"),
                ("editor", "edit"),
                ("viewer", "read"),
            ):
                a.rule(
                    "lead", target, "p:" + user, right, True, None, user + "-" + right
                )
            a.configure_release(
                "local-operator",
                target,
                "offer",
                "approval",
                "desk",
                [
                    dict(
                        slot="product",
                        team="quality",
                        source=source,
                        topic="stock.required",
                        erp=dict(
                            view="inventory.available",
                            resource=ITEM.resource,
                            unit=ITEM.unit,
                        ),
                    )
                ],
                {"works": "factory", "sales": "trader"},
                "plan",
            )
            folder = Folder(
                "qa", "factory", source, "offer", "member1", "room", "folder", 1
            )
            grant = a.drive.authorize(tokens["qa"], folder, 1300)
            scan = a.drive.scan("qa", grant, "scan")["run"]
            first = entry(fileid="sub", file_name="Subfolder", file_type=1)
            state = a.drive.step("qa", scan, reader=page(listing(first, next_start=1)))
            require((state["progress"], state["state"]) == (1, "page"), "early end")
            c.call("qa", "drive.catalog", 409, feed=grant, scan=scan)
        return c, folder, grant, scan, version, target
    finally:
        a.stop()


def recipients(c):
    visible = []
    for person in TEAM:
        items = c.call(person, "briefing")["items"]
        rows = [r for r in items if r["action"] == "coordinate"]
        if rows:
            visible.append(person)
        if person != "qa":
            for private in (
                "001257",
                "P-01",
                "LOT-12",
                "private-A",
                "Order.xlsx",
                "Order.csv",
                "CNY",
            ):
                require(private not in encode(items), "non-recipient disclosure")
    return visible


def exercise(root, doc=None):
    incoming = root / "incoming"
    incoming.mkdir(mode=0o700)
    if doc:
        from qa_pipeline_documents import create

        generated = root / "fixtures"
        generated.mkdir(mode=0o700)
        create(generated, doc)
        payload = (generated / "order.xlsx").read_bytes()
        filename = "Order.xlsx"
    else:
        filename, payload = "Order.csv", CSV
    expected = sha(payload)
    (incoming / filename).write_bytes(payload)
    c, folder, feed, scan, version, target = start(root)
    a = open_office(root)
    try:
        page_starts = []
        queries = []
        with loopback(a, c, None):
            d = a.drive
            token = c.tokens["qa"]
            c.call("qa", "drive.status", 404, run=scan)
            require(
                feed == d.authorize(token, folder, 1300), "incorrect restart binding"
            )

            def read(q):
                args = json.loads(q.arguments)
                page_starts.append(args["start"])
                require(
                    q.operation == "wedrive/file_list"
                    and args["start"] == 1
                    and (args["userid"], args["spaceid"], args["fatherid"])
                    == ("member1", "room", "folder"),
                    "wrong folder",
                )
                if len(page_starts) == 1:
                    raise TimeoutError()
                return Reply(q.fingerprint, listing(entry(payload, file_name=filename)))

            retry = d.resume("qa", scan, reader=read)
            require(
                retry["error"] == "read-interrupted" and retry["progress"] == 1,
                "lost cursor",
            )
            d.resume("qa", scan, reader=read)
            catalog = c.call("qa", "drive.catalog", feed=feed, scan=scan)
            file, sub = catalog["entries"]
            require(
                (file["kind"], sub["kind"]) == ("file", "folder")
                and page_starts == [1, 1],
                "bad inventory",
            )
            pin = Original(file["remote"], file["edition"], file["bytes"], expected)
            job = d.select("qa", feed, scan, pin, "selected")["run"]
            download = Download(
                a.store,
                folder,
                pin,
                incoming,
                filename,
                encode(dict(file_path=filename, size=len(payload))).encode(),
                exit_code=0,
            )
            t = time.monotonic_ns()
            done = d.resume("qa", job, reader=download, reviewer=Sandbox(doc=doc))
            elapsed_ms = round((time.monotonic_ns() - t) / 1e6, 3)
            report = c.call("qa", "drive.report", run=job)
            require(
                done["state"] == "complete"
                and report["original_sha256"] == expected
                and report["order"]
                and report["order"]["quantity"] == VALUES[3],
                "no verified original",
            )
            require(
                a.workspace_get("qa", done["item"]) == payload, "wrong private file"
            )
            # Simulate the employee's separate confirmation on the current Office version.
            c.call(
                "qa",
                "field.set",
                doc=folder.document,
                version=version,
                topic="stock.required",
                value=report["order"]["quantity"],
                expected=0,
            )
            desk = a.erp.workspace(
                token, "factory", policy_revision="plan-1", catalog=ITEM.catalog
            )
            scope = a.erp.delegate(
                desk,
                document=folder.document,
                purpose="offer",
                view="inventory.available",
                resource=ITEM.resource,
                expires=1250,
                target=target,
                slot="product",
                share_conflict=True,
            )

            def preview(q):
                body = json.loads(q.body)
                require(
                    q.operation == "inventory/availability/preview"
                    and body
                    == dict(
                        company_code="factory",
                        sku_code="P-01",
                        warehouse_code="C2",
                        required_quantity="42",
                        unit="kg",
                    ),
                    "unexpected inventory question",
                )
                queries.append(q.fingerprint)
                return receipt(q, 1200)

            conflict = check(a, token, scope, job, ITEM, preview)
            own = c.call("qa", "erp.check", scope=scope)
            require(
                len(queries) == 1
                and conflict == own
                and own["comparison"] == "conflict"
                and own["data"]["quantity"] == "9"
                and own["anchor"] is None,
                "wrong preview",
            )
            for who in TEAM[1:]:
                c.call(who, "drive.report", 404, run=job)
                c.call(who, "space.get", 404, item=done["item"])
                c.call(who, "erp.check", 404, scope=scope)
            before = recipients(c)
            require(before == ["qa", "lead", "editor"], "incorrect coordination scope")
            later = d.scan("qa", feed, "refresh")["run"]
            d.resume(
                "qa",
                later,
                reader=page(
                    listing(
                        entry(file_status=2),
                        entry(fileid="sub", file_name="Subfolder", file_type=1),
                    )
                ),
            )
            after = recipients(c)
            require(not after, "stale warning")
            c.call("qa", "drive.report", 404, run=job)
            c.call("qa", "space.get", 404, item=done["item"])
            c.call("qa", "erp.check", 409, scope=scope)
            require(
                a.one("SELECT head FROM docs WHERE id=?", (folder.document,))[0]
                == version,
                "authority silently changed",
            )
            require(not a.one("SELECT 1 FROM drive_parts"), "residual transfer")
            require("LOT-12" not in "\n".join(a.db.iterdump()), "ERP raw data retained")
            return dict(
                synthetic=True,
                engine=report["engines"],
                employees=len(TEAM),
                http_checks=len(c.calls),
                file_bytes=len(payload),
                original_sha256=expected,
                local_ingest_ms=elapsed_ms,
                page_starts=[0, *page_starts],
                restart_after_page=1,
                preview_requests=len(queries),
                required="42",
                available="9",
                unit="kg",
                alerted=before,
                alerted_after_removal=after,
                denied_private_reads=3 * (len(TEAM) - 1),
                approvals=0,
                external_requests=0,
            )
    finally:
        a.stop()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--doc", type=Path)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    with tempfile.TemporaryDirectory() as base:
        result = exercise(Path(base), args.doc.resolve() if args.doc else None)
    with args.out.open("x") as f:
        json.dump(result, f, sort_keys=True, ensure_ascii=False, indent=2)
        f.write("\n")
    print(encode(result))
