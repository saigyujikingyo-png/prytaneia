"""Synthetic four-source exercise. Loopback only, no external arguments."""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
import office_supply as supply
from qa_backend import require
from qa_inventory_delivery import DATES, SIGNERS, TEAM, Workshop
from qa_inventory_interop import Partner
from qa_pipeline_inputs import ITEM


def moment(day, hour):
    return f"2030-01-{day:02d}T{hour:02d}:00:00+08:00"


def batch(day):
    return dict(
        id=f"shift-{day}",
        line="line-1",
        start=moment(day, 8),
        end=moment(day, 13),
        capacity="33",
        release=moment(day, 15 if day == 1 else 17),
        status="booked",
        through=None,
    )


def packet(document="sample", revision=1, case="covered", item=ITEM):
    def pool(key, sku, warehouse, quantity):
        return dict(
            id=key,
            sku=sku,
            product="product-" + key,
            warehouse=warehouse,
            unit="kg",
            quantity=quantity,
            through=None,
        )

    load = dict(
        id="carrier-42",
        basis="carrier",
        sent="20",
        received="5",
        cancelled="2",
        departed="2029-12-27T01:00:00+08:00",
        eta="2029-12-31T15:00:00+08:00",
        release=moment(1, 7),
        through=None,
        status="allocated",
    )
    purchase = dict(
        id="po-42",
        pool="a",
        unit="kg",
        ordered="20",
        received="5",
        cancelled="2",
        loads=[load],
    )
    swap = dict(
        id="swap-42",
        replaces="feed",
        original="10",
        pool="b",
        actual="8",
        unit="kg",
        state="confirmed",
    )
    job = dict(
        id="job-42",
        pool="main",
        unit="kg",
        output="33",
        priority=1,
        status="allocated",
        materials=[dict(id="feed", pool="a", unit="kg", quantity="33")],
        substitutions=[swap],
        slots=[batch(1), batch(2)],
    )
    busy = []
    if case in ("late", "tight"):
        load["release"] = moment(1, 9)
        if case == "tight":
            job["slots"][1]["release"] = moment(2, 16)
    elif case == "expected":
        load.update(
            basis="expected", departed=None, sent="13", received="0", cancelled="0"
        )
    elif case == "pending":
        swap["state"] = "proposed"
    elif case == "blocked":
        busy = [
            dict(id="occupied", line="line-1", start=moment(1, 7), end=moment(2, 14))
        ]
    elif case != "covered":
        raise ValueError("Unrecognized rehearsal")
    return dict(
        schema=supply.MODE,
        company=item.company,
        document=document,
        revision=revision,
        as_of="2029-12-28T08:00:00+08:00",
        cutoffs=[moment(d, 16) for d in range(1, 5)],
        lines=[dict(id="order-line", pool="main", unit="kg", quantity="42")],
        stocks=[
            pool("main", item.sku, item.warehouse, None),
            pool("a", "raw-1", "warehouse-r", "10"),
            pool("b", "raw-2", "warehouse-r", "8"),
        ],
        purchases=[purchase],
        works=[job],
        busy=busy,
    )


class SupplyPartner(Partner):
    def __init__(self, root, *, provider=None):
        super().__init__(root, provider=provider)
        if provider is None:
            self.cases = ["covered"]
            self.book.packet = self.packet

    def packet(self, grant, revision):
        return packet(self.authority.document, revision, self.cases[revision - 1])

    def advance(self, case, *, full=False):
        self.cases.append(case)
        self.book.change(self.full if full else self.short)


def sign(f):
    f.assign()
    for person in SIGNERS:
        f.consent(person)


def example():
    rows = []
    with Workshop().start(partner=SupplyPartner, joint=True) as f, f.session():
        for name, want in (
            ("expected", "unknown"),
            ("pending", "unknown"),
            ("blocked", "blocked"),
            ("late", "late"),
            ("tight", "tight"),
            ("covered", "forecast"),
            ("replenished", "ready"),
        ):
            full = name == "replenished"
            f.owner.advance("covered" if full else name, full=full)
            if rows:
                f.c.call("qa", "erp.check", 404, scope=f.scope)
                f.alerts(False)
            sign(f)
            result = f.read()
            private = f.a.erp._grants[f.scope].estimate
            outcome = private.compare(DATES[1][-1], DATES[0][-1])
            require(
                private.desk() == result["supply_review"] and outcome.state == want,
                "unexpected supply review",
            )
            require(
                result["preview_only"] and result["anchor"] is None,
                "unexpected release",
            )
            f.alerts(want not in ("forecast", "ready"))
            rows.append(
                dict(
                    case=name,
                    available=result["data"]["quantity"],
                    comparison=result["comparison"],
                    assessment=outcome.state,
                    planned_on=outcome.planned_on,
                    days_late=outcome.days_late,
                    reasons=private.reasons,
                    review_delivery=int(outcome.review),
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
