"""Ten synthetic desks, one order, one independent inventory check, one alert.

No URL, file or credential arguments. The local unit run uses the reference
issuer. The isolated ERP test supplies its own source instead of fixture bytes.
"""

from contextlib import contextmanager, ExitStack
from decimal import Decimal
from pathlib import Path
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_inventory_watch import route
from qa_backend import require
from qa_coordination import Client, loopback
from qa_inventory_interop import Partner, _order
from qa_office_pipelines import TEAM
from qa_pipeline_inputs import ITEM, preview
from qa_service_recovery import opened, store
from qa_workweek import OP, apply, role

SALES = "viewer"
SIGNERS = ("planner", "qa")
DATES = (
    ("promise", "lead", "ship.promised", "2030-01-02"),
    ("ready", "editor", "ship.earliest", "2030-01-01"),
)


def _allow(app, owner, doc, who, *rights):
    for right in rights:
        app.rule(owner, doc, "p:" + who, right, True, None, f"{who}-{right}")


def _parts(a, c, item):
    source = {}
    rows = []
    for slot, actor, topic in (
        ("start", "engineer", "production.need_by"),
        ("arrival", "buyer", "purchase.expected_on"),
    ):
        doc = c.call(actor, "create", project="works", title=slot)["doc"]
        source[slot] = (
            actor,
            topic,
            doc,
            c.issue(actor, doc, "Material dates of " + item.order),
        )
        rows.append(dict(slot=slot, team="materials", source=doc, topic=topic))
    job = c.call("buyer", "create", project="sales", title="Materials")["doc"]
    _allow(a, "buyer", job, "engineer", "read", "edit", "discover")
    a.configure_release(
        OP,
        job,
        "parts",
        "reviewers",
        "sourcing",
        rows,
        {"works": item.company, "sales": item.company},
        "parts-plan",
        checks=[
            dict(
                id="parts",
                kind="materials",
                need="start",
                supply="arrival",
                team="sourcing",
            )
        ],
    )
    return job, source


def register(a, item, with_parts, joint=False, prepare=None):
    extras = ["buyer", "engineer"] if with_parts else []
    teams = (
        [("materials", "works", extras), ("sourcing", "sales", extras)]
        if extras
        else []
    )
    c = Client(
        a.seed(
            TEAM,
            {
                "works": ["qa", "planner", "clerk", *extras],
                "sales": ["lead", "editor", SALES, "manager", *extras],
            },
            [
                *teams,
                ("quality", "works", ["qa"]),
                ("reviewers", "sales", ["lead"]),
                ("offers", "sales", ["lead", "editor"]),
                ("calendar", "sales", ["lead", "editor"]),
                ("dispatch", "sales", [SALES, "manager"]),
                ("notify", "sales", [SALES]),
            ],
        )
    )
    with loopback(a, c, None):
        doc = c.call("qa", "create", project="works", title="Synthetic order")["doc"]
        version = c.issue("qa", doc, "Confirm quantity of order " + item.order)
        _allow(a, "qa", doc, "planner", "read", "publish", "discover")
        offer = c.call("lead", "create", project="sales", title="Inventory review")[
            "doc"
        ]
        _allow(a, "lead", offer, "editor", "read", "edit", "discover")
        a.configure_release(
            OP,
            offer,
            "offer",
            "reviewers",
            "offers",
            [
                dict(
                    slot="product",
                    team="quality",
                    source=doc,
                    topic="stock.required",
                    erp=dict(
                        view="inventory.available",
                        resource=item.resource,
                        unit=item.unit,
                    ),
                )
            ],
            {"works": item.company, "sales": item.company},
            "source-plan",
        )
        dates = {}
        rows = []
        for slot, who, topic, _ in DATES:
            source = c.call(who, "create", project="sales", title=slot)["doc"]
            dates[slot] = (source, c.issue(who, source, "Dates of " + item.order))
            rows.append(dict(slot=slot, team="calendar", source=source, topic=topic))
        prerequisites = [
            dict(doc=offer, supply="product")
            if joint
            else dict(doc=offer, inventory="product")
        ]
        parts = _parts(a, c, item) if with_parts else None
        if parts:
            prerequisites.append(dict(doc=parts[0], check="parts", allow_days=1))
        target = c.call(SALES, "create", project="sales", title="Dispatch")["doc"]
        _allow(a, SALES, target, "manager", "read", "edit", "discover")
        a.configure_release(
            OP,
            target,
            "shipment",
            "reviewers",
            "dispatch",
            rows,
            {"sales": item.company},
            "delivery-plan",
            checks=[
                dict(
                    id="ship",
                    kind="dispatch",
                    need="promise",
                    supply="ready",
                    team="dispatch",
                    watch=dict(team="notify", inputs=prerequisites),
                )
            ],
        )
    if prepare:
        prepare(a)
    records = []
    for person in TEAM:
        current = a.staff.current(OP, person)
        del current["revision"]
        if person == "qa":
            current["sources"] = role("qa", "member1")["sources"]
        records.append(current)
    apply(a, records, "ten-desks")
    return (
        doc,
        version,
        dates,
        dict(doc=offer, slot="product", target=target, dispatch="ship"),
        parts,
    )


class Workshop:
    quantity = "42"

    @contextmanager
    def start(
        self,
        item=ITEM,
        *,
        provider=None,
        partner=Partner,
        issuer_route=True,
        clock=None,
        with_parts=False,
        joint=False,
        prepare=None,
    ):
        self.item = item
        self.clock = {} if clock is None else {"clock": clock}
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            self.root = root = Path(folder)
            self.owner = partner(root, provider=provider)
            with store(root, **self.clock) as initial:
                self.doc, self.version, self.dates, self.link, self.parts = register(
                    initial, item, with_parts, joint, prepare
                )
                full, short = (
                    (None, None)
                    if provider is not None
                    else (encode(preview("42", company_code=item.company)).encode(),
                          encode(preview("9", company_code=item.company)).encode())
                )
                pin = route(initial, **self.link) if issuer_route else None
                self.c, self.routes = self.owner.configure(
                    stack,
                    initial,
                    root,
                    self.doc,
                    item,
                    full,
                    short,
                    delivery=pin,
                    **({"joint": True} if joint else {}),
                )
            yield self

    @contextmanager
    def session(self, *, first=True):
        with opened(
            self.root, self.c, self.routes, item=self.item, **self.clock
        ) as opened_office:
            self.a, self.port, self.employee, self.desk, self.server = opened_office
            for who in TEAM:
                if who != "qa":
                    self.c.call(who, "workspace.open")
            if first:
                self.run = _order(
                    self.a,
                    self.c,
                    self.employee.token,
                    self.doc,
                    self.version,
                    self.item,
                    author="planner",
                    quantity=self.quantity,
                )
                for slot, who, topic, value in DATES:
                    self.date(slot, who, topic, value)
            yield self

    def date(self, slot, who, topic, value, expected=0):
        doc, version = self.dates[slot]
        current = self.c.call(
            who,
            "field.set",
            doc=doc,
            version=version,
            topic=topic,
            value=value,
            expected=expected,
        )
        view = self.c.call(who, "basis.inspect", doc=self.link["target"], slot=slot)
        self.c.call(
            who,
            "basis.decide",
            active=True,
            expires=self.a.now() + 1800,
            **{
                k: view[k]
                for k in (
                    "doc",
                    "slot",
                    "expected",
                    "source",
                    "version",
                    "event",
                    "anchor",
                )
            },
        )
        return current["event"]

    def materials(self, arrival, *, previous=0):
        job, source = self.parts
        for slot, value in (("start", "2029-12-27"), ("arrival", arrival)):
            if previous and slot == "start":
                continue
            who, topic, doc, version = source[slot]
            current = self.c.call(
                who,
                "field.set",
                doc=doc,
                topic=topic,
                version=version,
                value=value,
                expected=previous,
            )
            preview = self.c.call(
                who,
                "basis.inspect",
                doc=job,
                slot=slot,
                delivery=dict(
                    target=self.link["target"], dispatch="ship", check="parts"
                ),
            )
            self.c.call(
                who,
                "basis.decide",
                active=True,
                expires=self.a.now() + 600,
                shared=preview["shared_offer"],
                **{
                    k: preview[k]
                    for k in (
                        "doc",
                        "slot",
                        "expected",
                        "source",
                        "version",
                        "event",
                        "anchor",
                    )
                },
            )
        return current["event"]

    def assign(self, *, delivery=True, ttl=240):
        self.scope = self.owner.handle = self.a.erp.delegate(
            self.desk,
            document=self.doc,
            purpose="offer",
            view="inventory.available",
            resource=self.item.resource,
            expires=self.a.now() + ttl,
            target=self.link["doc"],
            slot="product",
            share_conflict=True,
            delivery={k: self.link[k] for k in ("target", "dispatch")}
            if delivery
            else None,
        )
        self.job = self.port.offer(
            self.employee.ref,
            self.run,
            scope=self.scope,
            item=self.item,
        )
        return self.scope

    def consent(self, who, active=True, *, status=200):
        offer = self.c.call(who, "delivery.inspect", **self.link)
        require(offer["disclosure"] == "review_delivery_only", "ambiguous disclosure")
        return self.c.call(
            who,
            "delivery.decide",
            status,
            **self.link,
            pin=offer["pin"],
            active=active,
            nonce="consent-" + str(len(self.c.calls)),
        )

    def read(self, *, status=200):
        self.c.call("qa", "workspace.read", status, job=self.job)
        if status == 200:
            return self.c.call("qa", "erp.check", scope=self.scope)
        self.c.call("qa", "erp.check", 404, scope=self.scope)

    def alerts(self, expected):
        recipients = []
        views = {}
        for who in TEAM:
            day = views[who] = self.c.call(who, "workday.get")
            for item in day["briefing"]["items"]:
                if item["action"] == "review_delivery":
                    require(
                        set(item)
                        == {
                            "doc",
                            "purpose",
                            "action",
                            "dispatch",
                            "priority",
                            "change",
                            "ref",
                        }
                        and item["doc"] == self.link["target"]
                        and item["dispatch"] == "ship",
                        "unsafe or misdirected warning",
                    )
                    recipients.append(who)
        require(recipients == ([SALES] if expected else []), "incorrect alert audience")
        sales = views[SALES]
        require(
            not any(
                key in encode(sales)
                for key in (
                    self.doc,
                    self.link["doc"],
                    self.scope,
                    self.item.sku,
                    self.item.warehouse,
                    "stock.required",
                    "shortfall",
                    "arguments_sha256",
                    "inventory_receipt",
                    "LOT-12",
                )
            ),
            "upstream evidence crossed desks",
        )
        return sales


def example():
    with Workshop().start() as f, f.session():
        rows = []
        for name, body, expected in (
            ("baseline", f.owner.full, "42"),
            ("reservation", f.owner.short, "9"),
            ("release", f.owner.full, "42"),
        ):
            if rows:
                f.owner.book.change(body)
                f.c.call("qa", "erp.check", 404, scope=f.scope)
                f.alerts(False)
            f.assign()
            for person in SIGNERS:
                f.consent(person)
            result = f.read()
            require(
                Decimal(result["data"]["quantity"]) == Decimal(expected),
                "wrong projection",
            )
            require(
                result["preview_only"] and result["anchor"] is None,
                "unexpected release",
            )
            f.alerts(expected == "9")
            rows.append(
                dict(
                    step=name,
                    available=expected,
                    comparison=result["comparison"],
                    review_delivery=int(expected == "9"),
                )
            )
        return dict(
            synthetic=True,
            provider="reference",
            desks=len(TEAM),
            cases=rows,
            production=False,
            source=f.owner.book.counts(),
        )


if __name__ == "__main__":
    print(encode(example()))
