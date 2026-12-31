"""Read-only views/1 experiment. Only the authenticated host supplies a card.

A card cannot export, send, or execute. The host must re-authorise detail
on the original connection. An unknown version keeps the old text/sheet.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
import re
import secrets
import time

from office_result_tables import COLUMNS, LAYOUTS, NUMBER


class Stale(ValueError):
    """Discard the card, selection and pending proposals."""


class Clarify(ValueError):
    """Do not silently interpret an ordinal in a different display."""


def _require(value):
    if not value:
        raise Stale("query_again")


def _pairs(items):
    obj = dict(items)
    _require(len(obj) == len(items))
    return obj


def _load(raw, keys):
    _require(type(raw) is bytes and 0 < len(raw) <= 65536)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise Stale("bad_message") from None
    _require(type(data) is dict and data.keys() == set(keys))
    _require(type(data["v"]) is int and data["v"] == 1)
    _require(_pos(data["revision"]) and _ref(data["card"]))
    return data


def _pos(v):
    return type(v) is int and 0 < v < 2**53


def _ref(v):
    return type(v) is str and re.fullmatch("[a-f0-9]{32}", v) is not None


def _text(v):
    # No control or bidi override characters. Render labels as plain text.
    _require(type(v) is str and v.strip() and len(v) <= 120 and v.isprintable())


def _time(value):
    _require(type(value) in (int, float) and 0 <= value < 2**53)
    return value


_CARD = "v card revision kind result layout asOf partial allowed rows".split()
_EVENT = "v card revision event row eventId".split()
_FIELDS = LAYOUTS["stock"][2][:-1]  # No total derived from a partial window.


@dataclass(frozen=True, repr=False)
class Connection:
    """Server-held snapshot. 'until' is the monotonic minimum of the host's
    receipt deadline and this session, never a value supplied by the client.
    """
    employee: str
    session: str
    generation: int
    authorization: int
    companies: tuple[str, ...]
    until: float

    def check(self, now):
        _text(self.employee)
        _text(self.session)
        _require(_pos(self.generation) and _pos(self.authorization))
        _require(type(self.companies) is tuple and 1 <= len(self.companies) <= 2)
        _require(all(type(c) is str and re.fullmatch("[A-Z]{2,8}", c) for c in self.companies))
        _require(len(set(self.companies)) == len(self.companies))
        _require(0 < _time(self.until) - _time(now) <= 60)


@dataclass(frozen=True, repr=False)
class Batch:
    handle: str
    company: str
    cells: tuple[str | None, ...]

    def __getitem__(self, name):
        return self.cells[_FIELDS.index(name)]

    @classmethod
    def checked(cls, row, connection):
        _require(type(row) is dict and row.keys() == {"row", "company", *_FIELDS})
        _require(_ref(row["row"]) and row["company"] in connection.companies)
        for key in _FIELDS:
            value = row[key]
            if key in ("balance", "available"):
                _require(value is None or (type(value) is str and NUMBER.fullmatch(value)))
            else:
                _text(value)
        return cls(row["row"], row["company"], tuple(row[k] for k in _FIELDS))


def _sheet(rows, at, partial):
    # Display projection only. The original export grant remains independent.
    heading = "仅列部分，请缩小范围" if partial else "已核对当前查询"
    return dict(schema="hestia.sheet/1", title="库存明细", asOf=at,
                headers=["公司", *(COLUMNS[k] for k in _FIELDS)],
                numbers=[i + 1 for i, k in enumerate(_FIELDS) if k in ("balance", "available")],
                states=[f"{heading} · {len(rows)} 行"],
                rows=[[r.company, *("待核实" if v is None else v for v in r.cells)] for r in rows],
                note="各批发货可用上限不能相加，库存记录不构成发货批准。")


def negotiate(capabilities):
    return ("views/1" if type(capabilities) in (list, tuple) and "views/1" in capabilities
            else "text+sheet")


class Reading:
    """One serial per-turn host context. No global identity or row cache."""

    def __init__(self, raw, connection, *, clock=time.monotonic):
        _require(type(connection) is Connection)
        connection.check(clock())
        data = _load(raw, _CARD)
        _require(data["kind"] == "stock" and data["layout"] == "table"
                 and data["allowed"] == ["detail"] and type(data["partial"]) is bool)
        _require(_ref(data["result"]) and data["result"] != data["card"])
        at = data["asOf"]
        _require(type(at) is str and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:[0-9]{2}", at))
        try:
            stamp = datetime.fromisoformat(at)
        except ValueError:
            raise Stale("bad_timestamp") from None
        _require(stamp.isoformat(timespec="seconds") == at)
        _require(type(data["rows"]) is list and 1 <= len(data["rows"]) <= 10)
        rows = tuple(Batch.checked(r, connection) for r in data["rows"])
        _require(max(Counter(r.company for r in rows).values()) <= 5)
        _require(len({data["card"], data["result"], *(r.handle for r in rows)}) == len(rows) + 2)
        self._clock = clock
        self._owner = connection
        self._key, self._version = data["card"], data["revision"]
        self._rows, self._at, self._partial = rows, at, data["partial"]
        self._order = tuple(range(len(rows)))
        self._display = secrets.token_hex(16)

    def clear(self):
        self._owner = self._key = self._display = None
        self._rows = self._order = ()

    def _check(self, current):
        try:
            _require(type(current) is Connection)
            current.check(self._clock())
            _require(self._owner == current)
        except Stale:
            self.clear()
            raise

    def sheet(self, current):
        self._check(current)
        return _sheet(self._rows, self._at, self._partial)

    def display(self, current, order):
        """Freeze a visible order after filtering, sorting or graph grouping."""
        self._check(current)
        self._display = None
        _require(type(order) in (list, tuple) and len(order) <= len(self._rows))
        _require(all(type(i) is int and 0 <= i < len(self._rows) for i in order))
        _require(len(set(order)) == len(order))
        self._order = tuple(order)
        self._display = secrets.token_hex(16)
        return self._display


    def detail(self, current, display, ordinal, *, lookup, active):
        """Resolve in the pinned order and re-read. Both callbacks run on the host.

        'active' must freshly resolve the authenticated connection after lookup.
        Never fall back to a similarly labelled lot.
        """
        self._check(current)
        if (not _ref(display) or display != self._display or not _pos(ordinal)
                or ordinal > len(self._order)):
            raise Clarify("select_visible_batch")
        selected = self._rows[self._order[ordinal - 1]]
        if selected["batch"] in ("待核实", "原批号待核实"):
            raise Clarify("source_unverified")
        event = dict(v=1, card=self._key, revision=self._version, event="detail",
                     row=selected.handle, eventId=secrets.token_hex(16))
        try:
            reply = _load(lookup(json.dumps(event, separators=(",", ":")).encode()), _EVENT)
            self._check(active())
            _require(all(reply[k] == event[k] for k in _EVENT if k != "row"))
            _require(Batch.checked(reply["row"], current) == selected)
        except Exception:
            self.clear()
            raise Stale("detail_unavailable") from None
        if display != self._display:
            raise Clarify("display_changed")
        return selected
