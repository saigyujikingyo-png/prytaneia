"""All new work stays under the opt-in synthetic team host."""

from central import encode
from office_matters import discover
from office_memory import discover as related, precedents
from office_routines import personal


# Leave room in the desk reply for the library, tasks and consultations.
# Never split an item in the middle of a proof or imply a complete scan.
BOARD_BYTES = 480_000


def active(a, actor):
    monitor = getattr(a, "_presence", None)
    return bool(monitor and actor in monitor.actors)


def visible(a, actor, *, shared_only=False):
    if not active(a, actor):
        return dict(matters=[], limited=False, routines=[])
    cases, limited = discover(a, actor)
    cases = sorted(
        (row.view for row in cases),
        key=lambda c: (not c["attention"], c["state"] == "confirmed"),
    )
    records, constrained = related(a, actor)
    memory = sorted(
        (r.view for r in records),
        key=lambda r: (not r["attention"], r["state"] in ("reference", "confirmed")),
    )
    remaining = BOARD_BYTES if not memory else BOARD_BYTES // 2
    for index, case in enumerate(cases):
        remaining -= len(encode(case).encode()) + 1
        if remaining < 0:
            cases, limited = cases[:index], True
            break
    board = dict(
        matters=cases,
        limited=limited,
        routines=[] if shared_only else personal(a, actor),
    )
    if memory or constrained:
        available = BOARD_BYTES - len(encode(cases).encode()) - 128
        for i, record in enumerate(memory):
            available -= len(encode(record).encode()) + 1
            if available < 0:
                memory, constrained = memory[:i], True
                break
        board["memory"] = dict(records=memory, limited=constrained)
        hints = [] if shared_only else precedents(memory)
        if hints and len(encode(hints).encode()) + 24 <= available:
            board["memory"]["examples"] = hints
    return board


def earlier(a, until):
    # The host already wakes on every grant/source expiry and every Office
    # day. Only a follow-through deadline may be earlier than those two.
    due = a.one(
        """SELECT min(json_extract(r.reply, '$.due'))
            FROM changes c JOIN receipts r ON r.actor=c.actor
                AND r.op=c.kind AND r.nonce=CAST(c.id AS TEXT)
            WHERE c.kind IN ('matter.step','crosscheck.step') AND json_extract(r.reply, '$.due')>?
            AND NOT EXISTS (SELECT 1 FROM changes n WHERE n.kind=c.kind
                            AND n.target=c.target AND n.id>c.id)""",
        (a.now(),),
    )[0]
    return min(due, until) if due else until
