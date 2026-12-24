"""Enumerate an independent truth table over actual local requests and release decisions."""

from itertools import product
from pathlib import Path
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from qa_backend import require
from qa_delivery_watch import LATE, SHORT, VALUES, Workshop, sample
from qa_order_signals import STAFF, units


def matrix():
    # The oracle uses these scenario labels, never the server's policy or comparison code.
    days = (VALUES["arrival"], "2032-04-06", LATE)
    stock = {
        "enough": VALUES["available"],
        "short": SHORT,
        "unverified": units("17", review_required=True),
    }
    keys = ["start", "arrival", "demand", "available"]
    cases = []
    counts = {"parts": 0, "stock": 0, "both": 0}
    for late, delay, state in product((False, True), range(3), stock):
        # Separate synthetic companies for the 18 scenarios. Within a company,
        # change only the four disclosures. Keep the actual HTTP rate limit.
        with tempfile.TemporaryDirectory() as d, Workshop(Path(d)).session() as f:
            f.initial(arrival=days[delay], stock=stock[state])
            if late:
                f.update("ready", "2032-04-12")
            previous = None
            seen = {}
            active = []
            pairs = []
            if late:
                pairs.append("shipment")
            if delay:
                pairs.append("parts")
            if state != "enough":
                pairs.append("balance")
            for grants in product((False, True), repeat=len(keys)):
                for i, slot in enumerate(keys):
                    if previous is None or previous[i] != grants[i]:
                        f.release(slot, share=grants[i])
                previous = grants
                parts = delay == 2 and all(grants[:2])
                shortage = state == "short" and all(grants[2:])
                expected = not late and (parts or shortage)
                mask = "".join(str(int(grant)) for grant in grants)
                views, result = sample(
                    f, f"{late}/{delay}/{state}/{mask}", expected, pairs
                )
                # Same local commitments and same disclosed bit must give the same page.
                sales = views["sales"]
                require(
                    sales == seen.setdefault(expected, sales),
                    "hidden grant in response",
                )
                if result["review"]:
                    active.append(mask)
                    reason = (
                        "both" if parts and shortage else "parts" if parts else "stock"
                    )
                    counts[reason] += 1
            cases.append(
                dict(
                    dispatch_late=late,
                    delay_days=delay,
                    stock=state,
                    review_masks=active,
                )
            )
            require(
                f.app.one("SELECT count(*) FROM proposals")[0] == 0,
                "unexpected proposal",
            )
    require(counts == {"parts": 11, "stock": 11, "both": 1}, "truth table")
    return dict(
        synthetic=True,
        cases=len(cases) * 16,
        employee_views=len(cases) * 16 * len(STAFF),
        grants_in_order=keys,
        alerts_by_cause=counts,
        rows=cases,
    )


if __name__ == "__main__":
    print(encode(matrix()))
