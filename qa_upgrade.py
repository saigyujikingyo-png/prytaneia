"""Run a real v4 writer, interrupted v5 migration, upgrade and old-writer refusal.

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


def verify_snapshot(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        check(db.execute("PRAGMA user_version").fetchone()[0] == 4)
        check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
        check(not db.execute("PRAGMA foreign_key_check").fetchall())
        check(
            not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name IN ('shift_marks','actor_changes')"
            ).fetchone()
        )
        for table, col in (("release_slots", "upstream"), ("attestations", "onward")):
            check(col not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")})
        check(db.execute("SELECT count(*) FROM review_evidence").fetchone()[0] == 1)
    finally:
        db.close()


def stage(mode, path, root):
    sys.path.insert(0, str(path.resolve(strict=True)))
    import office_schema
    from office_authority import Office, Offline

    check(office_schema.VERSION == (4 if mode in ("seed", "old") else 5))
    data = root / "data"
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
        raise AssertionError("v4 reopened an upgraded ledger")
    if mode == "failure":
        office_schema.CONTINUITY_SCHEMA += ("CREATE TABLE docs (dummy INTEGER)",)
        try:
            app = open_app()
        except sqlite3.OperationalError as exc:
            check("already exists" in str(exc))
        else:
            app.stop()
            raise AssertionError("Fault not reached")
        verify_snapshot(data / "ledger.sqlite")
        verify_snapshot(data / "ledger.pre-v5.sqlite")
        return "rolled_back"
    app = open_app()
    try:
        if mode == "seed":
            app.seed(["owner"], {"team": ["owner"]}, [("group", "team", ["owner"])])
            source = app.create("owner", "team", "Source", "input")["doc"]
            target = app.create("owner", "team", "Target", "output")["doc"]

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
            return "v4_reviewed"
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
            tuple(app.one("SELECT upstream,onward FROM release_slots,attestations"))
            == (0, None)
        )
        check(app.one("PRAGMA user_version")[0] == 5)
        check(not app.one("PRAGMA foreign_key_check"))
        check(app.one("PRAGMA integrity_check")[0] == "ok")
        check(app.briefing("owner")["marked_at"] is None)
        points = list(data.glob("ledger.pre-v5.sqlite*"))
        check(len(points) == 2)
        for p in points:
            verify_snapshot(p)
        return "v5_preserved"
    finally:
        app.stop()


def run(previous):
    here = Path(__file__).resolve()
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for action in ("seed", "failure", "upgrade", "old", "verify"):
            source = previous if action in ("seed", "old") else here.parent
            proc = subprocess.run(
                [sys.executable, "-ISB", str(here), action, str(source), tmp],
                text=True,
                stdout=subprocess.PIPE,
                check=True,
                timeout=15,
            )
            results.append(proc.stdout.strip())
    return dict(stages=results, schema=[4, 5], network=False, fixture_only=True)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in (
        "seed",
        "failure",
        "upgrade",
        "old",
        "verify",
    ):
        print(stage(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])))
    else:
        cli = argparse.ArgumentParser(description=__doc__)
        cli.add_argument("--previous", type=Path, required=True)
        cli.add_argument("--out", type=Path, required=True)
        args = cli.parse_args()
        result = run(args.previous)
        with args.out.open("x") as stream:
            json.dump(result, stream, indent=2)
            stream.write("\n")
        print(json.dumps(result))
