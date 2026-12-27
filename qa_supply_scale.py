"""Offline sensitivity exercise. No importer, real endpoints or ERP identity.

Two anonymous positive kg scalars at most, no user-selected dates or plans.
A historic run size, when supplied, is a what-if ceiling on one hypothetical
shift. It is neither a capacity forecast nor a statement about stock on hand.
"""

from decimal import Decimal, ROUND_DOWN

from central import encode
from office_supply import qty
from qa_backend import require
from qa_inventory_delivery import DATES, Workshop
from qa_pipeline_inputs import preview
from qa_supply_delivery import SupplyPartner, sign


def _kg(n):
    amount = qty(n, positive=True)
    if amount >= 10**10 or amount.as_tuple().exponent < -3:
        raise ValueError("Expected a positive kg quantity at gram resolution")
    return amount


def _fmt(n):
    return format(n, "f")


def exercise(quantity, ceiling):
    """Use the exact synthetic ten-desk path. Report only qualitative outcomes."""
    demand = _kg(quantity)
    cap = None if ceiling is None else _kg(ceiling)
    # Keep the nine-kilogram opening assumption constant. Scale the whole
    # hypothetical job, preserving two unequal substitution quantities.
    gap = demand - 9
    if gap < Decimal("0.033"):
        raise ValueError("Outside the partial-stock stress case")
    ratio = (gap / 33).quantize(Decimal("0.001"), rounding=ROUND_DOWN)
    original, actual = 10 * ratio, 8 * ratio
    inbound = gap - 2 * original
    ordered = inbound + 7 * ratio

    class Sized(SupplyPartner):
        def configure(self, stack, app, root, doc, item, full, short, **kwargs):
            def simulated(available):
                return encode(
                    preview(
                        _fmt(available),
                        required_quantity=quantity,
                        status="ready"
                        if available >= demand
                        else "blocked_insufficient_inventory",
                        can_fulfill=available >= demand,
                        shortage_quantity=_fmt(max(Decimal(0), demand - available)),
                    )
                ).encode()

            return super().configure(
                stack,
                app,
                root,
                doc,
                item,
                simulated(demand),
                simulated(Decimal(9)),
                quantity=quantity,
                **kwargs,
            )

        def packet(self, grant, revision):
            data = super().packet(grant, revision)
            data["lines"][0]["quantity"] = quantity
            data["stocks"][1]["quantity"] = _fmt(original)
            data["stocks"][2]["quantity"] = _fmt(actual)
            job = data["works"][0]
            job["output"] = job["materials"][0]["quantity"] = _fmt(gap)
            job["substitutions"][0].update(original=_fmt(original), actual=_fmt(actual))
            if cap is None:
                job["slots"] = []
            for slot in job["slots"]:
                slot["capacity"] = ceiling
            purchase = data["purchases"][0]
            purchase.update(
                ordered=_fmt(ordered),
                received=_fmt(5 * ratio),
                cancelled=_fmt(2 * ratio),
            )
            purchase["loads"][0].update(
                sent=_fmt(ordered), received=_fmt(5 * ratio), cancelled=_fmt(2 * ratio)
            )
            return data

    lab = Workshop()
    lab.quantity = quantity
    outcome = {}
    with lab.start(partner=Sized, joint=True) as f, f.session():
        for mode in ("covered", "late"):
            f.owner.advance(mode)
            if outcome:
                f.c.call("qa", "erp.check", 404, scope=f.scope)
                f.alerts(False)
            sign(f)
            reply = f.read()
            require(
                reply["anchor"] is None
                and reply["preview_only"]
                and Decimal(reply["shortfall"]) == gap,
                "unbound what-if quantity",
            )
            result = f.a.erp._grants[f.scope].estimate.compare(
                DATES[1][-1], DATES[0][-1]
            )
            f.alerts(result.review)
            outcome[mode] = result.state
        counts = f.owner.book.counts()
        require(
            counts["verified"] == 2
            and counts["issued"] == 2
            and counts["revoked"] == 1,
            "rehearsal proof mismatch",
        )
    return outcome
