"""Ten synthetic coworkers. Compare separate jobs with and without an approved early warning."""

from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_authority import Office, Offline
from qa_backend import require
from qa_coordination import Client, loopback
from qa_order_signals import STAFF, INPUTS, RULES, units

VALUES = {
    "promise": "2032-04-10",
    "ready": "2032-04-09",
    "start": "2032-04-05",
    "arrival": "2032-04-05",
    "demand": units("20"),
    "available": units("24", review_required=False),
}
SHORT = units("17", review_required=False)
LATE = "2032-04-07"
ROUTES = {
    "shipment": ("sales", "production"),
    "parts": ("buyer", "production"),
    "balance": ("warehouse", "production"),
}


def warnings(items):
    return [i for i in items if i["action"] == "review_delivery"]


class Workshop:
    """Provision three distinct uses. The sales desk cannot open either upstream job."""

    def __init__(self, root, *, watch=True, record=False):
        self.root = root
        self.watch = watch
        self.now = 1_900_000_000.0
        self.app = None
        self.rows, self.jobs, self.steps = {}, {}, {}
        self.versions = {}
        self.events = {}
        self.record = record

    @contextmanager
    def session(self):
        self.app = Office(self.root, Offline(), workers=0, clock=lambda: self.now)
        try:
            if not self.jobs:
                self.configure()
            with loopback(self.app, self.client, None):
                yield self
        finally:
            self.app.stop()
            self.app = None

    def configure(self):
        a = self.app
        staff = list(STAFF)
        self.client = Client(
            a.seed(
                staff,
                dict(orders=staff, records=staff),
                [
                    ("issuers", "records", staff[:4]),
                    ("reviewers", "orders", ["sales", "production"]),
                    ("desk", "orders", staff[:5] + ["finance1"]),
                    (
                        "shipping",
                        "orders",
                        ["sales", "production", "manager", "finance1"],
                    ),
                    ("notices", "orders", ["sales", "export", "finance1", "manager"]),
                    ("sourcing", "orders", ["production", "buyer"]),
                    ("picking", "orders", ["production", "warehouse"]),
                ],
            )
        )
        for slot in VALUES:
            who, topic = INPUTS[slot]
            source = a.create(who, "records", "Private " + slot, "source-" + slot)[
                "doc"
            ]
            row = dict(slot=slot, team="issuers", source=source, topic=topic)
            if self.record and slot == "arrival":
                row["record"] = dict(id="purchase-71", watch=[topic], ignore=["note"])
            self.rows[slot] = row
        for spec in [RULES[1], RULES[2], RULES[0]]:
            name = spec["id"]
            who, partner = ROUTES[name]
            doc = a.create(who, "orders", "Job " + name, "doc-" + name)["doc"]
            self.jobs[name] = doc
            for actor in [partner] + (
                ["export", "finance1", "manager"] if name == "shipment" else []
            ):
                for right in ("read", "discover", "edit"):
                    if actor == "finance1" and right == "edit":
                        continue
                    a.rule(
                        who,
                        doc,
                        "p:" + actor,
                        right,
                        True,
                        None,
                        "grant-" + name + "-" + actor + "-" + right,
                    )
            if name == "shipment" and self.watch:
                spec = dict(
                    spec,
                    watch=dict(
                        team="notices",
                        inputs=[
                            dict(doc=self.jobs["parts"], check="parts", allow_days=1),
                            dict(doc=self.jobs["balance"], check="balance"),
                        ],
                    ),
                )
            for key in ("need", "supply"):
                self.steps[spec[key]] = name
            a.configure_release(
                "local-operator",
                doc,
                "deliver" if name == "shipment" else "plan",
                "reviewers",
                "desk",
                [self.rows[spec[k]] for k in ("need", "supply")],
                dict(orders="factory", records="factory"),
                "configure-" + name,
                checks=[spec],
            )

    def call(self, who, op, status=200, **data):
        return self.client.call(who, op, status, **data)

    def initial(self, *, arrival=VALUES["arrival"], stock=VALUES["available"]):
        for slot, value in dict(VALUES, arrival=arrival, available=stock).items():
            who, _ = INPUTS[slot]
            body = (
                self.document(value)
                if "record" in self.rows[slot]
                else "Synthetic " + slot
            )
            self.versions[slot] = self.client.issue(
                who, self.rows[slot]["source"], body
            )
            self.update(slot, value)

    @staticmethod
    def document(value, note="original"):
        return encode(
            dict(
                format="prytaneia.record.v1",
                id="purchase-71",
                fields={"purchase.expected_on": value, "note": note},
            )
        )

    def confirm(self, slot, value):
        who, topic = INPUTS[slot]
        self.events[slot] = self.call(
            who,
            "field.set",
            doc=self.rows[slot]["source"],
            topic=topic,
            version=self.versions[slot],
            value=value,
            expected=self.events.get(slot, 0),
        )["event"]

    def inspect(self, slot, *, share=True):
        who, _ = INPUTS[slot]
        check = self.steps[slot]
        fields = dict(doc=self.jobs[check], slot=slot)
        if self.watch and share and check != "shipment":
            fields["delivery"] = dict(
                target=self.jobs["shipment"], dispatch="shipment", check=check
            )
        return self.call(who, "basis.inspect", **fields)

    def decision(self, slot, *, share=True, ttl=3600):
        preview = self.inspect(slot, share=share)
        row = {
            k: preview[k]
            for k in ("doc", "slot", "expected", "source", "version", "event", "anchor")
        }
        if ttl and share and "shared_offer" in preview:
            row["shared"] = preview["shared_offer"]
        if not ttl:
            row.update(version=None, event=None, anchor=None)
        return dict(row, active=bool(ttl), expires=self.now + ttl if ttl else None)

    def release(self, slot, **kwargs):
        return self.call(
            INPUTS[slot][0], "basis.decide", **self.decision(slot, **kwargs)
        )

    def update(self, slot, value, **kwargs):
        self.confirm(slot, value)
        self.release(slot, **kwargs)

    def volunteer(self, ttl=600):
        p = dict(
            doc=self.jobs["shipment"],
            slot="ready",
            role="source",
            expires=self.now + ttl,
        )
        v = self.call("production", "contact.preview", **p)
        return self.call(
            "production",
            "contact.offer",
            pin=v["pin"],
            nonce="join-" + str(len(self.client.calls)),
            **p,
        )["offer"]

    def day(self, who="sales"):
        return self.call(who, "workday.get")

    def trace(self, day, who="sales", status=200):
        (item,) = warnings(day["briefing"]["items"])
        return self.call(
            who, "workday.trace", status, revision=day["revision"], ref=item["ref"]
        )


def sample(f, name, expected, comparisons):
    """Each employee uses their own HTTP token, with no query or send as a side effect."""
    a = f.app
    before = a.checkpoint()
    views = {who: f.day(who) for who in STAFF}
    alerts = []
    pairs = {}
    for who, day in views.items():
        items = day["briefing"]["items"]
        for item in warnings(items):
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
                },
                "unsafe summary",
            )
            require(
                item["doc"] == f.jobs["shipment"] and item["dispatch"] == "shipment",
                "wrong shipment",
            )
            alerts.append(who)
        for item in items:
            if item.get("comparison"):
                pairs.setdefault(item["comparison"], []).append(who)
    require(alerts == (["sales"] if f.watch and expected else []), name + " audience")
    require(
        pairs == {key: sorted(ROUTES[key], key=STAFF.index) for key in comparisons},
        name + " local checks",
    )
    require(a.checkpoint() == before, "a read changed state")
    return views, dict(stage=name, review=alerts, comparisons=pairs)


def run(watch=True):
    with tempfile.TemporaryDirectory() as d:
        f = Workshop(Path(d), watch=watch)
        rows = []

        def observe(name, expected, *checks):
            views, result = sample(f, name, expected, checks)
            rows.append(result)
            return views

        with f.session():
            f.initial()
            f.volunteer()
            first = observe("on_time", False)
            f.update("arrival", "2032-04-06")
            observe("within_allowance", False, "parts")
            f.update("arrival", LATE, share=False)
            before = observe("local_only", False, "parts")
            f.release("arrival")
            active = observe("two_days_late", True, "parts")
            require(first["sales"] == before["sales"], "local information escaped")
            audience = sorted(who for who in STAFF if before[who] != active[who])
            require(
                audience
                == (
                    ["buyer", "production", "sales"]
                    if watch
                    else ["buyer", "production"]
                ),
                "irrelevant work",
            )
            sales = active["sales"]
            if watch:
                detail = f.trace(sales)
                require(
                    detail
                    == dict(
                        kind="delivery_watch",
                        state="review_required",
                        slot="ready",
                        doc=f.jobs["shipment"],
                        dispatch="shipment",
                        operation="flow.get",
                        contacts=[dict(person="production", expires=f.now + 600)],
                    ),
                    "unsafe trace",
                )
                require(
                    sales["first"] == warnings(sales["briefing"]["items"])[0]["ref"],
                    "priority",
                )
            for name in ("parts", "balance"):
                f.call("sales", "basis.get", 404, doc=f.jobs[name])
            f.update("available", SHORT)
            both = observe("both_risks", True, "parts", "balance")
            f.update("arrival", VALUES["arrival"])
            stock = observe("only_stock", True, "balance")
            require(
                both["sales"] == sales == stock["sales"],
                "secondary facts changed the sales view",
            )
            f.call(
                "sales",
                "briefing.mark",
                revision=sales["briefing"]["revision"],
                nonce="end",
                return_at=f.now + 700,
            )
            f.now += 720
        with f.session():
            restored = observe("back_at_desk", True, "balance")
            if watch:
                (item,) = warnings(restored["sales"]["briefing"]["items"])
                require(
                    item["change"] == "ongoing"
                    and f.trace(restored["sales"])["contacts"] == [],
                    "lost continuity",
                )
            f.update("ready", "2032-04-12")
            observe("confirmed_late", False, "shipment", "balance")
            f.update("ready", VALUES["ready"])
            live = observe("aligned_again", True, "balance")
            f.release("available", ttl=0)
            observe("permission_withdrawn", False)
            if watch:
                f.trace(live["sales"], status=409)
            f.release("available")
            observe("current_shortage", True, "balance")
            f.update("available", VALUES["available"])
            observe("restocked", False)
            require(
                f.app.one("SELECT count(*) FROM proposals")[0] == 0
                and f.app.one("SELECT count(*) FROM tasks")[0] == 0,
                "unexpected send or inference",
            )
        return dict(
            enabled=watch,
            people=len(STAFF),
            samples=rows,
            changed_on_permission=audience,
            sales_unchanged_when_cause_changes=True,
            calls=len(f.client.calls),
            restarts=1,
            sends=0,
            model_calls=0,
        )


if __name__ == "__main__":
    print(encode(dict(unlinked=run(False), linked=run(True))))
