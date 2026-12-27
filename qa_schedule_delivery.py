"""Multi-order handoff on local TLS, employee workspaces and a disposable store."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
import tempfile
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_files import sha
from office_inventory_source import GroupRight
from qa_backend import require
from qa_schedule_data import batch_plan, demand, sequence
from qa_stock_groups import ROUTE, VISIBLE, trial


def decide(f, order, slot, value, *, prior=0, share=True):
    actor, doc, version, topic = order.dates[slot]
    event = f.client.call(
        actor,
        "field.set",
        doc=doc,
        version=version,
        topic=topic,
        value=value,
        expected=prior,
    )["event"]
    v = f.client.call(actor, "basis.inspect", doc=order.target, slot=slot)
    require(v["shared_offer"]["use"] == "schedule_dates_v1", "wrong date approval")
    f.client.call(
        actor,
        "basis.decide",
        active=True,
        expires=f.app.now() + 3600,
        **{
            k: v[k]
            for k in ("doc", "slot", "expected", "source", "version", "event", "anchor")
        },
        **({"shared": v["shared_offer"]} if share else {}),
    )
    return event


def approve(f, group):
    book = f.provider.book
    if f.provider.external_fixture:
        book.approve_schedule(group, tuple(o.scope for o in f.orders))
        return
    with book.transaction() as db:
        for i, o in enumerate(f.orders, 1):
            right = book._current(db, i)
            version = db.execute(
                "SELECT revision FROM source WHERE id=?", (i,)
            ).fetchone()[0]
            consent = GroupRight(
                right.fingerprint(),
                o.scope,
                version,
                group.pin,
                sha(
                    encode(
                        [
                            o.item.company,
                            o.item.sku,
                            o.item.warehouse,
                            o.item.unit,
                            version,
                        ]
                    ).encode()
                ),
                demand(o.item),
                schedule=True,
            )
            db.execute(
                "INSERT INTO consents VALUES(?,?)", (o.scope, encode(asdict(consent)))
            )


def plan(f):
    return f.port.schedule_plan(ROUTE, [o.entry() for o in f.orders])


def start(f):
    group = plan(f)
    approve(f, group)
    f.offer(group)
    require(
        all(o.review["use"] == "schedule_options" for o in f.orders), "wrong purpose"
    )
    require(
        len(f.orders) == len({o.review["pin"] for o in f.orders}), "reused confirmation"
    )
    return group


def signals(day):
    return [
        row
        for row in day["briefing"]["items"]
        if row.get("inventory") == "schedule_options"
    ]


def readers(panel):
    return sorted(name for name, day in panel.items() if signals(day))


def trace(f, actor="lead", day=None, status=200):
    day = day or f.client.call(actor, "workday.get")
    (item,) = signals(day)
    return f.client.call(
        actor, "workday.trace", status, revision=day["revision"], ref=item["ref"]
    )


@contextmanager
def exercise(
    *,
    provider=None,
    items=None,
    amounts=("42", "42"),
    available="9",
    one_operator=False,
    clock=None,
    root=None,
    with_dates=True,
):
    items = items or sequence(len(amounts))
    with (
        tempfile.TemporaryDirectory() if root is None else nullcontext(root) as tmp,
        trial(
            Path(tmp),
            amounts,
            available,
            scheduling=items,
            provider=provider,
            one_operator=one_operator,
            clock=clock,
        ) as f,
    ):
        if provider is None:
            f.provider.book.packet = lambda permit, revision: batch_plan(
                items, revision
            )
        f.events = {}
        if with_dates:
            for i, o in enumerate(f.orders):
                for slot, value in (
                    ("ready", "2030-01-01"),
                    ("promise", "2030-01-04" if not i else "2030-01-02"),
                ):
                    f.events[i, slot] = decide(f, o, slot, value)
        yield f


def example():
    with exercise() as f:
        start(f)
        f.process(0)
        require(not readers(f.panel()), "partial group exposed")
        f.process(1)
        live = f.panel()
        require(readers(live) == list(VISIBLE), "unexpected schedule audience")
        report = trace(f)["schedule"]
        require(report["review"] and report["advisory_only"], "unexpected authority")
        require(
            report["conflicts"] == ["shared_line", "shared_material", "shared_stock"],
            "wrong competition",
        )
        base, change = report["options"]
        require(
            base["totals"]["late"] == 1 and change["totals"]["late"] == 0, "wrong delay"
        )
        require(
            change["earlier"] == [f.orders[1].target]
            and change["later"] == [f.orders[0].target],
            "wrong targets",
        )
        f.provider.book.revoke(f.orders[0].scope)
        after = f.panel()
        require(not readers(after), "stale schedule")
        trace(f, day=live["lead"], status=409)
        return dict(
            synthetic=True,
            production=False,
            desks=len(live),
            recipients=len(readers(live)),
            after_revocation=len(readers(after)),
            conflicts=report["conflicts"],
            search_complete=report["search_complete"],
            options=[
                dict(
                    policies=r["policies"],
                    totals=r["totals"],
                    dispatch=[o["planned_on"] for o in r["orders"]],
                )
                for r in report["options"]
            ],
            proofs=f.provider.book.counts(),
        )


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit("No inputs accepted")
    print(encode(example()))
