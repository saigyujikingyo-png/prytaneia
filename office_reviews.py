"""Request a human review of a submitted branch without sharing private workspace data."""

from central import Rejected, encode, ident
from office_files import fail, finite, key, sha
from office_storage import DIGEST


def _revision(row):
    return sha(encode([row["id"], row["stage"], row["revision"]]).encode())


def _digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        fail(400, "Expected a current digest")
    return value


class ReviewAssignments:
    def _review_parties(self, plan, author, reviewer):
        if (
            not plan
            or author == reviewer
            or not self._in_team(author, plan["recipients"])
            or not self._in_team(reviewer, plan["recipients"])
            or not self._in_team(reviewer, plan["reviewers"])
        ):
            fail()
        doc = plan["doc"]
        return min(
            self.need(author, doc, "discover", "read", "edit"),
            self.need(reviewer, doc, "discover", "read", "publish", "history"),
        )

    def _review_target(self, plan, sender, reviewer, draft, basis, expires, *, writing):
        until = self._review_parties(plan, sender, reviewer)
        doc = plan["doc"]
        version = self.version(sender, doc, draft)
        if (
            version["author"] != sender
            or version["kind"] != "draft"
            or not version["source"].startswith("workspace:")
        ):
            fail()
        # Existing draft access, including task and history checks, must
        # already hold on both desks. A request never grants read access.
        self.version(reviewer, doc, draft)
        if version["parent"] != plan["head"] or self.one(
            "SELECT 1 FROM reviews WHERE draft=?", (draft,)
        ):
            fail(409, "Refresh the submitted branch")
        origin = self.one("SELECT task FROM draft_basis WHERE draft=?", (draft,))
        if not origin:
            fail()
        if origin["task"] is not None:
            work, _ = self._work_info(origin["task"])
            until = min(until, work["deadline"])
        _, record, _ = self._evidence(plan, require=writing, verify=True)
        if not record or sha(encode(record).encode()) != basis:
            fail(409, "Refresh the released evidence")
        until = min(until, *(pin[8] for pin in record[3]))
        if not self.now() < expires <= until:
            fail(409, "Review window is not current")
        self._valid_until(expires)

    def invite_review(self, actor, doc, draft, reviewer, basis, expires, nonce):
        ident(draft)
        ident(reviewer)
        _digest(basis)
        expires = float(finite(expires))
        with self.tx():
            plan = self._plan(ident(doc))
            self._review_parties(plan, actor, reviewer)

            def save():
                self._review_target(
                    plan, actor, reviewer, draft, basis, expires, writing=True
                )
                old = self.one(
                    """SELECT * FROM review_assignments
                    WHERE draft=? AND stage IN ('invited','accepted')""",
                    (draft,),
                )
                if (
                    old
                    and old["epoch"] == plan["epoch"]
                    and old["basis"] == basis
                    and old["expires"] > self.now()
                ):
                    fail(409, "A reviewer is already requested for this draft")
                event = self.event("review.invite", doc, actor)
                if old:
                    self.db.execute(
                        """UPDATE review_assignments SET stage='superseded',
                        revision=? WHERE id=?""",
                        (event, old["id"]),
                    )
                assignment = key()
                self.db.execute(
                    """INSERT INTO review_assignments
                    (id,doc,draft,sender,reviewer,basis,epoch,expires,stage,revision)
                    VALUES(?,?,?,?,?,?,?,?,'invited',?)""",
                    (
                        assignment,
                        doc,
                        draft,
                        actor,
                        reviewer,
                        basis,
                        plan["epoch"],
                        expires,
                        event,
                    ),
                )
                return dict(assignment=assignment)

            return self.remember(
                actor,
                "review.invite",
                nonce,
                [doc, draft, reviewer, basis, expires],
                save,
            )

    def _party_assignment(self, actor, assignment):
        row = self.one(
            """SELECT * FROM review_assignments
            WHERE id=? AND (sender=? OR reviewer=?)""",
            (ident(assignment), actor, actor),
        )
        if not row:
            fail()
        return row

    def _current_assignment(self, row, *, writing=False, viewer=None):
        # A refusal leaves the author one actionable handoff. Never expose
        # a past refusal to the next reviewer or reopen an older request.
        if row["expires"] <= self.now():
            fail(409, "Refresh the review request")
        if row["stage"] == "declined" and viewer == row["sender"] and not writing:
            if self.one(
                "SELECT 1 FROM review_assignments WHERE draft=? AND revision>? LIMIT 1",
                (row["draft"], row["revision"]),
            ):
                fail()
        elif row["stage"] not in ("invited", "accepted"):
            fail(409, "Refresh the review request")
        plan = self._plan(row["doc"])
        if not plan or plan["epoch"] != row["epoch"]:
            fail()
        self._review_target(
            plan,
            row["sender"],
            row["reviewer"],
            row["draft"],
            row["basis"],
            row["expires"],
            writing=writing,
        )
        return plan

    def _assigned_review(self, actor, assignment, doc, draft, basis):
        row = self._party_assignment(actor, assignment)
        if row["reviewer"] != actor or row["doc"] != doc or row["draft"] != draft:
            fail()
        if row["stage"] != "accepted" or basis != row["basis"]:
            fail(409, "Accept and verify the current assignment first")
        self._current_assignment(row, writing=True)

    def respond_review(self, actor, assignment, revision, response, nonce):
        _digest(revision)
        if response not in ("accept", "decline", "withdraw"):
            fail(400, "Unknown response")
        with self.tx():
            row = self._party_assignment(actor, assignment)
            if actor != row["sender" if response == "withdraw" else "reviewer"]:
                fail()
            self._review_parties(self._plan(row["doc"]), row["sender"], row["reviewer"])

            def save():
                self._current_assignment(row, writing=True)
                if _revision(row) != revision or (
                    response == "accept" and row["stage"] != "invited"
                ):
                    fail(409, "Refresh the review request")
                event = self.event("review." + response, row["doc"], actor)
                stage = {
                    "accept": "accepted",
                    "decline": "declined",
                    "withdraw": "withdrawn",
                }[response]
                self.db.execute(
                    "UPDATE review_assignments SET stage=?, revision=? WHERE id=?",
                    (stage, event, assignment),
                )
                return dict(assignment=assignment, response=response)

            return self.remember(
                actor, "review.respond", nonce, [assignment, revision, response], save
            )

    def _review_queue(self, actor, *, doc=None):
        rows = self.db.execute(
            """SELECT * FROM review_assignments
            WHERE ((reviewer=? AND stage IN ('invited','accepted')) OR
                   (sender=? AND stage IN ('invited','accepted','declined')))
            AND expires>? AND (? IS NULL OR doc=?) ORDER BY expires,id""",
            (actor, actor, self.now(), doc, doc),
        )
        for row in rows:
            try:
                plan = self._current_assignment(row, viewer=actor)
            except Rejected as exc:
                if exc.status not in (404, 409):
                    raise
                continue
            yield row, plan

    def _assignment_items(self, actor):
        for row, plan in self._review_queue(actor):
            if actor == row["reviewer"]:
                action = (
                    "consider_review"
                    if row["stage"] == "invited"
                    else "review_assigned"
                )
            elif row["stage"] == "declined":
                action = "choose_reviewer"
            else:
                action = (
                    "await_response" if row["stage"] == "invited" else "await_reviewer"
                )
            yield dict(
                doc=row["doc"],
                purpose=plan["purpose"],
                action=action,
                assignment=row["id"],
                _current=_revision(row),
                _branch=row["draft"],
                _expires=row["expires"],
            )

    def space_reviews(self, actor, *, assignment=None):
        """Pointers only. The candidate is read through the normal version API."""
        with self.cv:
            if assignment is not None:
                row = self._party_assignment(actor, assignment)
                plan = self._current_assignment(row, viewer=actor)
                return dict(
                    assignment=assignment,
                    revision=_revision(row),
                    stage=row["stage"],
                    doc=row["doc"],
                    head=plan["head"],
                    draft=row["draft"],
                    basis=row["basis"],
                    direction="in" if actor == row["reviewer"] else "out",
                    counterpart=row["reviewer"]
                    if actor == row["sender"]
                    else row["sender"],
                    expires=row["expires"],
                )
            items = []
            for task in self._assignment_items(actor):
                if len(items) >= 256:
                    fail(409, "Too many pending review requests")
                items.append({k: v for k, v in task.items() if not k.startswith("_")})
            return dict(items=items)
