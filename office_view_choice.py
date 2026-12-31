"""Host-only layout selection over an already authorised report.

Nothing here fetches a row or dispatches an action. The adapter receives only
a fixed prompt and its permitted output strings, never the binding or raw text.
"""
from dataclasses import dataclass
import json
from math import isfinite
import time

import office_effort as effort


_VIEWS = ("table", "chart")
_SCOPE = ("company", "warehouse", "specification", "document", "item", "metric", "report")
_CUES = {
    "none": "没有明确的展示偏好",
    "compare": "快速对比整体差异",
    "detail": "方便一条条核对",
    "dispatch": "先看出货余地",
    "ledger": "先看账上记了多少",
}


# Captured by the host and scoped to one request. Never persisted as a capability.
@dataclass(frozen=True, repr=False)
class Binding:
    employee: str
    turn: str
    revision: int
    candidates_version: int
    expires_at: int
    topic: str
    metrics: tuple[str, ...]
    views: tuple[str, ...] = _VIEWS
    missing: tuple[str, ...] = ()
    preference: tuple[str, str] | None = None


@dataclass(frozen=True)
class Display:
    """Trusted display intent. Raw utterances and business slots stay upstream."""

    view: str = "auto"
    metric: str = "auto"
    cue: str = "none"


@dataclass(frozen=True)
class Decision:
    state: str
    reason: str
    # None means no new rendering. 'original' retains the authorised sheet as-is.
    plan: dict | None = None
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class Prompt:
    """Only this value may be passed to a constrained, stateless layout adapter."""

    topic: str
    hint: str
    choices: tuple[tuple[str, str], ...]
    encoding: str

    @property
    def allowed(self):
        if self.encoding == "json":
            return ("null",) + tuple(
                json.dumps(_plan(pair), separators=(",", ":")) for pair in self.choices
            )
        return tuple(str(i) for i in range(len(self.choices) + 1))

    def messages(self):
        form = ("只给选定的完整 hestia.view/1 对象，字段为 schema、view 和 metric。放弃用 null。"
                if self.encoding == "json" else "只给候选编号。放弃用 0。")
        return [
            {"role": "system", "content": "只选展示方式。无法确定就放弃。" + form},
            {"role": "user", "content": json.dumps({
                "report": self.topic, "hint": self.hint,
                "choices": {str(i): "/".join(pair) for i, pair in enumerate(self.choices, 1)},
            }, ensure_ascii=False, separators=(",", ":"))},
        ]


def _valid_tuple(items, catalog):
    return (type(items) is tuple and all(type(s) is str and s in catalog for s in items)
            and len(set(items)) == len(items))


def _valid(b):
    return (
        type(b) is Binding
        and all(type(s) is str and 1 <= len(s) <= 128 and s.isprintable() and s.strip()
                for s in (b.employee, b.turn))
        and all(type(n) is int and n > 0 for n in (b.revision, b.candidates_version, b.expires_at))
        and type(b.topic) is str and b.topic in effort.METRICS
        and _valid_tuple(b.metrics, effort.METRICS[b.topic]) and len(b.metrics) > 0
        and _valid_tuple(b.views, _VIEWS) and "table" in b.views
        and _valid_tuple(b.missing, _SCOPE)
        and (b.preference is None or (
            type(b.preference) is tuple and len(b.preference) == 2
            and all(type(v) is str for v in b.preference)
            and b.preference[0] in b.views and b.preference[1] in b.metrics
        ))
    )


def _live(b, current, clock):
    try:
        active = current()
        now = clock()
        return (_valid(active) and active == b and type(now) in (int, float)
                and isfinite(now) and 0 <= now < b.expires_at)
    except Exception:
        return False


def _plan(pair):
    return {"schema": "hestia.view/1", "view": pair[0], "metric": pair[1]}


def _original(reason):
    return Decision("original", reason)


def _selected(topic, pair, reason):
    plan = _plan(pair)
    if not effort.valid_view("/".join((topic, *pair)), plan):
        return _original("invalid")
    return Decision("selected", reason, plan)


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _decode(raw, offer):
    if type(raw) is not str or not raw or len(raw) > 256:
        return _original("invalid")
    if offer.encoding == "json":
        if raw == "null":
            return _original("abstain")
        try:
            plan = json.loads(raw, object_pairs_hook=_unique)
        except ValueError:
            return _original("invalid")
        for pair in offer.choices:
            if plan == _plan(pair):
                return _selected(offer.topic, pair, "model")
        return _original("invalid")
    # No strip(), int conversion, Unicode folding, substring parsing or repair.
    if raw == "0":
        return _original("abstain")
    for i, pair in enumerate(offer.choices, 1):
        if raw == str(i):
            return _selected(offer.topic, pair, "model")
    return _original("invalid")


def choose(binding, display, *, current, adapter=None, clock=time.time):
    """Recheck the host's current snapshot before use and after any inference.

    current() must independently resolve the effective employee, report, turn,
    rights and revision, or return None. adapter(prompt) returns one raw str.
    A decision only applies within this call. No reusable choice token exists.
    """
    return _choose(binding, display, current, adapter, clock, "C")


def _choose(b, d, current, adapter, clock, arm):
    """A and B are synthetic comparators. The public entry always takes C."""
    if arm not in ("A", "B", "C"):
        raise ValueError("unknown comparison arm")
    if not _valid(b) or not _live(b, current, clock):
        return Decision("unavailable", "binding")
    if b.missing:
        return Decision("clarify", "missing", missing=b.missing)
    if (type(d) is not Display or not all(type(s) is str for s in (d.view, d.metric, d.cue))
            or d.view not in (*_VIEWS, "auto") or d.metric not in (*effort.METRICS[b.topic], "auto")
            or d.cue not in _CUES):
        return _original("incompatible")
    if ((d.metric != "auto" and d.metric not in b.metrics)
            or (d.view != "auto" and d.view not in b.views)):
        return Decision("unavailable", "restricted")

    # Do not let a layout preference or a model change which quantity is requested.
    meaning = {"ledger": "balance", "dispatch": "available"}.get(d.cue)
    if meaning:
        if b.topic != "stock" or d.metric not in ("auto", meaning):
            return Decision("clarify", "meaning", missing=("metric",))
        if meaning not in b.metrics:
            return Decision("unavailable", "restricted")
    pairs = tuple((v, m) for v in b.views if d.view in ("auto", v)
                  for m in b.metrics if d.metric in ("auto", m))
    if len(pairs) == 1 and arm == "C":
        return _selected(b.topic, pairs[0], "single")
    if arm == "C" and b.preference in pairs:
        preferred_view, preferred_metric = b.preference
        if (d.cue == "none" or (meaning and preferred_metric == meaning)
                or (d.cue == "compare" and preferred_view == "chart")
                or (d.cue == "detail" and preferred_view == "table")):
            return _selected(b.topic, b.preference, "preference")
    if not meaning and d.cue != "none" and len({m for _, m in pairs}) > 1:
        return _original("unspecified_metric")
    if arm == "C" and d.cue == "none":
        return _original("unclear")
    if adapter is None:
        return _original("offline")
    hint = "按指定选项展示" if len(pairs) == 1 else _CUES[d.cue]
    offer = Prompt(b.topic, hint, pairs, "json" if arm == "A" else "enum")
    try:
        raw = adapter(offer)
    except Exception:
        result = _original("offline")
    else:
        result = _decode(raw, offer)
    if not _live(b, current, clock):
        return Decision("unavailable", "binding")
    if result.plan and meaning and result.plan["metric"] != meaning:
        return _original("wrong_metric")
    return result
