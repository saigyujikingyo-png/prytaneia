"""In-memory synthetic host for a disconnected desktop rehearsal.

No adapter to a real tenant or filesystem inputs. Start and destroy one Flow
per connection. Only the test runner may call 'start' or advance its clock.
"""
import json
from pathlib import Path
import secrets
import sys
import tempfile
import time

from office_views import Clarify, Connection, Reading, Stale
from office_view_effects import Denied, Effects, Grant, StockRow


def _wire(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _check(ok):
    if not ok:
        raise Denied("invalid")


def _pairs(items):
    result = dict(items)
    _check(len(items) == len(result))
    return result


def _fixture():
    lots = [
        ("0006", "100", "100", "成品仓"),
        ("0007", "6.125", "6.125", "成品仓"),
        ("0008", "8", "0", "线边仓"),
        ("0009", "0", None, "暂存仓"),
        ("0010", "-5", "0", "成品仓"),
    ]
    return dict(v=1, card=secrets.token_hex(16), result=secrets.token_hex(16), revision=1,
                allowed=["detail"], kind="stock", layout="table", partial=True,
                asOf="2026-12-31T09:00:00+08:00", rows=[
                    dict(row=secrets.token_hex(16), company="AA", product="SYN-P", model="SYN-42",
                         sku="SYN-P-20", spec="20 kg/桶", package="桶", warehouse=warehouse,
                         store="SYN-" + str(i), batch=lot, unit="kg", balance=balance, available=limit)
                    for i, (lot, balance, limit, warehouse) in enumerate(lots, 1)])


class Flow:
    def __init__(self, effects, *, clock=time.monotonic):
        self._lab = effects
        self._raw = _fixture()
        self._scope = Connection("member1", "desk1", 1, 1, ("AA",), clock() + 60)
        self._view = Reading(_wire(self._raw), self._scope, clock=clock)
        self._grant = Grant("member1", "AA", "desk1", "desk", 1, 1, self._scope.until,
                            ("stock.read", "wecom.remind", "mail.read"))
        self._bound = set()
        self._picked = None
        self._pending = {}
        self._receipts = {}
        self._called = 0

    def _lookup(self, raw):
        event = json.loads(raw)
        _check(event["revision"] == self._raw["revision"] and event["card"] == self._raw["card"])
        row, = [r for r in self._raw["rows"] if r["row"] == event["row"]]
        self._called += 1
        return _wire({**event, "row": row})

    def _cancel_all(self):
        self._picked = None
        for p in self._pending.values():
            self._lab.cancel(self._grant, p["ticket"])
        self._pending.clear()

    def _verify(self, display, ordinal):
        return self._view.detail(self._scope, display, ordinal,
                                 lookup=self._lookup, active=lambda: self._scope)

    def _choose(self, order, ordinal):
        self._cancel_all()
        display = self._view.display(self._scope, order)
        row = self._verify(display, ordinal)
        if row.handle not in self._bound:
            source = StockRow(row.handle, 1, row["product"], row["batch"], row["warehouse"],
                              row["spec"], row["available"], row["unit"], row.company)
            self._lab.bind(self._grant, source)
            self._bound.add(row.handle)
        selection = secrets.token_hex(16)
        self._picked = (selection, display, ordinal, row.handle)
        outcomes = {name: result["state"] for (ref, name), result in self._receipts.items()
                    if ref == row.handle}
        return dict(selection=selection, company=row.company, batch=row["batch"], ordinal=ordinal,
                    receipts=outcomes, actions=["wecom", "mail"], synthetic=True)


    def event(self, raw):
        _check(type(raw) is str and 0 < len(raw) <= 1200)
        try:
            body = json.loads(raw, object_pairs_hook=_pairs)
        except (ValueError, RecursionError):
            raise Denied("invalid") from None
        _check(type(body) is dict and type(body.get("event")) is str)
        event = body["event"]
        schema = {"sheet": (), "clear": (), "detail": ("order", "ordinal"),
                  "prepare": ("action", "selection", "recipient", "wording"),
                  "confirm": ("action", "selection", "preview"),
                  "cancel": ("action", "selection", "preview"),
                  "status": ("action", "selection")}
        _check(event in schema and body.keys() == {"event", *schema[event]})
        if event == "clear":
            self._cancel_all()
            return {"cleared": True}
        if event == "sheet":
            return self._view.sheet(self._scope)
        if event == "detail":
            return self._choose(body["order"], body["ordinal"])
        _check(self._picked and self._picked[0] == body["selection"])
        _, display, ordinal, ref = self._picked
        row = self._verify(display, ordinal)
        _check(row.handle == ref)
        act = body["action"]
        _check(act in ("wecom", "mail"))
        done = self._receipts.get((ref, act))
        if event == "status":
            _check(done)
            recovered = self._lab.recover(self._grant, done["operation"])
            self._receipts[ref, act] = recovered.copy()
            return recovered
        # Only a definite refusal of the local draft permits a new review.
        # Preserve that receipt until the replacement is explicitly confirmed.
        _check(done is None or (act == "mail" and done["state"] == "rejected"))
        if event == "prepare":
            p = self._lab.prepare(self._grant, ref, act, recipient=body["recipient"], wording=body["wording"])
            self._pending[act] = p
            return dict(preview=p["digest"], state=p["state"], **p["preview"])
        p = self._pending.get(act)
        _check(p and body["preview"] == p["digest"])
        if event == "confirm":
            try:
                result = self._lab.confirm(self._grant, p["ticket"], p["digest"])
            except InterruptedError:
                # The synthetic receiver may already have accepted this operation.
                # Keep its original key for an explicit status request.
                result = dict(operation=p["operation"], action=act, state="unknown",
                              label="结果待核对，请勿重复提交", synthetic=True)
            self._receipts[ref, act] = result.copy()
        else:
            result = self._lab.cancel(self._grant, p["ticket"])
        del self._pending[act]
        return result

    def metrics(self):
        return dict(counts=self._lab.counts(), source_reads=self._called)


if __name__ == "__main__":
    # Test-only stdin bridge. The process has no external connectors.
    with tempfile.TemporaryDirectory() as root:
        flow = Flow(Effects(Path(root) / "test.db", clock=time.monotonic))
        for frame in sys.stdin:
            try:
                out = flow.event(frame)
            except (Denied, Stale, Clarify):
                out = {"error": "review_required"}
            print(_wire(out).decode(), flush=True)
        print(_wire(flow.metrics()).decode(), flush=True)
