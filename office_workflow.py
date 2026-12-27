"""All new work stays under the opt-in synthetic team host."""

from central import encode
from office_matters import discover
from office_routines import personal


# Leave room in the desk reply for the library, tasks and consultations.
# Never split an item in the middle of a proof or imply a complete scan.
BOARD_BYTES = 480_000


def active(a, actor):
    monitor = getattr(a, "_presence", None)
    return bool(monitor and actor in monitor.actors)


def visible(a, actor):
    if not active(a, actor):
        return dict(matters=[], limited=False, routines=[])
    cases, limited = discover(a, actor)
    cases = sorted(
        (row.view for row in cases),
        key=lambda c: (not c["attention"], c["state"] == "confirmed"),
    )
    remaining = BOARD_BYTES
    for index, case in enumerate(cases):
        remaining -= len(encode(case).encode()) + 1
        if remaining < 0:
            cases, limited = cases[:index], True
            break
    return dict(matters=cases, limited=limited, routines=personal(a, actor))


def earlier(a, until):
    # The host already wakes on every grant/source expiry and every Office
    # day. Only a follow-through deadline may be earlier than those two.
    due = a.one(
        """SELECT min(json_extract(r.reply, '$.due'))
            FROM changes c JOIN receipts r ON r.actor=c.actor
                AND r.op='matter.step' AND r.nonce=CAST(c.id AS TEXT)
            WHERE c.kind='matter.step' AND json_extract(r.reply, '$.due')>?
            AND NOT EXISTS (SELECT 1 FROM changes n WHERE n.kind=c.kind
                            AND n.target=c.target AND n.id>c.id)""",
        (a.now(),),
    )[0]
    return min(due, until) if due else until
