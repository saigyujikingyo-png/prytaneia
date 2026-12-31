"""Read-only host projections. No role, document, URL or destination comes from a model."""
from dataclasses import dataclass
from urllib.parse import urlsplit

from office_browser import NAMES, Reader, WebIssue, address, excerpt
from office_intent_tools import Blocked, check, text
from office_library import COMPANIES, digest
from office_memory import discover
from office_watch_sources import CHOICES, choices


@dataclass(frozen=True, repr=False)
class Source:
    target: str
    revision: str
    topic: str
    modes: tuple
    label: str
    expires: int | float

    def describe(self, ref):
        return dict(ref=ref, topic=self.topic, modes=list(self.modes), label=self.label)


def watch_sources(spaces, session, topic, *, label):
    """label is the host disclosure policy. Returning None withholds an item."""
    check(topic in CHOICES)
    app = spaces.app
    with app.cv:
        actor = spaces.require(session)
        choices_by_target, limited = choices(app, actor, topic)
        released = []
        for item in choices_by_target.values():
            row = item.view
            masked = label(row)
            until = min(session.expires, row.get("expires", session.expires))
            if masked is not None and until > app.now():
                released.append(Source(row["target"], row["revision"], topic,
                                       tuple(row["modes"]), text(masked, 120), until))
        check(spaces.require(session) == actor, "stale")
        return tuple(released), limited


@dataclass(frozen=True, repr=False)
class Case:
    target: str
    revision: str
    company: str
    task: str
    subject: str
    subject_key: str
    participants: str
    sides: tuple
    issued: int
    expires: int

    def describe(self, ref, current):
        differences = None if current is None else [
            ("subject" if k == "subject_key" else k)
            for k in ("company", "task", "subject_key", "sides", "participants")
            if getattr(self, k) != getattr(current, k)
        ]
        return dict(ref=ref, company=self.company, task=self.task, subject=self.subject,
                    sides=list(self.sides), confirmed_at=self.issued, valid_until=self.expires,
                    differences=differences)


def cases(spaces, session, *, label, target=None):
    """Use the native viewer projection and latest proof, never the global history.

    target is the host's selected current case. Do not require the two cases
    to have identical personnel. Each must independently be visible.
    """
    app = spaces.app
    with app.cv:
        actor = spaces.require(session)
        records, limited = discover(app, actor)
        released, active = [], None
        for item in records:
            v = item.view
            if not item.audience or item.expires <= app.now() or len(v["sources"]) < 2:
                continue
            selected = target is not None and v["id"] == target
            if selected:
                if v["state"] not in ("open", "owned", "review"):
                    continue
                issued = max(s["issued"] for s in v["sources"])
            else:
                if v["state"] != "confirmed" or not v["history"]:
                    continue
                last = v["history"][0]
                if last["action"] != "confirm" or not last["current"]:
                    continue
                issued = last["at"]
            subject = label(v)
            if subject is None:
                continue
            sources = v["sources"]
            participants = sorted((s["side"], s["author"], s["publisher"]) for s in sources)
            company = "C" + str(tuple(COMPANIES).index(v["company"]) + 1)
            note = sources[0]["note"]
            case = Case(v["id"], v["revision"], company, note["task"], text(subject, 80),
                        digest(note["subject"]), digest(participants),
                        tuple(sorted({s["side"] for s in sources})), issued, item.expires)
            if selected:
                active = case
            else:
                released.append(case)
        check(spaces.require(session) == actor and (target is None or active is not None), "stale")
        return tuple(sorted(released, key=lambda c: (-c.issued, c.target))), active, limited


@dataclass(frozen=True, repr=False)
class Page:
    url: str
    title: str
    body: str
    version: str
    checked: int
    truncated: bool
    follow: int | None = None

    def option(self, ref, query):
        # All candidates remain eligible; literal presence is only a hint.
        return dict(ref=ref, site=urlsplit(self.url).hostname, title=self.title,
                    contains=query.casefold() in (self.title + " " + self.body).casefold(),
                    link_only=self.follow is not None)

    def cite(self, ref, query):
        result = self.option(ref, query)
        if self.follow is None:
            needle = query.casefold()
            part = excerpt(self.body, needle) if needle in self.body.casefold() else self.body[:300]
            result.update(snippet=part, version=self.version, checked_at=self.checked,
                          partial=self.truncated or part != self.body)
        return result


@dataclass(frozen=True, repr=False)
class Site:
    pages: tuple
    expires: int | float
    limited: bool = False


def site(reader, *, approved, expires):
    """Only already-rendered public text and current same-site offers.

    The host separately verifies model disclosure for this exact scope.
    This function does not start a browser, fetch a link or upload a query.
    """
    check(type(reader) is Reader and approved(reader.scope) is True, "web_not_approved")
    try:
        report = reader.result()
        check(report["uploads"] is False and report["authoritative"] is False)
        check(1 <= len(report["pages"]) <= 3)
        host = urlsplit(reader.start).hostname
        sample = reader.provider.sample
        pages = []
        for p in report["pages"]:
            url = address(p["url"], sample=sample)
            parts = urlsplit(url)
            check(parts.hostname == host and not parts.query and not parts.fragment, "scope")
            title = text(" ".join(p["title"].split()), 180)
            body = text(" ".join(p["text"].split()), 12000)
            pages.append(Page(url, title, body, p["digest"], p["checkedAt"], p["truncated"]))
        for ref in reader.menu().get(NAMES[1], ()):
            row = reader.offers[ref]
            url = address(row["url"], sample=sample)
            parts = urlsplit(url)
            check(parts.hostname == host and not parts.query and not parts.fragment, "scope")
            pages.append(Page(url, text(" ".join(row["label"].split()), 130), "", "", 0, True, ref))
        reader.current()
        check(approved(reader.scope) is True, "stale")
        return Site(tuple(pages[:16]), expires, len(pages) > 16)
    except WebIssue:
        raise Blocked("web_unavailable") from None
