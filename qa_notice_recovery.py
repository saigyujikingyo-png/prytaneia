"""Compare ordinary local notice delivery before and after an ACK is lost."""

import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from central import Rejected
from office_authority import Office, Offline
from office_tools import LocalFixtureSink


def trial(root, delay):
    now = 1000.0
    sink = LocalFixtureSink(root / "inbox")

    def open_service():
        return Office(root / "db", Offline(), workers=0, clock=lambda: now)

    def approved(n):
        request = app.propose(
            "staff",
            doc,
            version,
            "fixture:inbox",
            "order-deadline",
            "check",
            now + 10 + n,
            f"propose{n}",
        )
        entry = request["proposal"], request["digest"]
        app.approve("staff", *entry, f"approve{n}")
        return entry

    def lose_confirmation(phase):
        if phase == "effect_before_ack":
            raise TimeoutError("synthetic confirmation lost")

    def status(operation, *args):
        try:
            operation("staff", *args, sink)
        except Rejected as exc:
            return exc.status
        return 200

    app = open_service()
    try:
        app.seed(["staff"], {"group": ["staff"]})
        doc = app.create("staff", "group", "Order", "create")["doc"]
        draft = app.draft(
            "staff", doc, io.BytesIO(b"order7"), None, "fixture", "draft"
        )["draft"]
        app.review("staff", doc, draft, "rev")
        version = app.publish("staff", doc, draft, None, "pub")["version"]
        original, other = approved(1), approved(2)
        with patch.object(app, "fault", lose_confirmation):
            first = status(app.deliver, *original)
    finally:
        app.stop()

    app = open_service()
    try:
        retry = status(app.deliver, *original)
        alternate = status(app.deliver, *other)
        now += delay
        reconcile = status(app.reconcile_effect, original[0])
        return dict(
            first=first,
            same_id=retry,
            new_id=alternate,
            files=len(list(sink.root.iterdir())),
            reconcile=reconcile,
            states=sorted(
                row[0] for row in app.db.execute("SELECT state FROM proposals")
            ),
        )
    finally:
        app.stop()


if __name__ == "__main__":
    result = {}
    for scenario, delay in (("while_live", 0), ("after_expiry", 20)):
        with tempfile.TemporaryDirectory() as directory:
            result[scenario] = trial(Path(directory), delay)
    print(json.dumps(result, indent=2, sort_keys=True))
