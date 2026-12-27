"""Synthetic Office Git + ERP exercise. No real endpoints, accounts or output actions."""

from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_documents import Sandbox
from office_files import sha
from office_inventory_source import GroupRight
from office_wedrive import Folder
from qa_backend import require
from qa_coordination import Client, loopback
from qa_inventory_interop import Partner
from qa_inventory_partner import Book
from qa_office_pipelines import TEAM
from qa_pipeline_inputs import CSV, ITEM, content, preview, scan_file
from qa_service_recovery import opened, store
from qa_workweek import apply, OP


ISSUERS = ("qa", "planner", "engineer")
VISIBLE = ("clerk", "editor", "lead")
ROUTE = "shortage-review"


def reply(quantity, available):
    gap = max(Decimal(quantity) - Decimal(available), Decimal(0))
    return encode(
        preview(
            available,
            required_quantity=quantity,
            shortage_quantity=str(gap),
            can_fulfill=not gap,
            status="blocked_insufficient_inventory" if gap else "ready",
        )
    ).encode()


@dataclass
class Order:
    actor: str
    item: object
    quantity: str
    source: str
    version: str
    target: str
    subject: str
    session: str = ""
    desk: str = ""
    run: str = ""
    scope: str = ""
    handle: str = ""
    review: dict | None = None
    dates: dict | None = None

    def entry(self):
        return self.session, self.run, self.scope, self.item


def register(app, amounts, one_operator, *, scheduling=None):
    actors = ("qa",) * len(amounts) if one_operator else ISSUERS[: len(amounts)]
    stewards = list(dict.fromkeys(actors))
    audience = [*VISIBLE, "buyer", "viewer", "bookkeeper"]
    tokens = app.seed(
        TEAM,
        {"works": stewards, "sales": [*audience, "manager"]},
        [
            ("quality", "works", stewards),
            ("approval", "sales", ["lead"]),
            ("desk", "sales", audience),
            (ROUTE, "sales", [*VISIBLE, "buyer", "viewer", "manager"]),
        ],
    )
    orders = []
    c = Client(tokens)
    with loopback(app, c, None):
        for i, (name, quantity) in enumerate(zip(actors, amounts, strict=True), 1):
            item = (
                scheduling[i - 1]
                if scheduling
                else replace(ITEM, order=f"{1256 + i:06d}")
            )
            source = c.call(name, "create", project="works", title=f"Request {i}")[
                "doc"
            ]
            version = c.issue(name, source, f"Order {item.order}, {quantity} kg")
            target = c.call("lead", "create", project="sales", title=f"Offer {i}")[
                "doc"
            ]
            for person in audience + ["manager"]:
                if person == "lead" or (i > 1 and person == "buyer"):
                    continue
                for action in ("discover", "read", "edit"):
                    if person == "viewer" and action == "edit":
                        continue
                    app.rule(
                        "lead",
                        target,
                        "p:" + person,
                        action,
                        True,
                        None,
                        f"{i}-{person}-{action}",
                    )
            dates = {}
            inputs = []
            checks = None
            if scheduling:
                for slot, actor, topic in (
                    ("ready", "editor", "ship.earliest"),
                    ("promise", "lead", "ship.promised"),
                ):
                    doc = c.call(actor, "create", project="sales", title=f"{slot} {i}")[
                        "doc"
                    ]
                    version_id = c.issue(
                        actor, doc, f"Confirm {slot} of order {item.order}"
                    )
                    dates[slot] = (actor, doc, version_id, topic)
                    inputs.append(dict(slot=slot, source=doc, topic=topic, team="desk"))
                checks = [
                    dict(
                        id="dispatch",
                        kind="dispatch",
                        need="promise",
                        supply="ready",
                        team=ROUTE,
                        schedule="batch-1",
                    )
                ]
            app.configure_release(
                OP,
                target,
                "offer",
                "approval",
                "desk",
                [
                    dict(
                        slot="product",
                        source=source,
                        topic="stock.required",
                        team="quality",
                        erp=dict(
                            view="inventory.available",
                            resource=item.resource,
                            unit=item.unit,
                        ),
                    ),
                    *inputs,
                ],
                {
                    "works": item.company,
                    "sales": item.company if scheduling else "trader",
                },
                f"plan-{i}",
                checks=checks,
            )
            orders.append(
                Order(
                    name,
                    item,
                    quantity,
                    source,
                    version,
                    target,
                    f"member{actors.index(name) + 1}",
                    dates=dates or None,
                )
            )
    identities = []
    for person in TEAM:
        row = app.staff.current(OP, person)
        row.pop("revision")
        if person in actors:
            subject = orders[actors.index(person)].subject
            row["sources"] = [
                dict(team="quality", provider=k, subject=subject)
                for k in ("wedrive", "inventory")
            ]
        identities.append(row)
    apply(app, identities, "adopt")
    return orders


def setup_source(provider, accounts, orders, available):
    with provider.book.transaction() as db:
        for i, row in enumerate(orders[1:], 2):
            bearer = accounts[row.actor]
            login = provider.tokens[bearer]
            provider.sources.setdefault(bearer, {})[row.source] = i
            arguments = dict(
                company_code=row.item.company,
                sku_code=row.item.sku,
                unit=row.item.unit,
                warehouse_code=row.item.warehouse,
                required_quantity=row.quantity,
            )
            right = replace(
                provider.authority,
                document=row.source,
                subject=row.subject,
                session=sha(
                    encode(["office.session", provider.owner, login["jti"]]).encode()
                ),
                staff_revision=login["staff_revision"],
                expires=login["exp"],
                arguments_sha256=sha(encode(arguments).encode()),
            )
            db.execute(
                "INSERT INTO source VALUES(?,?,1,?)",
                (i, encode(asdict(right)), reply(row.quantity, available)),
            )


def intake(app, client, session, order, *, generation=1):
    name = order.actor
    item = order.item
    data = CSV.replace(b"001257", item.order.encode()).replace(
        b",42,", b"," + order.quantity.encode() + b","
    )
    data = data.replace(b",C2,", b"," + item.warehouse.encode() + b",").replace(
        b",P-01,", b"," + item.sku.encode() + b","
    )
    if order.dates and item.order == "001257":
        data = data.replace(b"2030-01-02", b"2030-01-04")
    folder = Folder(
        name,
        item.company,
        order.source,
        "offer",
        order.subject,
        "room",
        "folder",
        generation,
    )
    prefix = "" if generation == 1 else f"shift{generation}-"
    feed = app.drive.authorize(session.token, folder, app.now() + 900)
    scan, original = scan_file(
        app,
        name,
        feed,
        prefix + "scan-" + item.order,
        data,
        remote="file-" + item.order,
    )
    order.run = app.drive.select(
        name, feed, scan, original, prefix + "read-" + item.order
    )["run"]
    app.drive.resume(name, order.run, reader=content(data), reviewer=Sandbox())
    actual = client.call(name, "drive.report", run=order.run)
    require(
        actual["original_sha256"] == sha(data)
        and actual["order"]["quantity"] == order.quantity,
        "bad intake",
    )
    order.session = session.ref
    if generation > 1:
        return  # The already confirmed demand is unchanged.
    client.call(
        name,
        "field.set",
        doc=order.source,
        version=order.version,
        topic="stock.required",
        value=order.quantity,
        expected=0,
    )


@dataclass
class Trial:
    app: object
    client: object
    port: object
    provider: object
    orders: list

    def grant(self, *, sharing=True):
        for o in self.orders:
            o.scope = self.app.erp.delegate(
                o.desk,
                document=o.source,
                purpose="offer",
                view="inventory.available",
                resource=o.item.resource,
                expires=self.app.now() + 240,
                target=o.target,
                slot="product",
                share_conflict=sharing,
            )

    def plan(self, *, review_scope=None):
        return self.port.stock_plan(
            ROUTE, [o.entry() for o in self.orders], review_scope=review_scope
        )

    def approve(self, group, *, balance="common", demand=None):
        # The owner approves an immutable group in advance. Never take the
        # expected scope, permission or quantity from a verification request.
        book = self.provider.book
        with book.transaction() as db:
            for i, o in enumerate(self.orders, 1):
                right = book._current(db, i)
                version = db.execute(
                    "SELECT revision FROM source WHERE id=?", (i,)
                ).fetchone()[0]
                consent = GroupRight(
                    right.fingerprint(),
                    o.scope,
                    version,
                    group.pin,
                    sha(encode([balance, version]).encode()),
                    sha((demand or o.item.order).encode()),
                )
                db.execute(
                    "INSERT INTO consents VALUES(?,?)",
                    (o.scope, encode(asdict(consent))),
                )

    def offer(self, group=None):
        if group is None:
            handles = [
                self.port.offer(o.session, o.run, scope=o.scope, item=o.item)
                for o in self.orders
            ]
        else:
            handles = self.port.offer_stock(group, [o.entry() for o in self.orders])
        pending = {
            name: self.client.call(name, "workspace.jobs")["jobs"]
            for name in dict.fromkeys(o.actor for o in self.orders)
        }
        for o, handle in zip(self.orders, handles, strict=True):
            o.handle = handle
            (view,) = [job for job in pending[o.actor] if job["job"] == o.handle]
            o.review = view.get("stock_review")

    def process(self, i, status=200):
        o = self.orders[i]
        approval = dict(accept_stock=o.review["pin"]) if o.review else {}
        return self.client.call(
            o.actor, "workspace.read", status, job=o.handle, **approval
        )

    def read(self, i):
        o = self.orders[i]
        return self.client.call(o.actor, "erp.check", scope=o.scope)

    def pair(self, *, review_scope=None):
        group = self.plan(review_scope=review_scope)
        self.approve(group)
        self.offer(group)
        for i in range(len(self.orders)):
            self.process(i)
        return group

    def panel(self):
        return {name: self.client.call(name, "workday.get") for name in TEAM}


@contextmanager
def trial(
    root,
    amounts=("30", "20"),
    available="42",
    *,
    one_operator=False,
    scheduling=None,
    provider=None,
    clock=None,
):
    cfg = {} if clock is None else dict(clock=clock)
    with ExitStack() as stack:
        p = Partner(root, provider=provider)
        with store(root, **cfg) as initial:
            orders = register(initial, amounts, one_operator, scheduling=scheduling)
            o = orders[0]
            c, routes = p.configure(
                stack,
                initial,
                root,
                o.source,
                o.item,
                reply(o.quantity, available) if provider is None else None,
                b"" if provider is None else None,
                quantity=o.quantity,
            )
            if provider is None:
                setup_source(p, c.tokens, orders, available)
            else:
                require(
                    one_operator and scheduling, "dedicated synthetic schedule only"
                )
                for index, row in enumerate(orders[1:], 2):
                    p.sources[p.employee][row.source] = index
                    provider.add_order(index, replace(p.authority, document=row.source))
        assignments = (
            [(o.source, o.target, "product", o.item) for o in orders]
            if one_operator
            else None
        )
        a, port, actor, desk, _ = stack.enter_context(
            opened(root, c, routes, stock_orders=assignments, item=o.item, **cfg)
        )
        for name in TEAM:
            if name != "qa":
                ref = c.call(name, "workspace.open")["session"]
                for o in orders[1:]:
                    if name == o.actor:
                        session = port.workspaces.for_host(ref)
                        o.desk = a.erp.workspace(
                            session.token,
                            o.item.company,
                            policy_revision="plan-1",
                            catalog=o.item.catalog,
                        )
                        intake(a, c, session, o)
        for o in orders:
            if o.actor == "qa":
                o.desk = desk
                intake(a, c, actor, o)
        f = Trial(a, c, port, p, orders)
        f.grant()
        yield f


def signals(day):
    return [
        i
        for i in day["briefing"]["items"]
        if i.get("inventory") == "combined_shortfall"
    ]


def notified(panel):
    return sorted(name for name, day in panel.items() if signals(day))


def example():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        with trial(root) as f:
            f.offer()
            for i in (0, 1):
                f.process(i)
                require(
                    f.read(i)["comparison"] == "compatible",
                    "expected an individual pass",
                )
            solo = f.panel()
            require(not notified(solo), "unapproved combination")
            f.grant()
            group = f.plan()
            f.approve(group)
            f.offer(group)
            f.process(0)
            partial = f.panel()
            require(not notified(partial), "premature alert")
            f.process(1)
            panel = f.panel()
            require(notified(panel) == list(VISIBLE), "wrong audience")
            changed = sorted(name for name in TEAM if panel[name] != solo[name])
            require(changed == list(VISIBLE), "unrelated agenda changed")
            traces = []
            for name in VISIBLE:
                day = panel[name]
                (item,) = signals(day)
                detail = f.client.call(
                    name, "workday.trace", revision=day["revision"], ref=item["ref"]
                )
                require(
                    detail["kind"] == "inventory"
                    and detail["shortfall"] == "8"
                    and {r["doc"] for r in detail["jobs"]}
                    == {o.target for o in f.orders},
                    "wrong impact",
                )
                traces.append((day["revision"], item["ref"]))
            f.provider.book.revoke(f.orders[0].scope)
            after = f.panel()
            require(not notified(after), "stale results")
            for name, (revision, ref) in zip(VISIBLE, traces, strict=True):
                f.client.call(name, "workday.trace", 409, revision=revision, ref=ref)
            return dict(
                synthetic=True,
                desks=len(TEAM),
                requirements=[o.quantity for o in f.orders],
                available="42",
                unit="kg",
                separate=notified(solo),
                only_one_proof=notified(partial),
                together=notified(panel),
                shortfall=detail["shortfall"],
                changed=changed,
                after_withdrawal=notified(after),
                source=f.provider.book.counts(),
            )


def single_steward():
    """One warehouse employee owns all 16 reads, each for a different order."""
    with (
        tempfile.TemporaryDirectory() as d,
        trial(Path(d), ("2",) * 16, available="30", one_operator=True) as f,
    ):
        require(len({o.desk for o in f.orders}) == 1, "unexpected warehouse workspace")
        group = f.plan()
        f.approve(group)
        f.offer(group)
        pins = {o.review["pin"] for o in f.orders}
        require(len(pins) == 16, "shared confirmation")
        a, b = f.orders[:2]
        f.client.call(
            a.actor, "workspace.read", 409, job=a.handle, accept_stock=b.review["pin"]
        )
        require(f.provider.book.counts()["issued"] == 0, "borrowed confirmation")
        for i in range(15):
            f.process(i)
        partial = notified(f.panel())
        require(not partial, "incomplete set")
        f.process(15)
        panel = f.panel()
        require(notified(panel) == list(VISIBLE), "wrong audience")
        day = panel["lead"]
        (cue,) = signals(day)
        trace = f.client.call(
            "lead", "workday.trace", ref=cue["ref"], revision=day["revision"]
        )
        require(
            trace["shortfall"] == "2" and len(trace["jobs"]) == 16,
            "wrong combined shortfall",
        )
        f.app.erp.close(a.desk)
        closed = notified(f.panel())
        require(not closed, "retired desk")
        return dict(
            workspaces=1,
            orders=len(f.orders),
            distinct_confirmations=len(pins),
            quantity_per_order="2",
            available="30",
            unit=trace["unit"],
            shortfall=trace["shortfall"],
            after_15=partial,
            after_16=notified(panel),
            after_close=closed,
            source=f.provider.book.counts(),
        )


def _cut(root, point):
    """Only in a disposable child with a fresh synthetic directory."""
    root.mkdir(mode=0o700, exist_ok=False)
    with trial(root) as f:
        group = f.plan()
        f.approve(group)
        f.offer(group)
        f.process(0)

        def trip(current):
            if current == point and _receipts(f.app) == 2:
                os._exit(73)

        # The source has already committed both reads. Interrupt the second
        # Office transaction before a success response or a live comparison.
        f.app.fault = trip
        f.process(1)
        raise AssertionError("Missing transaction interruption")


def _receipts(app):
    return app.one("SELECT count(*) FROM tool_audit WHERE op='erp.inventory.preview'")[
        0
    ]


def recovery():
    results = {}
    for point, count in (("before_commit", 1), ("after_commit", 2)):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "crash"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-ISB",
                    "-Werror",
                    str(Path(__file__).resolve()),
                    "--cut",
                    str(root),
                    point,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
            )
            require(
                proc.returncode == 73 and not proc.stdout and not proc.stderr,
                "wrong exit",
            )
            book = Book(root / "fixture.db")
            original = book.counts()
            require(
                original == dict(issued=2, spent=2, recorded=2, verified=2, revoked=0),
                "provider prefix",
            )
            with store(root) as a:
                require(
                    a.one("PRAGMA quick_check")[0] == "ok"
                    and not a.one("PRAGMA foreign_key_check"),
                    "broken store",
                )
                require(
                    _receipts(a)
                    == count
                    == a.one("SELECT count(*) FROM inventory_heads")[0],
                    "receipt or version split",
                )
                require(
                    not a.erp._grants and not a.erp._facts, "recovered a personal grant"
                )
                views = {name: a.workday(name) for name in TEAM}
                require(not notified(views), "revived a stock conclusion")
                require(
                    not a.one("SELECT 1 FROM proposals"), "unexpected external work"
                )
            require(book.counts() == original, "replayed a read")
            results[point] = dict(
                source=original,
                office_receipts=count,
                live_grants=0,
                alerted_after_restart=notified(views),
                second_reply="UNKNOWN",
                additional_reads=0,
            )
    return results


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(
            json.dumps(
                dict(
                    example=example(),
                    single_steward=single_steward(),
                    recovery=recovery(),
                ),
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
        )
    elif (
        len(sys.argv) == 4
        and sys.argv[1] == "--cut"
        and sys.argv[3] in ("before_commit", "after_commit")
    ):
        _cut(Path(sys.argv[2]), sys.argv[3])
    else:
        raise SystemExit("Run without arguments for the local exercise")
