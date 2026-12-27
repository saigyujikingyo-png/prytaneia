"""Synthetic data for local multi-order rehearsal only. No addresses or files."""

from copy import deepcopy
from dataclasses import replace

from office_files import sha
from office_portfolio import MODE, Member
from office_supply import Stock
from qa_pipeline_inputs import ITEM
from qa_supply_delivery import moment, packet


def demand(item):
    return sha(("open:" + item.order).encode())


def sequence(count=2):
    return [replace(ITEM, order=f"{1257 + i:06d}") for i in range(count)]


def batch_plan(items, revision=1, *, repeat=True):
    """Both jobs have a mandate on one stock family, never two identical balances."""
    data = packet(revision=revision, item=items[0])
    data.pop("document")
    data.pop("lines")
    data.update(schema=MODE, orders=[])
    for i, row in enumerate(data["stocks"], 11):
        row["product"] = f"p-{i}"
    job = data["works"].pop()
    for i, item in enumerate(items, 1):
        work = deepcopy(job)
        work["id"] = f"work-{i}"
        work["priority"] = i
        work["substitutions"][0]["id"] += f"-{i}"
        for slot in work["slots"]:
            slot["id"] += f"-{i}"
        data["orders"].append(
            dict(
                id=demand(item),
                pool="main",
                quantity="42",
                unit="kg",
                rank=i,
                jobs=[work["id"]],
            )
        )
        data["works"].append(work)
    if repeat:
        data["stocks"][2]["quantity"] = "16"
        for pool, amount in (("main", "9"), ("a", "23")):
            load = dict(
                id="follow-" + pool,
                basis="dispatch",
                sent=amount,
                received="0",
                cancelled="0",
                departed="2029-12-27T01:00:00+08:00",
                eta=moment(2, 5),
                release=moment(2, 7),
                through=None,
                status="allocated",
            )
            data["purchases"].append(
                dict(
                    id="po-" + pool,
                    pool=pool,
                    unit="kg",
                    ordered=amount,
                    received="0",
                    cancelled="0",
                    loads=[load],
                )
            )
    return data


def orders(count=2, *, quantity="42", available="9"):
    items = sequence(count)
    data = batch_plan(items)
    members = []
    for i, item in enumerate(items):
        data["orders"][i]["quantity"] = quantity
        members.append(
            Member(
                f"order-{i + 1}",
                demand(item),
                sha(b"balance"),
                sha(b"lots"),
                Stock(item.sku, item.warehouse, item.unit, available, None),
                quantity,
                "2030-01-01",
                "2030-01-04" if i == 0 else "2030-01-02",
            )
        )
    return data, members


def stock_orders(amounts, available):
    data, members = orders()
    example, ref = data["orders"][0], members[0]
    data.update(purchases=[], works=[], stocks=data["stocks"][:1], orders=[])
    members = []
    for i, (item, amt) in enumerate(zip(sequence(len(amounts)), amounts, strict=True)):
        data["orders"].append(
            dict(example, id=demand(item), rank=i + 1, quantity=amt, jobs=[])
        )
        members.append(
            replace(
                ref,
                ref=f"order-{i + 1}",
                demand=demand(item),
                required=amt,
                stock=replace(ref.stock, available=available),
            )
        )
    return data, members
