"""Run a real v4 to v16 writer, interrupted v17 upgrade and old-writer refusal.

Use only reviewed local source for --previous. Each side runs in a clean Python
process on the same new synthetic database. No daemon, user data or network.
"""

import argparse
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile


def check(ok):
    if not ok:
        raise AssertionError("Upgrade expectation failed")


def verify_snapshot(path, previous):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        check(db.execute("PRAGMA user_version").fetchone()[0] == previous)
        check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
        check(not db.execute("PRAGMA foreign_key_check").fetchall())
        count = db.execute(
            "SELECT count(*) FROM sqlite_master WHERE name IN ('shift_marks','actor_changes')"
        ).fetchone()[0]
        check(count == (2 if previous >= 5 else 0))
        for table, col, since in (
            ("release_slots", "upstream", 5),
            ("attestations", "onward", 5),
            ("release_slots", "erp", 6),
            ("release_slots", "record", 7),
            ("release_plans", "checks", 8),
            ("attestations", "shared", 9),
            ("team_members", "joined", 9),
            ("shift_marks", "return_at", 9),
        ):
            names = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            check((col in names) == (previous >= since))
        check(
            bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='review_assignments'"
                ).fetchone()
            )
            == (previous >= 9)
        )
        check(
            bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='contact_offers'"
                ).fetchone()
            )
            == (previous >= 10)
        )
        if previous >= 10:
            check(db.execute("SELECT count(*) FROM contact_offers").fetchone()[0] == 1)
        check(
            bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='followups'"
                ).fetchone()
            )
            == (previous >= 11)
        )
        check(
            bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='drive_feeds'"
                ).fetchone()
            )
            == (previous >= 12)
        )
        check(
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name IN ('staff','staff_sources')"
            ).fetchone()[0]
            == (2 if previous >= 13 else 0)
        )
        check(
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name IN ('revocation_cursor','inventory_heads')"
            ).fetchone()[0] == (2 if previous>=14 else 0)
        )
        check(
            bool(db.execute("SELECT 1 FROM sqlite_master WHERE tbl_name GLOB 'archive_*'").fetchone()) == (previous >= 15)
        )
        check(
            bool(db.execute("SELECT 1 FROM sqlite_master WHERE tbl_name GLOB 'copy_*'").fetchone()) == (previous >= 16)
        )
        check(
            not db.execute("SELECT 1 FROM sqlite_master WHERE tbl_name GLOB 'collection_*'").fetchone()
        )
        if previous >= 12:
            check(
                db.execute("""SELECT count(*) FROM drive_parts p JOIN drive_runs r ON r.id=p.run
                        WHERE r.state='read' AND p.offset=0 AND p.bytes=r.progress""").fetchone()[
                    0
                ]
                == 2
            )
        if previous >= 5:
            check(db.execute("SELECT count(*) FROM shift_marks").fetchone()[0] == 1)
        check(db.execute("SELECT count(*) FROM review_evidence").fetchone()[0] == 1)
    finally:
        db.close()


def drive_sample(app, root, seed=None):
    """A v12 or v13 writer stops mid-file. Authority must not survive by implication."""
    from central import Rejected
    from office_files import sha
    from office_wedrive import Folder, CHUNK, Original
    from qa_pipeline_inputs import entry, content, page, listing

    d = app.drive
    payload = b"x" * (CHUNK + 113)
    state = root / "private-drive.json"
    if seed:
        token, source = seed
    else:
        token, source, feed, jobs = json.loads(state.read_text())
    folder = Folder("owner", "office", source, "report", "member", "room", "folder", 1)
    if seed:
        feed = d.authorize(token, folder, 1300)
        scan = d.scan("owner", feed, "start")["run"]
        raw = listing(
            entry(payload), entry(payload, fileid="doc2", file_name="Other.csv")
        )
        d.step("owner", scan, reader=page(raw))
        jobs = []
        for row in d.catalog("owner", feed, scan)["entries"]:
            pin = Original(row["remote"], row["edition"], row["bytes"], sha(payload))
            job = d.select("owner", feed, scan, pin, "pick-" + pin.remote)["run"]
            check(d.step("owner", job, reader=content(payload))["progress"] == CHUNK)
            jobs.append(job)
        state.write_text(json.dumps([token, source, feed, jobs]))
        return

    def denied(call, *args):
        try:
            call(*args)
        except Rejected:
            return
        raise AssertionError("Unexpected access to an old drive grant")

    first, second = jobs
    for job in jobs:
        denied(d.status, "owner", job)
    check(not app.staff.state("owner"))
    check(d.authorize(token, folder, 1300) == feed)
    check(all(d.status("owner", j)["progress"] == CHUNK for j in jobs))
    reads = []

    def read(query):
        body = json.loads(query.arguments)
        reads.append([body["offset"], body["length"]])
        return content(payload)(query)

    final = d.resume("owner", first, reader=read)
    check(reads == [[CHUNK, 113]] and final["state"] == "inspect")
    check(final["original_sha256"] == sha(payload))
    with app.store.verified(sha(payload), len(payload)) as parts:
        check(b"".join(parts) == payload)
    check(app.one("SELECT count(*) FROM drive_parts WHERE run=?", (second,))[0] == 1)
    operator = "local-operator"
    changes = [
        dict(person="owner", active=False, projects=[], teams=[], retain=[], sources=[])
    ]
    plan = app.staff.preview(operator, changes)
    app.staff.apply(operator, changes, plan["pin"], "remove")
    denied(app.identity, token)
    denied(d.authorize, token, folder, 1300)
    for job in jobs:
        denied(d.status, "owner", job)
        check(
            app.one("SELECT state FROM drive_runs WHERE id=?", (job,))[0] == "retired"
        )
    check(not app.one("SELECT 1 FROM drive_parts"))
    check(not app.one("SELECT 1 FROM workspaces WHERE id=?", (final["item"],)))
    check(not app.one("PRAGMA foreign_key_check"))
    check(app.one("PRAGMA integrity_check")[0] == "ok")
    (root / "drive-result.json").write_text(
        json.dumps(
            dict(
                hidden_before_reauthorization=len(jobs),
                local_reads=reads,
                recovered_sha256=final["original_sha256"],
                retired=len(jobs),
            )
        )
    )


def stage(mode, path, root, previous):
    sys.path.insert(0, str(path.resolve(strict=True)))
    import office_schema
    from office_authority import Office, Offline

    check(office_schema.VERSION == (previous if mode in ("seed", "old") else 17))
    data = root / "data"
    backup = f"ledger.pre-v{previous + 1}.sqlite"
    state = root / "synthetic.json"

    def open_app():
        return Office(data, engine=Offline(), clock=lambda: 1000.0, workers=0)

    if mode == "old":
        try:
            app = open_app()
        except ValueError as exc:
            check("Unsupported database version" in str(exc))
            return "old_writer_refused"
        app.stop()
        raise AssertionError("Older writer reopened an upgraded ledger")
    if mode == "failure":
        office_schema.COLLECTION_SCHEMA += ("CREATE TABLE docs (dummy INTEGER)",)
        try:
            app = open_app()
        except sqlite3.OperationalError as exc:
            check("already exists" in str(exc))
        else:
            app.stop()
            raise AssertionError("Fault not reached")
        verify_snapshot(data / "ledger.sqlite", previous)
        verify_snapshot(data / backup, previous)
        return "rolled_back"
    app = open_app()
    try:
        if mode == "seed":
            people = ["owner", "peer"] if previous >= 9 else ["owner"]
            tokens = app.seed(people, {"team": people}, [("group", "team", people)])
            source = app.create("owner", "team", "Source", "input")["doc"]
            target = app.create("owner", "team", "Target", "output")["doc"]

            if previous >= 9:
                for cap in ("read", "discover", "publish", "history"):
                    app.rule("owner", target, "p:peer", cap, True, None, "peer-" + cap)

            def issue(doc, nonce, basis=None):
                draft = app.draft(
                    "owner", doc, io.BytesIO(b"retained content"), None, "manual", nonce
                )["draft"]
                app.review("owner", doc, draft, nonce, basis=basis)
                return app.publish("owner", doc, draft, None, nonce)["version"]

            head = issue(source, "first")
            event = app.set_field(
                "owner", source, "date", head, "2032-04-10", 0, "field"
            )["event"]
            plan = dict(
                doc=target,
                purpose="report",
                reviewers="group",
                recipients="group",
                inputs=[dict(slot="window", source=source, topic="date", team="group")],
                entities=dict(team="office"),
                nonce="plan",
            )
            app.configure_release("local-operator", **plan)
            req = dict(
                doc=target,
                slot="window",
                source=source,
                version=head,
                event=event,
                expected=0,
                active=True,
                expires=1450,
                nonce="grant",
            )
            result = app.attest("owner", **req)
            view = app.basis("owner", target)
            check(view["basis"] is not None)
            v = issue(target, "second", view["basis"])
            published = app.basis("owner", target)
            check(published == dict(view, head=v))
            view = published
            prop = app.propose(
                "owner",
                target,
                v,
                "fixture:inbox",
                "report",
                "Offline",
                1200,
                "proposal",
            )
            app.approve("owner", prop["proposal"], prop["digest"], "approve")
            if previous >= 9:
                item = app.workspace_put(
                    "owner", "Private copy", b"proposed", 500, "put"
                )["item"]
                submitted = app.workspace_draft("owner", item, target, v, "submit")[
                    "draft"
                ]
                invitation = app.invite_review(
                    "owner", target, submitted, "peer", view["basis"], 1300, "invite"
                )
                pending = app.space_reviews("peer", **invitation)
                app.respond_review(
                    "peer",
                    invitation["assignment"],
                    pending["revision"],
                    "accept",
                    "take",
                )
            if previous >= 10:
                consent = dict(doc=target, role="reviewer", expires=1300)
                pin = app.contact_preview("peer", **consent)["pin"]
                app.offer_contact("peer", **consent, pin=pin, nonce="opt-in")
                (root / "offers.json").write_text(json.dumps(app.organization("peer")))
            if previous >= 12:
                drive_sample(app, root, (tokens["owner"], source))
            if previous >= 5:
                options = dict(return_at=1200) if previous >= 9 else {}
                app.mark_briefing(
                    "owner", app.briefing("owner")["revision"], "close", **options
                )
            if previous >= 9:
                accepted = app.space_reviews("peer", **invitation)
                check(accepted["stage"] == "accepted")
                (root / "shift.json").write_text(
                    json.dumps([accepted, app.workday("owner")])
                )
            state.write_text(
                json.dumps(
                    [
                        plan,
                        req,
                        result,
                        view,
                        v,
                        app.preview("owner", prop["proposal"]),
                        prop,
                        app.checkpoint(),
                    ]
                )
            )
            return f"v{previous}_reviewed"
        plan, req, result, view, v, old, prop, revision = json.loads(state.read_text())
        target = plan["doc"]
        check(
            app.configure_release("local-operator", **plan)
            == dict(doc=target, inputs=1)
        )
        check(app.attest("owner", **req) == result)
        check(view == app.basis("owner", target))
        check(old == app.preview("owner", prop["proposal"]))
        check(app.read("owner", target, v) == b"retained content")
        check(app.checkpoint() == revision)
        check(
            tuple(
                app.one(
                    "SELECT upstream,onward,erp,record FROM release_slots,attestations"
                )
            )
            == (0, None, None, None)
        )
        check(app.one("PRAGMA user_version")[0] == 17)
        if previous >= 12:
            check(app.one("SELECT count(*) FROM drive_parts")[0] == 2)
        else:
            check(not app.one("SELECT 1 FROM drive_runs"))
        check(not app.one("SELECT 1 FROM followups"))
        check(app.my_followups("owner") == {"items": [], "before": None})
        if previous >= 10:
            check(
                json.loads((root / "offers.json").read_text())
                == app.organization("peer")
            )
            check(len(app.organization("peer")["offers"]) == 1)
        else:
            check(not app.one("SELECT 1 FROM contact_offers"))
        if previous >= 9:
            accepted, day = json.loads((root / "shift.json").read_text())
            check(
                app.space_reviews("peer", assignment=accepted["assignment"]) == accepted
            )
            check(app.workday("owner") == day)
            check(
                app.one("SELECT return_at FROM shift_marks WHERE actor='owner'")[0]
                == 1200
            )
            if previous < 10:
                check(app.organization("peer")["offers"] == [])
            requests = app.flow("owner", target)["nodes"][0]["requests"]
            check(
                len(requests) == 1
                and requests[0]["assignment"] == accepted["assignment"]
            )
        else:
            check(not app.one("SELECT 1 FROM review_assignments"))
            check(not app.one("SELECT 1 FROM shift_marks WHERE return_at IS NOT NULL"))
        check(not app.one("SELECT 1 FROM team_members WHERE joined IS NOT NULL"))
        check(not app.one("SELECT 1 FROM attestations WHERE shared IS NOT NULL"))
        check(not app.one("SELECT 1 FROM release_plans WHERE checks IS NOT NULL"))
        check(not app.one("SELECT 1 FROM record_checks"))
        check(not app.one("PRAGMA foreign_key_check"))
        check(app.one("PRAGMA integrity_check")[0] == "ok")
        check(app.briefing("owner")["marked_at"] == (1000.0 if previous >= 5 else None))
        points = list(data.glob(backup + "*"))
        check(len(points) == 2)
        for p in points:
            verify_snapshot(p, previous)
        if mode == "verify" and previous >= 12:
            drive_sample(app, root)
        return "v17_preserved"
    finally:
        app.stop()


def run(previous, from_version=4):
    here = Path(__file__).resolve()
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for action in ("seed", "failure", "upgrade", "old", "verify"):
            source = previous if action in ("seed", "old") else here.parent
            proc = subprocess.run(
                [
                    sys.executable,
                    "-ISB",
                    str(here),
                    action,
                    str(source),
                    tmp,
                    str(from_version),
                ],
                text=True,
                stdout=subprocess.PIPE,
                check=True,
                timeout=15,
            )
            results.append(proc.stdout.strip())
        report = dict(
            stages=results, schema=[from_version, 17], network=False, fixture_only=True
        )
        if from_version >= 12:
            report["drive"] = json.loads((Path(tmp) / "drive-result.json").read_text())
        return report


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] in (
        "seed",
        "failure",
        "upgrade",
        "old",
        "verify",
    ):
        print(
            stage(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
        )
    else:
        cli = argparse.ArgumentParser(description=__doc__)
        cli.add_argument("--previous", type=Path, required=True)
        cli.add_argument(
            "--from-version",
            type=int,
            choices=(4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16),
            default=4,
        )
        cli.add_argument("--out", type=Path, required=True)
        args = cli.parse_args()
        result = run(args.previous, args.from_version)
        with args.out.open("x") as stream:
            json.dump(result, stream, indent=2)
            stream.write("\n")
        print(json.dumps(result))
