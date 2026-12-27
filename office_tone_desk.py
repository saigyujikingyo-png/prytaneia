"""Personal review-card copy in the disposable team host. Off by default."""

from dataclasses import asdict
import re

from central import Rejected, Obsolete
from office_files import fail
from office_fixed import handover, LIMIT
from office_fixed_review import prepare_review
from office_library import digest, exact
from office_team import today
from office_tone import MODES, Presentation
from office_web import stamp


def cautions(day):
    """Supplement the original warning. A cue cannot certify an external fact."""
    actions = {row["action"] for row in day["queue"]}
    lines = []
    if "check_receipt" in actions:
        lines.append("结果未知。先查原操作回执，不要重复提交。")
    if "review_delivery" in actions or "review_release" in actions:
        lines.append("本卡未核实质检放行状态。核实前不能承诺发货。")
    if "check_erp" in actions or "sync_source" in actions:
        lines.append("本卡未检查源系统，不能把缺失值当作零。")
    return lines


class PersonalCards:
    """No preference, preview or lookup is accepted from another workspace.

    The append-only preference journal is private to the host, separate from
    the shared change feed, task versions and action receipts. The revision
    sent to one session cannot be transferred even to another of its logins.
    """

    def __init__(self, team):
        self.team = team
        self.app = app = team.spaces.app
        with app.tx():
            app.db.execute("""CREATE TABLE IF NOT EXISTS personal_card_copy(
                id INTEGER PRIMARY KEY, owner TEXT NOT NULL, audience TEXT NOT NULL,
                mode TEXT NOT NULL, at REAL NOT NULL)""")
            app.db.execute("""CREATE INDEX IF NOT EXISTS personal_copy_latest
                ON personal_card_copy(owner,audience,id)""")

    def available(self, session):
        try:
            self.team.forms.scope(session)
        except Rejected as e:
            if e.status in (403, 404):
                return False
            raise
        return True

    def _read(self, session):
        if self.team.personal_cards is not self:
            fail(404)
        scope = self.team.forms.scope(session)
        row = self.app.one(
            """SELECT id,mode FROM personal_card_copy WHERE owner=?
             AND audience=? ORDER BY id DESC LIMIT 1""",
            (scope.actor, scope.audience),
        )
        mode = row["mode"] if row and row["mode"] in MODES else "default"
        pin = digest(
            [
                "personal-cards.v1",
                session.ref,
                scope.audience,
                row["id"] if row else 0,
                mode,
            ]
        )
        return scope, mode, pin

    def request(self, session, msg):
        put = msg["op"] == "tone.set"
        exact(msg, "op", "day", *(("mode", "revision") if put else ()))
        day = msg["day"]
        if type(day) is not str or not re.fullmatch("[0-9a-f]{64}", day):
            fail(400)
        if put and (
            type(msg["mode"]) is not str
            or msg["mode"] not in MODES
            or type(msg["revision"]) is not str
            or not re.fullmatch("[0-9a-f]{64}", msg["revision"])
        ):
            fail(400)
        a = self.app
        with a.cv:
            scope, mode, pin = self._read(session)
            before = stamp(a, "workday.get"), a._next_boundary()

            def current():
                if self.team.forms.scope(session) != scope:
                    fail(409)
                snapshot = today(a, scope.actor)
                if day != snapshot["revision"]:
                    fail(409)
                return snapshot

            data = current()
            if put:
                if msg["revision"] != pin:
                    fail(409)
                if mode != msg["mode"]:

                    def authority():
                        if (
                            self.team.personal_cards is not self
                            or self.team.forms.scope(session) != scope
                        ):
                            fail(409)
                        self.team.guard(session, before)

                    with a.tx(check_source=authority):
                        if self._read(session) != (scope, mode, pin):
                            fail(409)
                        a.db.execute(
                            """INSERT INTO personal_card_copy(owner,audience,mode,at)
                            VALUES (?,?,?,?)""",
                            (scope.actor, scope.audience, msg["mode"], a.now()),
                        )
                    scope, mode, pin = self._read(session)
            full = len(data["queue"]) <= LIMIT
            # Unknown actions and authority-sensitive decisions keep the baseline.
            safe = {
                "review",
                "review_assigned",
                "consider_review",
                "prepare",
                "await_reviewer",
                "await_review",
                "await_response",
                "await_draft",
                "await_inputs",
                "check_intake",
            }
            alert = any(
                row["action"] not in safe or row["priority"] < 3
                for row in data["queue"]
            )
            pref = Presentation(mode, enabled=True, complete=full, warning=alert)
            try:
                card = prepare_review(lambda: handover(current()), presentation=pref)
            except Obsolete:
                fail(409)
            return dict(
                day=day,
                revision=pin,
                mode=mode,
                company=scope.project,
                cautions=cautions(data),
                review=asdict(card) if card else None,
            ), ("personal_cards", (before, pin))

    def guard(self, session, fence):
        before, pin = fence
        with self.app.cv:
            self.team.guard(session, before)
            if self._read(session)[2] != pin:
                fail(409)
