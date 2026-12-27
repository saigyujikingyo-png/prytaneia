"""Purpose-limited synthetic read model, separate from the real ERP and from MCP credentials.

The fixture owner is the only writer. No lab HTTP operation can call advance().
A catalog revision is deliberately insufficient to open a business draft.
"""

from dataclasses import dataclass
import json

from central import encode
from office_forms import Basis, PURPOSE, checksum
from office_form_parts import need


@dataclass(frozen=True)
class Fact:
    actor: str
    region: str
    proof: str
    basis: Basis
    relevant: str
    changed: int
    generation: int
    access_until: float

    def stamp(self):
        b = self.basis
        return dict(
            scope=b.boundary(),
            meaning=b.relevant(),
            transition=self.changed,
            party=b.party,
            generation=self.generation,
            upper=b.through,
        )

    def public(self):
        b = self.basis
        return dict(
            status="verified_source",
            customer=b.customer,
            price=b.price,
            currency=b.currency,
            unit=b.unit,
            revision=b.revision,
            through=b.through,
            pin=self.proof,
        )

    def compare(self, old, now):
        current = self.stamp()
        need(
            old["upper"] > now
            and old["scope"] == current["scope"]
            and old["generation"] == current["generation"],
            "deny_and_hide",
        )
        need(
            old["meaning"] == current["meaning"]
            and old["transition"] == current["transition"]
            and old["party"] == current["party"],
            "revalidate",
        )


class SyntheticProvider:
    # Two explicit sales desks. No grant follows merely from an ERP connection.
    grants = {"clerk": "JB", "editor": "PRK"}

    def __init__(self, a):
        self.a = a
        self.online = True
        self.allow = True
        with a.tx():
            a.db.execute("""CREATE TABLE IF NOT EXISTS synthetic_form_history(
             company TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
             PRIMARY KEY(company,seq))""")
            for company in ("JB", "PRK"):
                if self._last(company) is None:
                    self._append(
                        company,
                        dict(
                            sequence=1,
                            changed=1,
                            epoch=1,
                            allowed=True,
                            complete=True,
                            unit="kg",
                            party="SYN-" + company + "-A",
                            customer="示例甲",
                            price="38.50",
                            note="",
                            issued=a.now(),
                            until=a.now() + 30 * 86400,
                            reversal="pending_sales",
                            salesRev=1,
                            quantity="200",
                            shipment="not_dispatched",
                            invoiceConflict=False,
                        ),
                    )

    def _last(self, company):
        row = self.a.one(
            "SELECT payload FROM synthetic_form_history WHERE company=? ORDER BY seq DESC LIMIT 1",
            (company,),
        )
        return json.loads(row[0]) if row else None

    def _append(self, company, doc):
        self.a.db.execute(
            "INSERT INTO synthetic_form_history VALUES(?,?,?)",
            (company, doc["sequence"], encode(doc)),
        )
        self.a.event(
            "synthetic-form-source", company + "." + str(doc["sequence"]), "fixture"
        )

    def advance(self, company, **changes):
        with self.a.tx():
            old = self._last(company)
            if not old or not set(changes) <= {
                "price",
                "customer",
                "unit",
                "party",
                "allowed",
                "complete",
                "until",
                "note",
                "shipment",
                "quantity",
                "invoiceConflict",
                "reversal",
            }:
                raise ValueError("test projection only")
            row = {**old, **changes, "sequence": old["sequence"] + 1}
            for name, keys in [
                ("epoch", ("allowed", "complete", "until")),
                ("changed", ("price", "party", "unit", "customer")),
                ("salesRev", ("reversal", "quantity", "shipment", "invoiceConflict")),
            ]:
                if any(old[k] != row[k] for k in keys):
                    row[name] += 1
            self._append(company, row)

    def current(self, scope, authority, now):
        need(self.allow and self.online, "unknown_not_clear")
        need(
            self.grants.get(scope.actor) == scope.company and scope.role == "editor",
            "deny_and_hide",
        )
        row = self._last(scope.company)
        need(row and row["complete"] and row["issued"] <= now, "unknown_not_clear")
        need(row["allowed"] and row["until"] > now, "deny_and_hide")
        # Validate the transition counters from the continuous local owner's journal.
        count = self.a.one(
            "SELECT count(*) FROM synthetic_form_history WHERE company=?",
            (scope.company,),
        )[0]
        need(count == row["sequence"], "unknown_not_clear")
        permit = checksum([authority, scope.audience, row["epoch"]])
        b = Basis(
            scope.actor,
            scope.company,
            scope.audience,
            PURPOSE,
            row["party"],
            row["customer"],
            row["unit"],
            row["price"],
            "r" + str(row["sequence"]),
            permit,
            row["until"],
            source="synthetic_erp",
            product="SYN-SAMPLE",
        )
        pin = checksum([b.boundary(), b.relevant(), row["changed"], row["until"]])
        return Fact(
            scope.actor,
            scope.company,
            pin,
            b,
            b.relevant(),
            row["changed"],
            row["epoch"],
            row["until"],
        )

    def sales(self, scope, authority, now):
        self.current(scope, authority, now)
        row = self._last(scope.company)
        if (
            row["shipment"] != "not_dispatched"
            or row["invoiceConflict"]
            or row["reversal"] not in ("pending_sales", "cancelled_part", "rearranged")
        ):
            return dict(status="unknown_not_clear", action="open_original")
        # One event, one assigned employee and one affected part. No messages or writes.
        return dict(
            status="pending" if row["reversal"] == "pending_sales" else "settled",
            contract="SYN-" + scope.company + "-SO-001",
            outbound="SYN-" + scope.company + "-OUT-001",
            key="SYN-" + scope.company + "-REVERSAL-001",
            revision="sales-" + str(row["salesRev"]),
            quantity=row["quantity"],
            unit="kg",
            decision=row["reversal"],
            action="open_original",
        )
