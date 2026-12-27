"""form.fill is a private, model-optional proposal. Employee mapping and authority are separate."""

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import re

from central import encode
from office_files import sha
from office_form_parts import Review, need, inspect
import office_form_grid as grid
import office_form_word as word
from office_form_verify import verify

PURPOSE = "customer.form.private"
ZONE = timezone(timedelta(hours=8))
QTY = r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?"
PRICE = r"(?:0|[1-9][0-9]{0,7})(?:\.[0-9]{1,2})?"
SHORT = r"[ts][1-9][0-9]{0,5}"
FORMAT = "hestia.forms.private.v1"
FIELDS = {
    "customer": {"type": "text", "source": "current_party", "required": True},
    "date": {
        "type": "date",
        "source": "business_day",
        "zone": "Asia/Shanghai",
        "required": True,
    },
    "quantity": {"type": "decimal", "unit": "kg", "places": 6, "required": True},
    "unit_price": {"type": "decimal", "unit": "CNY/kg", "places": 2, "required": True},
    "amount": {"type": "decimal", "unit": "CNY", "round": "half_up_2", "derived": True},
}


def checksum(obj):
    return sha(encode(obj).encode())


def _object(props):
    need(len(dict(props)) == len(props), "reject_intent")
    return dict(props)


def _numeric(value, pattern, code):
    need(type(value) is str and re.fullmatch(pattern, value), code)
    return Decimal(value)


def schema(template="t1", source="s1"):
    """The host binds exactly one opaque pair. It supplies no path, coordinates or identity."""
    need(
        type(template) is str
        and type(source) is str
        and re.fullmatch(SHORT, template)
        and template[0] == "t"
        and re.fullmatch(SHORT, source)
        and source[0] == "s"
    )

    def obj(**fields):
        return dict(
            type="object",
            additionalProperties=False,
            properties=fields,
            required=list(fields),
        )

    return obj(
        task=dict(type="string", enum=["form.fill"]),
        template_ref=dict(type="string", enum=[template]),
        source_ref=dict(type="string", enum=[source]),
        fields=obj(
            quantity_kg=dict(type="string", pattern="^" + QTY + "$"),
            unit_price_cny=dict(type="string", pattern="^" + PRICE + "$"),
        ),
        date_policy=dict(type="string", enum=["business_day"]),
        output=dict(type="string", enum=["private_draft"]),
    )


def decode(raw, template="t1", source="s1"):
    need(type(raw) is str and 0 < len(raw) <= 1024, "reject_intent")
    try:
        value = json.loads(raw, object_pairs_hook=_object)
    except (ValueError, RecursionError) as exc:
        raise Review("reject_intent") from exc
    spec = schema(template, source)
    need(type(value) is dict and set(value) == set(spec["required"]), "reject_intent")
    for k, s in spec["properties"].items():
        if k != "fields":
            need(type(value[k]) is str and value[k] in s["enum"], "reject_intent")
    fields = value["fields"]
    need(
        type(fields) is dict and set(fields) == {"quantity_kg", "unit_price_cny"},
        "reject_intent",
    )
    q = _numeric(fields["quantity_kg"], QTY, "reject_intent")
    need(q > 0, "reject_intent")
    _numeric(fields["unit_price_cny"], PRICE, "reject_intent")
    return fields


@dataclass(frozen=True)
class Basis:
    # Host-issued projections only. Do not build from a JSON request.
    actor: str
    company: str
    audience: str
    purpose: str
    party: str
    customer: str
    unit: str
    price: str | None
    revision: str
    permission: str
    through: float
    checked: bool = True
    source: str = "manual"
    product: str = ""
    currency: str = "CNY"

    def check(self, actor, company, audience, now):
        need(
            self.checked is True and self.revision and self.permission,
            "unknown_not_clear",
        )
        need(
            self.actor == actor
            and self.company == company
            and self.audience == audience
            and self.purpose == PURPOSE
            and self.through > now,
            "deny_and_hide",
        )
        need(
            self.party
            and self.customer
            and self.customer.isprintable()
            and self.customer == self.customer.strip()
            and not re.search(r"_[xX][0-9a-fA-F]{4}_", self.customer)
            and len(self.customer) <= 100,
            "ask_customer",
        )
        need(self.unit == "kg" and self.currency == "CNY", "ask_unit")
        return _numeric(self.price, PRICE, "ask_price")

    def boundary(self):
        return checksum(
            [
                self.actor,
                self.company,
                self.audience,
                self.purpose,
                self.party,
                self.permission,
                self.source,
            ]
        )

    def relevant(self):
        return checksum(
            [
                self.customer,
                self.product,
                self.party,
                self.unit,
                self.price,
                self.currency,
            ]
        )


def _load(raw, ext=None):
    pkg = inspect(raw)
    need(not ext or pkg.kind == ext)
    return pkg, grid if pkg.kind == "xlsx" else word


def describe(raw, ext=None):
    try:
        pkg, adapter = _load(raw, ext)
        return dict(kind=pkg.kind, digest=sha(raw), **adapter.discover(pkg))
    except Review:
        raise
    except (
        AttributeError,
        TypeError,
        ValueError,
        KeyError,
        IndexError,
        OverflowError,
    ) as exc:
        raise Review() from exc


def mapping(raw, choice, approved_digest, *, kind=None):
    need(sha(raw) == approved_digest, "remap_required")
    try:
        pkg, adapter = _load(raw, kind)
        meta = adapter.profile(pkg, choice)
        registered = dict(
            format=FORMAT,
            kind=pkg.kind,
            digest=approved_digest,
            fields=FIELDS,
            choice=choice,
            purpose=PURPOSE,
            meta=meta,
        )
        return dict(registered, version=checksum(registered))
    except Review:
        raise
    except (
        AttributeError,
        TypeError,
        ValueError,
        KeyError,
        IndexError,
        OverflowError,
    ) as exc:
        raise Review() from exc


def at_day(now):
    return datetime.fromtimestamp(now, ZONE).date().isoformat()


def intent(quantity, price):
    return encode(
        dict(
            task="form.fill",
            template_ref="t1",
            source_ref="s1",
            fields=dict(quantity_kg=quantity, unit_price_cny=price),
            date_policy="business_day",
            output="private_draft",
        )
    )


def values_for(proposal, basis, *, actor, company, audience, now):
    price = basis.check(actor, company, audience, now)
    fields = decode(proposal)
    need(price == Decimal(fields["unit_price_cny"]), "ask_price")
    quantity = Decimal(fields["quantity_kg"])
    amount = (quantity * price).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    # Avoid a silent rounding step on a value beyond Excel's 15 significant digits.
    need(amount < Decimal("10000000000000"), "ask_quantity")
    return dict(
        customer=basis.customer,
        date=at_day(now),
        quantity=format(quantity, "f"),
        unit_price=format(price, ".2f"),
        amount=format(amount, ".2f"),
    )


def semantic(key, old, new):
    if key in ("amount", "quantity", "unit_price") and old:
        try:
            return grid.numeric(old) == Decimal(new)
        except Review:
            return False
    return old == new


def prepare(original, confirmed, proposal, basis, *, actor, company, audience, now):
    checked = mapping(
        original, confirmed["choice"], confirmed["digest"], kind=confirmed["kind"]
    )
    need(checked == confirmed, "remap_required")
    values = values_for(
        proposal, basis, actor=actor, company=company, audience=audience, now=now
    )
    pkg, adapter = _load(original)
    try:
        rendered = adapter.render(pkg, checked["meta"], values)
    except Review:
        raise
    except (TypeError, ValueError, KeyError, IndexError, OverflowError) as exc:
        raise Review() from exc
    verification = verify(original, rendered, confirmed, values)
    meta = checked["meta"]
    changes = []
    for key in grid.KEYS:
        old, new = meta["old"][key], values[key]
        changes.append(
            dict(
                field=key,
                location=meta["cells"][key],
                previous=old,
                value=new,
                changed=not semantic(key, old, new),
                derived=key == "amount",
                source={
                    "date": "business_day",
                    "amount": "recalculated",
                    "quantity": "employee",
                }.get(key, basis.source),
            )
        )
    return rendered, dict(
        status="verified_private_draft",
        version=checked["version"],
        inputs=changes,
        checked=verification,
        source=basis.source,
        revision=basis.revision,
        through=basis.through,
        share="block_share",
        flags=meta["flags"],
        hidden=meta["hidden"],
        day=values["date"],
    )


def neutral(profile):
    """Only a clean reusable rule for the normal team publication process.
    No previous file bytes, labels, customer data, source bindings or employee claim."""
    safe = dict(
        format=FORMAT, purpose=PURPOSE, fields=FIELDS, kind=profile["kind"], capacity=1
    )
    if profile["kind"] == "xlsx":
        safe["cells"] = {
            k: v for k, v in profile["choice"]["cells"].items() if grid.cell(v)
        }
    else:
        safe["cells"] = {k: "hestia." + k for k in grid.KEYS}
    return safe


def migration(registered, raw):
    view = describe(raw)
    old = registered["choice"]
    found = view["sheets"]
    page = next((s for s in found if s["sheet"] == old["sheet"]), found[0])
    positions = page["suggested"]
    return dict(
        status="remap_required" if sha(raw) != registered["digest"] else "exact",
        locationChanges=[
            dict(field=k, previous=old["cells"][k], current=positions.get(k))
            for k in grid.KEYS
            if old["cells"][k] != positions.get(k)
        ],
        sheetChanged=old["sheet"] != page["sheet"],
        current=view,
    )
