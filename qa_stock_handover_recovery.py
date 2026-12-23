"""Abrupt process exits around the atomic volunteer switch and acknowledgment."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from qa_backend import require
from qa_inventory_partner import Book
from qa_service_recovery import store
from qa_stock_groups import TEAM, trial, notified
from qa_stock_handover import SCOPE, private, review, provision, preview, take


def cut(root, step, point):
    """Interrupt a new process with its own ledger. Never touch an existing store."""
    root.mkdir(mode=0o700, exist_ok=False)
    with trial(root) as f:
        f.pair(review_scope=SCOPE)
        a = f.app
        lead = take(f, "lead", a.now() + 600, "original")["case"]
        if step == "handover":
            a.offer_handoff(
                "lead", lead, review(f, "lead", lead)["handoff_pin"], "pass"
            )
            v = preview(f, "editor")
            actor, op, command = "editor", "followup.take", a.take_followup
            args = [v["ref"], v["pin"], a.now() + 600]
        else:
            provision(f, available="52")
            f.process(0)
            f.process(1)
            actor, op, command = "lead", "followup.finish", a.finish_followup
            args = [lead, review(f, "lead", lead)["proof"]]
        (root / "attempt.json").write_text(encode([actor, op, args]))

        def stop(phase):
            if phase == point and a.one(
                "SELECT 1 FROM receipts WHERE actor=? AND op=? AND nonce='cut'",
                (actor, op),
            ):
                os._exit(73)

        a.fault = stop
        command(actor, *args, "cut")
        raise AssertionError("did not interrupt the transaction")


def reopen(root, step, point):
    actor, op, args = json.loads((root / "attempt.json").read_text())
    provider = Book(root / "fixture.db")
    before = provider.counts()
    accepted = point == "after_commit"
    expected_owner = (
        "lead" if not accepted else "editor" if step == "handover" else None
    )
    expected_state = (
        "unverified"
        if not accepted
        else "superseded"
        if step == "handover"
        else "reviewed"
    )
    reads = 2 if step == "handover" else 4
    require(
        before["spent"] == before["verified"] == before["issued"] == reads,
        "issuer prefix",
    )
    with store(root) as a:
        require(
            a.one("PRAGMA quick_check")[0] == "ok"
            and not a.one("PRAGMA foreign_key_check"),
            "ledger health",
        )
        checkpoint = a.checkpoint()
        _, receipt = a._receipt(actor, op, "cut", args)
        require((receipt is not None) == accepted, "wrong receipt")
        original = a.one("SELECT id FROM followups WHERE owner='lead'")[0]
        result = a.read_followup("lead", original)
        require(result["state"] == expected_state, "original state")
        if not accepted:
            require(result["offered"] == (step == "handover"), "original promise lost")
        owners = [
            r[0]
            for r in a.db.execute("SELECT owner FROM followups WHERE closed IS NULL")
        ]
        require(
            owners == ([expected_owner] if expected_owner else []), "wrong owner count"
        )
        if accepted:
            expected = (
                {"case": a.one("SELECT id FROM followups WHERE owner='editor'")[0]}
                if step == "handover"
                else {"reviewed": original}
            )
            require(receipt == expected, "receipt does not match the case")
        require(not a.erp._grants and not a.erp._facts, "restored live stock")
        views = {name: a.workday(name) for name in TEAM}
        require(not notified(views), "stale number")
        reminders = [name for name, d in views.items() for item in private(d)]
        require(reminders == owners, "phantom or missing personal follow-up")
        require(
            not a.one("SELECT 1 FROM proposals") and a.checkpoint() == checkpoint,
            "unexpected action",
        )
    after = provider.counts()
    require(before == after, "read on recovery")
    return dict(
        active=owners,
        original=expected_state,
        receipt=accepted,
        additional_reads=after["spent"] - before["spent"],
        reply="UNKNOWN",
        provider_reads=before["spent"],
    )


def recovery():
    out = {}
    for step in ("handover", "finish"):
        out[step] = {}
        for point in ("before_commit", "after_commit"):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d) / "crash"
                p = subprocess.run(
                    [
                        sys.executable,
                        "-ISB",
                        "-Werror",
                        str(Path(__file__).resolve()),
                        "--cut",
                        str(root),
                        step,
                        point,
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=40,
                )
                require(
                    p.returncode == 73 and not p.stdout and not p.stderr,
                    "unexpected child exit",
                )
                out[step][point] = reopen(root, step, point)
    return out


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps(recovery(), indent=2, sort_keys=True))
    elif (
        len(sys.argv) == 5
        and sys.argv[1] == "--cut"
        and sys.argv[3] in ("handover", "finish")
        and sys.argv[4] in ("before_commit", "after_commit")
    ):
        cut(Path(sys.argv[2]), *sys.argv[3:])
    else:
        raise SystemExit("Run without arguments")
