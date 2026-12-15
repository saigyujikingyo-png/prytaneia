"""Measure ten concurrent shift reads and a changing order on local synthetic data."""

import argparse
import json
from math import ceil
from pathlib import Path
import tempfile
from time import monotonic_ns

from office_authority import Office, Offline
from qa_backend import require
from qa_coordination import Client, loopback
from qa_order_signals import units
from qa_shared_work import REVIEWERS, SELLERS, STAFF, Shop, ten_desks, observe_cache


def p95(values):
    return sorted(values)[ceil(len(values) * 0.95) - 1]


def observe(a, shop, client, orders, ahead):
    # Identical marks and horizons on both paths. Only the reader differs.
    for who in STAFF:
        day = client.call(who, "briefing")
        client.call(
            who,
            "briefing.mark",
            revision=day["revision"],
            nonce=shop.nonce(),
            return_at=a.now() + 900,
        )
    startup = None
    if ahead:
        start = monotonic_ns()
        a.enable_preparation()
        with a.cv:
            require(
                observe_cache(a, lambda: len(a._prepared) == len(STAFF), 10),
                "initial plan",
            )
            startup = monotonic_ns() - start
    samples = []
    for step, qty in enumerate(["2", "1"] * 10):
        order = orders[0]
        start = monotonic_ns()
        shop.update(order["need"], units(qty))
        shop.release(order, "need", ttl=1200)
        updated = monotonic_ns()
        # Start all reads immediately. Never wait for a warm cache.
        elapsed = {}
        views = ten_desks(client, elapsed=elapsed)
        read = monotonic_ns()
        reached = []
        for who, day in views.items():
            items = day["briefing"]["items"] + day["reminders"]
            refs = [ref for row in day["agenda"] for ref in row["refs"]]
            require(sorted(refs) == sorted(i["ref"] for i in items), "lost action")
            if any("shared" in i for i in items):
                reached.append(who)
        target = sorted(REVIEWERS + ["warehouse"]) if qty == "2" else []
        require(sorted(reached) == target, "outdated or unauthorized aggregate")
        settled = None
        if ahead:
            with a.cv:
                require(
                    observe_cache(
                        a,
                        lambda: all(
                            a._prepared.get(who, [None])[0] == view["revision"]
                            for who, view in views.items()
                        ),
                        10,
                    ),
                    "night reader behind",
                )
                settled = monotonic_ns() - updated
        samples.append(
            dict(
                step=step,
                quantity=qty,
                observers=sorted(reached),
                write_pair_ns=updated - start,
                reads_ns=elapsed,
                round_ns=read - updated,
                verified_after_reads_ns=settled,
            )
        )
    return dict(
        preparation=ahead,
        initial_prepare_ns=startup,
        samples=samples,
        p95_http_ns=p95([ns for s in samples for ns in s["reads_ns"].values()]),
        p95_write_pair_ns=p95([s["write_pair_ns"] for s in samples]),
        p95_round_ns=p95([s["round_ns"] for s in samples]),
    )


def burst(a, shop, client, orders, ahead):
    """Consecutive writes with no wait for a reader between transactions."""
    raw = []
    start = monotonic_ns()
    for i in range(60):
        order = orders[i % len(orders)]
        t = monotonic_ns()
        shop.update(order["need"], units("1" if 20 <= i < 40 else "2"))
        shop.release(order, "need", ttl=1200)
        raw.append(monotonic_ns() - t)
    end = monotonic_ns()
    final = ten_desks(client)
    totals = {}
    for who, view in final.items():
        alerts = [item for item in view["briefing"]["items"] if "shared" in item]
        if alerts:
            (one,) = alerts
            detail = client.call(who, "shared.get", ref=one["ref"])
            totals[who] = detail["requested"]
    require(
        totals == {p: "40" for p in [*REVIEWERS, "warehouse"]},
        "final cross-order total",
    )
    if ahead:
        require(
            observe_cache(
                a,
                lambda: all(
                    a._prepared.get(who, [None])[0] == day["revision"]
                    for who, day in final.items()
                ),
                10,
            ),
            "reader did not converge",
        )
    return dict(
        write_pairs_ns=raw,
        p95_write_pair_ns=p95(raw),
        duration_ns=end - start,
        checked_ns=monotonic_ns() - end,
        visible_totals=totals,
    )


def run():
    result = dict(synthetic=True, model="off", staff=len(STAFF), orders=20, arms=[])
    for ahead in (False, True):
        with tempfile.TemporaryDirectory() as d:
            a = Office(d, Offline(), workers=0, clock=lambda: 2_000_000_000.0)
            try:
                shop = Shop(a)
                stock = shop.supply("20")
                orders = []
                for i in range(result["orders"]):
                    order = shop.order(stock, "1", seller=SELLERS[i % 2])
                    shop.release(order, ttl=1200)
                    orders.append(order)
                client = Client(shop.tokens)
                with loopback(a, client, None):
                    arm = observe(a, shop, client, orders, ahead)
                    arm["burst"] = burst(a, shop, client, orders, ahead)
                    result["arms"].append(arm)
            finally:
                a.stop()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = run()
    with args.out.open("x") as file:
        json.dump(result, file, sort_keys=True, indent=2)
        file.write("\n")
    for arm in result["arms"]:
        print(
            json.dumps({k: v for k, v in arm.items() if k not in ("samples", "burst")})
        )
