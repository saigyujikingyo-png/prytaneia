"""Local office day handoff, projected afresh to the signed-in employee.

Use working evidence, not workstation surveillance or the login time. The
synthetic companies share UTC+8. The scan can skip weekends and non-work days.
"""

from datetime import datetime, timedelta, timezone

from central import Rejected
from office_library import _document, _receipt

ZONE = timezone(timedelta(hours=8))
DAY = 86400

# Only events backed by confirmed ledger facts. No question contents, drafts'
# bytes, private prompts or attempts. A shelf consultation has one event per
# recipient; the initiating person sees the single consultation command.
LABELS = {
    "draft": "draft",
    "review": "review",
    "publish": "publish",
    "shelf-return-confirmed": "return",
    "shelf-consult-confirmed": "consult",
    "shelf-respond-confirmed": "respond",
}
RECENT = """
    SELECT kind,target,at FROM changes
    WHERE actor=? AND at>=? AND at<?
      AND kind IN ('draft','review','publish','shelf-return-confirmed',
                   'shelf-consult-confirmed','shelf-respond-confirmed')
    ORDER BY at DESC, id DESC
"""


def start(now):
    return ((int(now) + 28800) // DAY) * DAY - 28800


def boundary(a):
    tomorrow = start(a.now()) + DAY
    until = a._next_boundary()
    return min(until, tomorrow) if until is not None else tomorrow


def previous(a, actor):
    """Last work date in a rolling month, limited to this person's visible library work."""
    today = start(a.now())
    current, entries, roles = None, {}, {}
    for row in a.db.execute(RECENT, (actor, today - DAY * 30, today)):
        day = start(row["at"])
        if current is not None and day < current:
            break
        doc = row["target"]
        kind = LABELS[row["kind"]]
        if row["kind"].endswith("-confirmed"):
            proof = _receipt(a, actor, "shelf.command", doc)
            if not proof or proof["kind"] != kind:
                continue
            doc = proof["doc"]
        if doc not in roles:
            try:
                d, role = _document(a, actor, doc)
                a.need(actor, doc, "history", "edit" if role == "editor" else "publish")
            except Rejected:
                roles[doc] = None
            else:
                roles[doc] = (role, d["title"], d["project"])
        expected = "editor" if kind in ("respond", "draft") else "reviewer"
        if not roles[doc] or roles[doc][0] != expected:
            continue
        if current is None:
            current = day
        item = entries.setdefault(
            doc, dict(title=roles[doc][1], company=roles[doc][2], actions=[])
        )
        if kind not in item["actions"]:
            item["actions"].insert(0, kind)
    if current is not None:
        return dict(
            date=datetime.fromtimestamp(current, ZONE).date().isoformat(),
            yesterday=today - current == DAY,
            # A short recap, never a replacement for the person's complete work list.
            entries=list(entries.values())[:4],
            total=len(entries),
        )
