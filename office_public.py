"""Offline, synthetic catalogue handoff. No ERP, website network or signing keys."""

from datetime import datetime, timezone, date
import json
import re

from central import encode, Rejected
from office_files import fail, sha
from office_library import _receipt, _meta, project_role, exact, COMPANIES

ISSUE = "office-catalogue-preview/1"
STAGES = ["material", "process", "inspection", "release"]
SCOPES = ("quality-system", "product-test", "facility")
MAX_CARDS = 120


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        fail(400, "Repeated field")
    return obj


def _ymd(text):
    if type(text) is not str or not re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", text):
        fail(400, "Expected ISO date")
    try:
        return date.fromisoformat(text)
    except ValueError:
        fail(400)


def _active(card, now):
    today = datetime.fromtimestamp(now, timezone.utc).date()
    cert = card["certificate"]
    return _ymd(cert["from"]) <= today <= _ymd(cert["through"])


def parse_card(raw, now=None):
    # No free prose, private references, source documents, batch IDs, numbers,
    # employee names, URLs or programmable templates cross this boundary.
    if not 1 <= len(raw) <= 2048:
        fail(400)
    try:
        card = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except (ValueError, UnicodeError, RecursionError):
        fail(400)
    exact(card, "grade", "family", "certificate", "trace")
    if type(card["grade"]) is not str or not re.fullmatch(
        r"SYN-[A-Z][0-9]{2}", card["grade"]
    ):
        fail(400)
    if card["family"] not in tuple(f"{i:02}" for i in range(1, 13)):
        fail(400)
    c = card["certificate"]
    exact(c, "scope", "from", "through")
    if c["scope"] not in SCOPES or _ymd(c["from"]) > _ymd(c["through"]):
        fail(400)
    if card["trace"] not in (STAGES, STAGES[1:], STAGES[2:]):
        fail(400)
    if now is not None and not _active(card, now):
        fail(409, "Outside certificate validity")
    return card


def last_decision(a, version):
    row = a.one(
        """SELECT id,kind,actor FROM changes WHERE target=?
           AND kind IN ('shelf-allow-site','shelf-stop-site') ORDER BY id DESC LIMIT 1""",
        (version,),
    )
    return list(row) if row else None


def approval(a, version):
    row = last_decision(a, version)
    return row if row and row[1] == "shelf-allow-site" else None


def decide(a, actor, doc, version, plan):
    allow = plan["kind"] == "release"
    event = a.event("shelf-allow-site" if allow else "shelf-stop-site", version, actor)
    record = dict(
        doc=doc,
        version=version,
        pin=plan["pin"],
        reason=plan.get("reason"),
        digest=plan["entries"][0]["digest"],
    )
    a.remember(actor, "shelf.site", str(event), record, lambda: record)


def snapshot(a):
    """Full replace only. Host-side export, never a desktop read verb."""
    with a.cv:
        now = int(a.now())
        rows = []
        for d in a.db.execute("SELECT * FROM docs WHERE head IS NOT NULL"):
            if d["project"] not in COMPANIES or not (grant := approval(a, d["head"])):
                continue
            serial, _, actor = grant
            try:
                if project_role(a, actor, d["project"]) != "reviewer":
                    continue
                a.need(actor, d["id"], "read", "publish", "discover")
            except Rejected:
                continue
            receipt = _receipt(a, actor, "shelf.site", str(serial))
            v = a.version(actor, d["id"])
            meta = _meta(a, actor, v)
            if (
                not receipt
                or receipt["doc"] != d["id"]
                or receipt["version"] != v["id"]
                or receipt["digest"] != v["blob"]
                or meta["author"] == actor
                or meta["category"] != "public"
            ):
                fail(409)
            card = parse_card(a.read(actor, d["id"], v["id"], max_bytes=2048))
            if _active(card, now):
                rows.append(dict(company=COMPANIES[d["project"]], **card))
        if len(rows) > MAX_CARDS or len(
            {(r["company"], r["grade"]) for r in rows}
        ) != len(rows):
            fail(409, "Conflicting or excessive site candidates")
        rows.sort(key=lambda r: (r["company"], r["grade"]))
        # Use a separate revision for the public projection. Do not expose
        # private ledger counts or silently keep an earlier, expired projection.
        fingerprint = sha(encode(rows).encode())
        last = a.one(
            "SELECT target FROM changes WHERE kind='shelf-snapshot' ORDER BY id DESC LIMIT 1"
        )
        rev = 1
        if last:
            previous, before = last["target"].split("/", 1)
            rev = int(previous) + (before != fingerprint)
        if not last or before != fingerprint:
            with a.tx():
                a.event("shelf-snapshot", f"{rev}/{fingerprint}", "@catalogue")
        return dict(
            format=ISSUE,
            synthetic=True,
            revision=rev,
            generated=now,
            validBefore=min(now + 86400, (now // 86400 + 1) * 86400),
            rows=rows,
        )


def sample(grade="SYN-M01", family="02"):
    return dict(
        grade=grade,
        family=family,
        trace=STAGES[:],
        certificate={
            "scope": "product-test",
            "from": "2026-01-01",
            "through": "2030-12-31",
        },
    )
