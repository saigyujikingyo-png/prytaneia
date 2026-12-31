"""Per-turn planning tools. This module never parses an employee utterance.

current() is a trusted host read, not a model parameter. An instance belongs to
one resolved subject, authorization epoch and conversation revision. Run it in
the host's serial turn lane. No durable changes, connector calls or model I/O.
"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
import json
import time

from central import Rejected
from office_delivery_notes import end_of
from office_resume import ZONE
from office_routines import MAX_DAYS
from office_watch_sources import CHOICES

FIELDS = {
    "appointment.preview": ("subject", "at"),
    "reminder.preview": ("topic", "mode", "source", "through"),
    "precedent.recall": ("refs",),
    "web.search": ("query",),
    "web.select": ("refs",),
}
# Preserve the semantic distinction even when the native watch has no such
# predicate. Never reinterpret any change as either recovery or shortage.
MODES = {k: tuple(v) for k, v in CHOICES.items()}
MODES["availability"] += ("change",)


@dataclass(frozen=True, repr=False)
class Scope:
    """Host-only, immutable, already audience-filtered projections.

    binding must change with employee, organization, private thread, revision,
    channel connection, clear generation, grant, or tool catalog.
    """
    binding: str
    until: int | float
    tools: tuple[str, ...] = ()
    sources: tuple = ()
    precedents: tuple = ()
    current: object = None
    web: object = None
    limited: bool = False


class Blocked(ValueError):
    pass


def check(ok, code="invalid"):
    if not ok:
        raise Blocked(code)


def text(value, maximum=80):
    check(type(value) is str and 0 < len(value) <= maximum and value.isprintable()
          and value == value.strip())
    return value


def result(name, state, *, missing=(), **data):
    return dict(tool=name, state=state, missing=list(missing), data=data,
                registered=False, writes=0, sends=0)


def refs(args, menu, count):
    chosen = args.get("refs")
    check(type(chosen) is list and 1 <= len(chosen) <= count)
    check(all(type(k) is str and k in menu for k in chosen)
          and len(set(chosen)) == len(chosen), "bad_reference")
    return tuple(chosen)


def appointment(args, now):
    name = "appointment.preview"
    subject = args.get("subject")
    at = args.get("at")
    if subject is not None:
        text(subject, 120)
    if at is not None:
        stamp = datetime.fromisoformat(text(at, 25))
        check(stamp.tzinfo == ZONE and at in (
            stamp.isoformat(timespec="minutes"), stamp.isoformat(timespec="seconds")
        ), "explicit_time_required")
        check(stamp.timestamp() > now, "past_time")
    missing = [k for k in FIELDS[name] if args.get(k) is None]
    return result(name, "clarify" if missing else "preview", missing=missing,
                  subject=subject, at=at, zone="Asia/Shanghai", calendar_connected=False)


def through_date(day, now):
    parsed = date.fromisoformat(text(day, 10))
    check(parsed.isoformat() == day, "bad_deadline")
    check(now < end_of(day) <= now + MAX_DAYS * 86400, "bad_deadline")


def reminder(args, sources, now):
    name = "reminder.preview"
    topic, mode, source, through = (args.get(k) for k in FIELDS[name])
    if topic is not None:
        check(text(topic) in MODES, "unsupported_topic")
    if mode is not None:
        check(text(mode) in (MODES[topic] if topic else sum(MODES.values(), ())), "unsupported_condition")
    if through is not None:
        through_date(through, now)
    if source is not None:
        check(text(source) in sources, "bad_reference")
        check(topic is None or sources[source].topic == topic, "source_mismatch")
    missing = [key for key in FIELDS[name] if args.get(key) is None]
    supported = mode is None or mode in (CHOICES[topic] if topic else sum(
        (tuple(v) for v in CHOICES.values()), ()))
    if mode and source and mode not in sources[source].modes:
        supported = False
    state = "clarify" if missing else "preview" if supported else "unavailable"
    return result(name, state, missing=missing, topic=topic, mode=mode, source=source,
                  through=through, supported=supported, native_review_required=True)


def recall(args, available, current, limited):
    name = "precedent.recall"
    if not available:
        return result(name, "unavailable", reason="no_released_candidates", limited=limited)
    keys = refs(args, available, 3) if args.get("refs") is not None else tuple(available)
    rows = [available[k].describe(k, current) for k in keys]
    return result(name, "read", references=rows, limited=limited,
                  historical_only=True, authoritative_for_current=False, selected=bool(args.get("refs")))


class Tools:
    """Opaque receipts are consumed within one host instance, never from JSON."""

    def __init__(self, current, *, clock=time.time):
        self.current, self.clock = current, clock
        try:
            self.scope = current()
        except (Rejected, OSError, Blocked):
            self.scope = None
        self.receipts = {}
        self.budget = object()
        self.delivered = set()
        self.seen = set()
        self.menu = {}
        self.menu_ready = False
        self.serial = 0
        self.calls = 0
        self.remaining = 24576
        self.pages = set()
        self.query = ""
        if type(self.scope) is Scope and self.scope.web:
            self.pages = {p.url for p in self.scope.web.pages if p.follow is None}

    def _live(self, tool=None):
        try:
            scope = self.current()
        except Blocked:
            raise Blocked("stale") from None
        now = self.clock()
        check(type(scope) is Scope and scope == self.scope
              and type(scope.binding) is str and scope.binding.strip()
              and type(scope.tools) is tuple and all(type(v) is str for v in scope.tools)
              and type(scope.until) in (int, float) and now < scope.until, "stale")
        if tool is not None:
            check(tool in scope.tools and tool in FIELDS, "not_available")
        return scope, now

    def _sources(self, now):
        return {"S" + str(i): s for i, s in enumerate(self.scope.sources[:12], 1)
                if now < s.expires and s.topic in CHOICES}

    def _precedents(self, now):
        target = self.scope.current
        check(not target or target.issued <= now < target.expires, "stale")
        return {"P" + str(i): p for i, p in enumerate(self.scope.precedents[:12], 1)
                if p.expires > now >= p.issued and (not target or p.issued < target.issued)}

    def catalog(self):
        try:
            scope, now = self._live()
            names = {k: list(v) for k, v in FIELDS.items() if k in scope.tools}
            menu = dict(tools=names, today=datetime.fromtimestamp(now, ZONE).date().isoformat(),
                        zone="Asia/Shanghai", limited=scope.limited)
            if "appointment.preview" in names:
                menu["calendar_connected"] = False
            if "reminder.preview" in names:
                menu["preview_only"] = True
                menu["modes"] = {k: list(v) for k, v in MODES.items()}
                menu["sources"] = [s.describe(k) for k, s in self._sources(now).items()]
                menu["limited"] |= len(scope.sources) > 12
            if "precedent.recall" in names:
                menu["precedents"] = [s.describe(k, scope.current) for k, s in
                                       self._precedents(now).items()]
                menu["limited"] |= len(scope.precedents) > 12
            self._live()
            return menu
        except (Rejected, OSError, ValueError):
            return {"tools": {}, "state": "unavailable"}

    def _run(self, name, args, now):
        if name == "appointment.preview":
            return appointment(args, now)
        if name == "reminder.preview":
            return reminder(args, self._sources(now), now)
        if name == "precedent.recall":
            return recall(args, self._precedents(now), self.scope.current,
                          self.scope.limited or len(self.scope.precedents) > 12)
        web = self.scope.web
        if web is None or web.expires <= now:
            return result(name, "unavailable", reason="no_approved_site")
        if name == "web.search":
            if args.get("query") is None:
                return result(name, "clarify", missing=["query"])
            query = text(args["query"])
            self.query = query
            self.menu.clear()
            self.menu_ready = False
            self.serial += 1
            for page in web.pages[:16]:
                self.menu["W" + str((self.serial - 1) * 16 + len(self.menu) + 1)] = page
            # Keep the entire bounded menu. A translation or paraphrase need
            # not literally occur in the title. Never transmit the query.
            options = [p.option(key, query) for key, p in self.menu.items()]
            return result(name, "read" if options else "unavailable",
                          query=query, candidates=options, untrusted=True,
                          limited=web.limited or len(web.pages) > 16, uploaded=False)
        if not self.menu or not self.menu_ready:
            return result(name, "unavailable", reason="search_required")
        if args.get("refs") is None:
            return result(name, "clarify", missing=["refs"])
        items = refs(args, self.menu, 3)
        pages = [self.menu[key] for key in items]
        check(len(self.pages.union(p.url for p in pages)) <= 3, "page_budget")
        self.pages.update(p.url for p in pages)
        return result(name, "read", untrusted=True, authoritative=False, uploaded=False,
                      references=[self.menu[key].cite(key, self.query) for key in items])

    def apply(self, plan):
        name = "unknown"
        if self.calls >= 8:
            return self.budget
        self.calls += 1
        try:
            check(type(plan) is dict and plan.keys() == {"tool", "args"})
            incoming, args = plan["tool"], plan["args"]
            check(type(incoming) is str and incoming in FIELDS, "unknown_tool")
            name = incoming
            _, now = self._live(name)
            check(type(args) is dict and args.keys() <= set(FIELDS[name]))
            args = {k: v for k, v in args.items() if v is not None}
            key = json.dumps([name, args], allow_nan=False, sort_keys=True, ensure_ascii=False)
            check(len(key.encode()) <= 1024, "budget")
            step = (key, self.serial if name == "web.select" and self.menu_ready else 0)
            check(step not in self.seen, "no_progress")
            self.seen.add(step)
            out = self._run(name, args, now)
            size = len(json.dumps(out, ensure_ascii=False).encode())
            check(size <= self.remaining, "budget")
            self.remaining -= size
        except Blocked as e:
            out = result(name, "denied", reason=str(e))
        except Rejected:
            out = result(name, "denied", reason="not_available")
        except OSError:
            out = result(name, "unavailable", reason="offline")
        except (ValueError, TypeError, OverflowError, RecursionError):
            out = result(name, "denied", reason="invalid")
        handle = object()
        self.receipts[handle] = (out, self.serial)
        return handle

    def deliver(self, receipt):
        if receipt is self.budget:
            return result("unknown", "denied", reason="budget")
        value = self.receipts.get(receipt) if type(receipt) is object else None
        if not value:
            return result("unknown", "denied", reason="invalid_receipt")
        out, serial = value
        name = out["tool"]
        if out["state"] == "denied" or out["data"] == {"reason": "offline"}:
            return deepcopy(out)
        try:
            scope, now = self._live(name)
            if name.startswith("web."):
                if scope.web:
                    check(now < scope.web.expires and self.serial == serial, "stale")
            elif name == "reminder.preview":
                saved = out["data"]
                check(not saved.get("source") or saved["source"] in self._sources(now), "stale")
                if saved.get("through"):
                    through_date(saved["through"], now)
            elif name == "precedent.recall":
                known = self._precedents(now)
                check(all(item["ref"] in known for item in out["data"].get("references", [])), "stale")
            elif out["data"].get("at"):
                check(datetime.fromisoformat(out["data"]["at"]).timestamp() > now, "stale")
        except (Blocked, Rejected):
            return result(name, "denied", reason="stale")
        except OSError:
            return result(name, "unavailable", reason="offline")
        if name == "web.search" and out["state"] == "read":
            self.menu_ready = True
        self.delivered.add(receipt)
        return deepcopy(out)

    def native_intent(self, receipt):
        """Host handoff only. Native preview, fresh confirmation and save still mandatory."""
        check(type(receipt) is object and receipt in self.delivered)
        out = self.deliver(receipt)
        check(out["tool"] == "reminder.preview" and out["state"] == "preview", "not_reviewable")
        fields = out["data"]
        source = self._sources(self.clock()).get(fields["source"])
        check(source is not None, "stale")
        return dict(kind="routine", action="start", target=source.target, revision=source.revision,
                    topic=fields["topic"], mode=fields["mode"], through=fields["through"])

    def original(self, receipt, ref):
        """Resolve a selected citation for the host. This is not a permission."""
        check(type(receipt) is object and receipt in self.delivered)
        out = self.deliver(receipt)
        check(out["state"] == "read"
              and ref in [row["ref"] for row in out["data"].get("references", [])], "not_selected")
        if out["tool"] == "precedent.recall":
            check(out["data"]["selected"], "not_selected")
            case = self._precedents(self.clock()).get(ref)
            check(case is not None, "stale")
            return dict(target=case.target, revision=case.revision)
        check(out["tool"] == "web.select")
        page = self.menu[ref]
        return dict(url=page.url, follow=page.follow, version=page.version)
