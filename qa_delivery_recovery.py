"""Commit, crash and reopen a delivery approval or withdrawal. No command replay."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_authority import Office, Offline
from qa_backend import require
from qa_delivery_watch import LATE, Workshop, warnings


def cut(root, change, point):
    root.mkdir(mode=0o700, exist_ok=False)
    f = Workshop(root / "ledger")
    with f.session():
        f.initial(arrival=LATE)
        if change == "approve":
            f.release("arrival", share=False)
            payload = f.decision("arrival")
        else:
            payload = f.decision("arrival", ttl=0)
        require(
            bool(warnings(f.day()["briefing"]["items"])) == (change == "withdraw"),
            "initial state",
        )
        (root / "prefix.json").write_text(
            encode(
                dict(
                    now=f.now,
                    doc=f.jobs["parts"],
                    previous=payload["expected"],
                    checkpoint=f.app.checkpoint(),
                )
            )
        )

        def stop(phase):
            if phase == point and f.app.one(
                "SELECT 1 FROM receipts WHERE actor='buyer' AND nonce='last' AND op='basis.decide'"
            ):
                os._exit(73)

        f.app.fault = stop
        f.app.attest("buyer", nonce="last", **payload)
        raise AssertionError("did not reach the requested cut")


def reopen(root, change, point):
    initial = json.loads((root / "prefix.json").read_bytes())
    committed = point == "after_commit"
    expected = committed if change == "approve" else not committed
    a = Office(root / "ledger", Offline(), workers=0, clock=lambda: initial["now"])
    try:
        require(
            a.one("PRAGMA quick_check")[0] == "ok"
            and not a.one("PRAGMA foreign_key_check"),
            "integrity",
        )
        before = a.checkpoint()
        require(
            before == initial["checkpoint"] + int(committed), "unexpected event count"
        )
        row = a.one(
            "SELECT reply FROM receipts WHERE actor='buyer' AND nonce='last' AND op='basis.decide'"
        )
        require(bool(row) == committed, "receipt")
        latest = a._latest_decision(initial["doc"], "arrival")
        previous = initial["previous"]
        require(
            latest["id"] == (json.loads(row[0])["decision"] if row else previous),
            "mixed decision",
        )
        require(
            (latest["expires"] is None) == (change == "withdraw" and committed),
            "wrong active bit",
        )
        require(bool(latest["shared"]) == expected, "approval mismatch")
        view = a.workday("sales")
        cues = warnings(view["briefing"]["items"])
        require(len(cues) == int(expected), "delivery view did not follow the ledger")
        if expected:
            detail = a.workday_trace("sales", view["revision"], cues[0]["ref"])
            require(detail["kind"] == "delivery_watch", "missing pointer")
        require(
            a.checkpoint() == before and not a.one("SELECT 1 FROM proposals"),
            "unexpected side effects",
        )
        return dict(
            change=change,
            point=point,
            reply="UNKNOWN",
            committed=committed,
            receipt=bool(row),
            review=bool(cues),
            repeated_commands=0,
        )
    finally:
        a.stop()


def recovery():
    reports = []
    with tempfile.TemporaryDirectory() as directory:
        for change in ("approve", "withdraw"):
            for point in ("before_commit", "after_commit"):
                root = Path(directory) / (change + "-" + point)
                child = subprocess.run(
                    [
                        sys.executable,
                        "-ISB",
                        "-Werror",
                        str(Path(__file__).resolve()),
                        "--cut",
                        str(root),
                        change,
                        point,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=35,
                )
                if child.returncode != 73 or child.stdout or child.stderr:
                    raise RuntimeError(
                        f"unexpected child exit {child.returncode} {child.stderr[-400:]!r}"
                    )
                reports.append(reopen(root, change, point))
    return reports


if __name__ == "__main__":
    if (
        len(sys.argv) == 5
        and sys.argv[1] == "--cut"
        and sys.argv[3] in ("approve", "withdraw")
        and sys.argv[4] in ("before_commit", "after_commit")
    ):
        cut(Path(sys.argv[2]), *sys.argv[3:])
    elif len(sys.argv) == 1:
        print(encode(recovery()))
    else:
        raise SystemExit("Run without arguments on an isolated test host")
