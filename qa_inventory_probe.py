"""Offline review of paired synthetic ERP responses. No network or Office writes.

The CLI uses fixed public fixture identifiers. A private test can call audit()
with a Names object fixed BEFORE the experiment. Never derive it from replies.
"""

from base64 import b64decode, b64encode
from decimal import Decimal, localcontext, Context
from pathlib import Path
import sys
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import Rejected, encode
from office_availability import inspect_preview, preview_arguments
from office_connectors import inventory_revision
from office_wedrive import read_json
from qa_pipeline_inputs import preview


class Names(NamedTuple):
    company: str = "factory"
    sku: str = "P-01"
    missing: str = "absent"
    warehouse: str = "C2"
    protected: str = "line"


# Each row is an independently prepared state. Only the two sequences in
# CHAINS follow the same stock through a change. Never sort by response time.
CASES = {
    # name: (required, positive buckets, changed selector)
    "exact": ("42", (42,), None),
    "line": ("42", (), "protected"),
    "no_sku": ("42", (), "missing"),
    "other_unit": ("42", (), "box"),
    "fraction": ("42.000001", (42,), None),
    "excess": ("40", (42,), None),
    "reserved": ("42", (9,), None),
    "restored": ("42", (42,), None),
    "all_reserved": ("42", (), None),
    "two_lots": ("42", (9, 12), None),
    "debt": ("42", (9, 7), None),
    "only_line": ("0.000001", (), None),
    "only_line_side": ("0.000001", (), "protected"),
}
CHAINS = (("exact", "reserved", "restored", "all_reserved"), ("two_lots", "debt"))
LIMIT = 2 << 20


def plan(names=Names()):
    if names.sku == names.missing or names.warehouse == names.protected:
        raise ValueError("distinct fixture selectors required")
    return {
        tag: encode(
            dict(
                company_code=names.company,
                sku_code=names.missing if option == "missing" else names.sku,
                warehouse_code=names.protected
                if option == "protected"
                else names.warehouse,
                required_quantity=amount,
                unit="box" if option == "box" else "kg",
            )
        )
        for tag, (amount, _, option) in CASES.items()
    }


def capture(question, status, body, revisions):
    """Keep complete bytes. Revisions lists all instances of the single header."""
    return dict(
        question=question.decode("utf-8"),
        status=status,
        body=b64encode(body).decode("ascii"),
        revisions=revisions,
    )


def _allocation(tag, data, seen):
    """Check lot identity and allocate the synthetic net limit in source order."""
    actual = data["buckets"]
    if tag == "two_lots":

        def rank(b):
            return (
                b["expiry_date"] or "9999-12-31",
                b["production_date"] or "9999-12-31",
                b["lot_no"],
            )

        if actual != sorted(actual, key=rank):
            raise ValueError
    if tag in ("fraction", "excess", "reserved", "restored", "debt"):
        parent = "two_lots" if tag == "debt" else "exact"
        if parent not in seen or len(actual) != len(seen[parent]):
            raise ValueError
        # The ERP allocates the product ceiling once, oldest expiry first.
        # A newly assigned lot number can break a tie in either direction.
        left = sum(CASES[tag][1])
        for prior, current in zip(seen[parent], actual):
            granted = min(left, Decimal(prior["quantity"]))
            if (
                current != dict(prior, quantity=current["quantity"])
                or Decimal(current["quantity"]) != granted
            ):
                raise ValueError
            left -= granted
    elif sorted(Decimal(b["quantity"]) for b in actual) != sorted(CASES[tag][1]):
        raise ValueError


def _sample(tag, expected, row):
    if type(row["body"]) is not str:
        raise ValueError
    body = b64decode(row["body"], validate=True)
    if b64encode(body).decode("ascii") != row["body"]:
        raise ValueError
    projected = inspect_preview(expected.encode(), body)
    data = read_json(body)
    required, buckets, option = CASES[tag]
    expected_status = (
        "blocked_no_matching_lot"
        if option == "missing"
        else "ready"
        if sum(buckets) >= Decimal(required)
        else "blocked_insufficient_inventory"
    )
    if (
        data["status"] != expected_status
        or data["can_fulfill"] != (expected_status == "ready")
        or data["unknown_movement_count"]
        or bool(data["unit_mismatch_count"]) != (option == "box")
        or len({b["lot_id"] for b in data["buckets"]}) != len(buckets)
        or data["matched_lot_count"]
        != (0 if option == "missing" else max(1, len(buckets)))
        or (projected is None) != (not buckets)
    ):
        raise ValueError
    return body, data


def audit(rows, *, names=Names()):
    """Return only fixed case names, dispositions and counts. Never issue authority."""
    expected = plan(names)
    if type(rows) is not dict or set(rows) != set(CASES):
        raise ValueError("incomplete or unexpected case set")
    failures, versions, results, seen = {}, {}, {}, {}
    gaps = []
    original = restored = None
    for tag, question in expected.items():
        pair = rows[tag]
        stage = "pair"
        try:
            if type(pair) is not list or len(pair) != 2:
                raise ValueError
            stage = "request"
            for row in pair:
                if (
                    type(row) is not dict
                    or set(row) != {"question", "status", "body", "revisions"}
                    or row["question"] != question
                ):
                    raise ValueError
            stage = "http"
            if not all(
                type(row["status"]) is int and row["status"] == 200 for row in pair
            ):
                raise ValueError
            stage = "response"
            first, second = (_sample(tag, question, row) for row in pair)
            stage = "repeat"
            if first[0] != second[0]:
                raise ValueError
            if tag == "exact":
                original = first[0]
            if tag == "restored":
                restored = first[0]
            stage = "allocation"
            _allocation(tag, first[1], seen)
            seen[tag] = first[1]["buckets"]
            results[tag] = "comparable" if CASES[tag][1] else "review"
            if all(r["revisions"] == [] for r in pair):
                gaps.append(tag)
                continue
            stage = "revision"
            one, two = (inventory_revision(r["revisions"]) for r in pair)
            if one != two:
                raise ValueError
            versions[tag] = one
        except (ValueError, Rejected):
            failures[tag] = stage
    for chain in CHAINS:
        for old, new in zip(chain, chain[1:]):
            if new in versions and old in versions and versions[new] <= versions[old]:
                failures[new] = "revision_order"
    return dict(
        paired=len(results),
        restored_same_bytes=None
        if original is None or restored is None
        else original == restored,
        results=results,
        invalid_or_unstable=failures,
        revision_gaps=gaps,
        wire="FAIL" if failures else "INCOMPLETE" if gaps else "PASS",
        delegation="NOT_RUN",
        independent_proof="NOT_RUN",
        withdrawal="NOT_RUN",
        production=False,
    )


def sample():
    """Generate response-format examples. No provider code is exercised here."""
    records = {}
    with localcontext(Context(prec=32)):
        for revision, (tag, question) in enumerate(plan().items(), 1):
            required, buckets, option = CASES[tag]
            total = sum(buckets)
            shortage = max(Decimal(required) - total, Decimal(0))
            state = "ready" if not shortage else "blocked_insufficient_inventory"
            lines = [
                dict(
                    preview()["buckets"][0],
                    lot_id=i,
                    lot_no=f"demo-{i}",
                    quantity=str(n),
                )
                for i, n in enumerate(buckets, 1)
            ]
            reply = preview(
                str(total),
                buckets=lines,
                required_quantity=required,
                unit=preview_arguments(question.encode())["unit"],
                can_fulfill=not shortage,
                shortage_quantity=str(shortage),
                matched_bucket_count=len(buckets),
                unit_mismatch_count=int(option == "box"),
                matched_lot_count=0 if option == "missing" else max(1, len(buckets)),
                status="blocked_no_matching_lot" if option == "missing" else state,
            )
            records[tag] = [
                capture(question.encode(), 200, encode(reply).encode(), [str(revision)])
                for _ in range(2)
            ]
    return records


def main(args, stream):
    if args == ["plan"]:
        print(encode(plan()))
        return 0
    if args == ["sample"]:
        print(encode(sample()))
        return 0
    if args != ["check"]:
        raise SystemExit("Usage: qa_inventory_probe.py plan | sample | check")
    try:
        report = audit(read_json(stream.read(LIMIT + 1), LIMIT))
    except (Rejected, ValueError):
        print(encode(dict(wire="INVALID", production=False)))
        return 2
    print(encode(report))
    return {"PASS": 0, "INCOMPLETE": 3, "FAIL": 2}[report["wire"]]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], sys.stdin.buffer))
