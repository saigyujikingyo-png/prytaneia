"""Named handoff of a submitted Office Git branch. No shared private folders."""

from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from central import Rejected, encode
from office_authority import Office, Offline
from test_prytaneia_shared import SharedFixture


class AssignmentRecovery(unittest.TestCase):
    def test_reject_partial_restores_without_active_review_exclusion(self):
        for replacement in (
            "",
            "CREATE INDEX active_review_draft ON review_assignments(draft)",
            "CREATE UNIQUE INDEX active_review_draft ON review_assignments(draft) WHERE stage='accepted'",
        ):
            with self.subTest(sql=replacement), TemporaryDirectory() as root:
                Office(root, Offline(), workers=0).stop()
                db = sqlite3.connect(Path(root) / "ledger.sqlite")
                try:
                    with db:
                        db.execute("DROP INDEX active_review_draft")
                        if replacement:
                            db.execute(replacement)
                finally:
                    db.close()
                with self.assertRaisesRegex(ValueError, "active review constraint"):
                    Office(root, Offline(), workers=0)


class ReviewFixture(SharedFixture):
    def setUp(self):
        super().setUp()
        self.order = self.shop.order(self.shop.supply())
        self.shop.release(self.order)
        self.doc = self.order["doc"]
        self.actor = self.order["seller"]
        self.basis = self.shop.basis(self.order)
        self.item, self.draft = self.submit()

    def submit(self, head=None, task=None):
        item = self.a.workspace_put(
            self.actor, "private notes", b"submitted", 180, self.nonce(), task=task
        )["item"]
        draft = self.a.workspace_draft(self.actor, item, self.doc, head, self.nonce())[
            "draft"
        ]
        return item, draft

    def invite_params(self, **changes):
        return dict(
            dict(
                doc=self.doc,
                draft=self.draft,
                reviewer="lead",
                basis=self.basis,
                expires=self.now[0] + 120,
                nonce=self.nonce(),
            ),
            **changes,
        )

    def invite(self, **changes):
        return self.a.invite_review(self.actor, **self.invite_params(**changes))[
            "assignment"
        ]

    def response(self, assignment, who="lead", response="accept"):
        info = self.a.space_reviews(who, assignment=assignment)
        return dict(
            assignment=assignment,
            revision=info["revision"],
            response=response,
            nonce=self.nonce(),
        )

    def take(self, assignment):
        return self.a.respond_review("lead", **self.response(assignment))

    def pointers(self, who):
        return [x for x in self.a.briefing(who)["items"] if x.get("assignment")]


class ReviewTests(ReviewFixture):
    def test_full_http_handoff_preserves_original_review_and_publication(self):
        private = self.a.workspace_put(
            self.actor, "never sent", b"secret", 50, "unshared"
        )["item"]
        before = self.a.one("SELECT count(*) FROM grants")[0]
        params = self.invite_params()
        status, offer = self.call("review.invite", params, self.actor)
        self.assertEqual(status, 200)
        self.assertEqual(
            self.call("review.invite", params, self.actor), (status, offer)
        )
        ref = offer["assignment"]
        self.assertEqual(self.pointers("lead")[0]["action"], "consider_review")
        self.assertEqual(self.pointers(self.actor)[0]["action"], "await_response")
        for who in ("alternate", "finance", "sales-b", "observer", "warehouse"):
            self.assertEqual(self.pointers(who), [])
            self.assertEqual(self.call("space.reviews", offer, who)[0], 404)
        listed = self.call("space.reviews", {}, "lead")[1]
        self.assertEqual(listed["items"][0]["assignment"], ref)
        status, desk = self.call("space.reviews", offer, "lead")
        self.assertEqual(status, 200)
        self.assertEqual(
            (desk["stage"], desk["direction"], desk["counterpart"]),
            ("invited", "in", self.actor),
        )
        self.assertEqual(desk["draft"], self.draft)
        self.assertEqual(
            self.a.space_reviews(self.actor, assignment=ref)["direction"], "out"
        )
        for name in ("secret", "private notes", private, self.item, "submitted"):
            self.assertNotIn(name, encode([listed, desk, self.pointers("lead")]))
        for item in (self.item, private):
            self.assertEqual(self.call("space.get", dict(item=item), "lead")[0], 404)
        self.assertEqual(
            self.call("read", dict(doc=self.doc, v=self.draft), "lead"),
            (200, dict(text="submitted")),
        )
        review = dict(
            doc=self.doc,
            draft=self.draft,
            basis=self.basis,
            assignment=ref,
            nonce="approval",
        )
        self.assertEqual(self.call("review", review, "lead")[0], 409)
        self.a.workspace_clear(self.actor, self.item, self.nonce())
        reply = self.response(ref)
        status, receipt = self.call("review.respond", reply, "lead")
        self.assertEqual(status, 200)
        self.assertEqual(self.call("review.respond", reply, "lead"), (status, receipt))
        self.assertEqual(self.pointers("lead")[0]["action"], "review_assigned")
        self.assertEqual(self.pointers(self.actor)[0]["action"], "await_reviewer")
        self.assertFalse(
            self.a.one("SELECT 1 FROM reviews WHERE draft=?", (self.draft,))
        )
        self.assertRaises(
            Rejected, self.a.publish, "lead", self.doc, self.draft, None, "not-reviewed"
        )
        self.assertEqual(self.call("review", review, "lead")[0], 200)
        self.assertEqual(self.call("review", review, "lead")[0], 200)
        self.assertFalse(self.pointers(self.actor))
        self.assertFalse(self.pointers("lead"))
        self.assertEqual(
            self.a.one("SELECT stage FROM review_assignments WHERE id=?", (ref,))[0],
            "reviewed",
        )
        self.assertIsNone(self.a._plan(self.doc)["head"])
        self.assertEqual(
            self.call(
                "publish",
                dict(doc=self.doc, v=self.draft, expected=None, nonce="release"),
                "lead",
            )[0],
            200,
        )
        self.assertEqual(self.a.read(self.actor, self.doc), b"submitted")
        self.assertEqual(self.a.one("SELECT count(*) FROM grants")[0], before)
        self.assertFalse(self.a.one("SELECT 1 FROM proposals"))

    def test_mismatched_basis_deadline_or_old_invite_cannot_pass(self):
        raw = self.a.draft(
            self.actor, self.doc, io.BytesIO(b"direct"), None, "manual", "direct"
        )["draft"]
        for bad in [
            dict(draft=raw),
            dict(reviewer=self.actor),
            dict(reviewer="observer"),
            dict(reviewer="export"),
            dict(basis="0" * 64),
            dict(basis="bad"),
            dict(expires=self.now[0]),
            dict(expires=True),
            dict(expires=self.now[0] + 601),
        ]:
            with self.subTest(bad):
                self.assertRaises(Rejected, self.invite, **bad)
        ref = self.invite()
        self.assertRaises(Rejected, self.invite, reviewer="alternate")
        p = self.response(ref)
        for who in [self.actor, "alternate", "finance"]:
            self.assertEqual(self.call("review.respond", p, who)[0], 404)
        for change in [
            dict(response="withdraw"),
            dict(response="publish"),
            dict(revision="b" * 64),
            dict(actor="lead"),
        ]:
            self.assertGreaterEqual(
                self.call("review.respond", dict(p, **change), "lead")[0], 400
            )
        self.take(ref)
        self.assertRaises(
            Rejected, self.a.respond_review, "lead", **dict(p, response="decline")
        )
        self.assertRaises(Rejected, self.a.respond_review, "lead", **self.response(ref))
        _, other = self.submit()
        for who, draft, basis in [
            ("alternate", self.draft, self.basis),
            ("lead", other, self.basis),
            ("lead", self.draft, "0" * 64),
        ]:
            self.assertRaises(
                Rejected,
                self.a.review,
                who,
                self.doc,
                draft,
                self.nonce(),
                basis=basis,
                assignment=ref,
            )
        self.assertFalse(
            self.a.one(
                "SELECT 1 FROM reviews WHERE draft IN (?,?)", (other, self.draft)
            )
        )

    def test_decline_withdraw_reassign_and_old_receipt(self):
        first = self.invite()
        args = self.response(first, response="decline")
        reply = self.a.respond_review("lead", **args)
        self.assertFalse(self.pointers("lead"))
        self.assertEqual(self.pointers(self.actor)[0]["action"], "choose_reviewer")
        self.assertEqual(
            self.a.space_reviews(self.actor, assignment=first)["stage"], "declined"
        )
        self.assertEqual(
            self.a.workday(self.actor)["agenda"][0]["action"], "choose_reviewer"
        )
        self.assertRaises(Rejected, self.a.space_reviews, "alternate", assignment=first)
        self.assertRaises(Rejected, self.a.space_reviews, "lead", assignment=first)
        second = self.invite()
        self.assertRaises(Rejected, self.a.space_reviews, self.actor, assignment=first)
        self.assertEqual([i["assignment"] for i in self.pointers(self.actor)], [second])
        self.assertNotEqual(first, second)
        self.assertEqual(self.a.respond_review("lead", **args), reply)
        self.assertEqual(self.pointers("lead")[0]["assignment"], second)
        self.take(second)
        args = self.response(second, self.actor, "withdraw")
        self.a.respond_review(self.actor, **args)
        self.assertRaises(
            Rejected,
            self.a.review,
            "lead",
            self.doc,
            self.draft,
            "old",
            basis=self.basis,
            assignment=second,
        )
        third = self.invite(reviewer="alternate")
        self.assertEqual(self.pointers("alternate")[0]["assignment"], third)
        self.assertEqual(self.pointers("lead"), [])

    def test_workflow_review_by_existing_reviewer_closes_invite(self):
        ref = self.invite()
        self.a.review("alternate", self.doc, self.draft, "normal", basis=self.basis)
        self.assertFalse(self.pointers(self.actor))
        self.assertEqual(
            self.a.one("SELECT stage FROM review_assignments WHERE id=?", (ref,))[0],
            "superseded",
        )
        self.assertRaises(Rejected, self.invite)

    def test_replacement_released_evidence_requires_another_request(self):
        ref = self.invite()
        self.take(ref)
        self.shop.release(self.order, "supply")
        new = self.shop.basis(self.order)
        self.assertNotEqual(new, self.basis)
        self.assertFalse(self.pointers("lead"))
        self.assertRaises(
            Rejected,
            self.a.review,
            "lead",
            self.doc,
            self.draft,
            self.nonce(),
            basis=new,
            assignment=ref,
        )
        self.assertRaises(Rejected, self.invite)
        new_id = self.invite(basis=new)
        self.assertNotEqual(ref, new_id)
        self.assertEqual(
            self.a.one("SELECT count(*) FROM review_assignments WHERE stage='invited'")[
                0
            ],
            1,
        )

    def test_parent_publication_disables_claim_without_deleting_the_draft(self):
        ref = self.invite()
        stale = self.response(ref)
        _, other = self.submit()
        self.a.review("lead", self.doc, other, "normal", basis=self.basis)
        self.a.publish("lead", self.doc, other, None, "other")
        self.assertFalse(self.pointers("lead"))
        self.assertRaises(Rejected, self.a.respond_review, "lead", **stale)
        self.assertEqual(self.a.read(self.actor, self.doc, self.draft), b"submitted")

    def test_target_rights_cannot_revive_old_review_on_regrant(self):
        self.shop.allow(self.order, "alternate", "grant")
        for right, person in [
            ("edit", self.actor),
            ("history", "lead"),
            ("publish", "lead"),
        ]:
            ref = self.invite()
            for available in (False, True):
                self.a.rule(
                    "alternate",
                    self.doc,
                    "p:" + person,
                    right,
                    available,
                    None,
                    self.nonce(),
                )
                self.assertFalse(self.pointers("lead"))
                self.assertFalse(self.pointers(self.actor))
                self.assertRaises(
                    Rejected, self.a.space_reviews, "lead", assignment=ref
                )

    def test_expiry_inside_acceptance_or_review_rolls_back(self):
        first = self.invite(expires=self.now[0] + 2)
        accept = self.response(first)

        def time_out(point):
            if point == "before_commit":
                self.now[0] += 2

        with patch.object(self.a, "fault", time_out):
            self.assertRaises(Rejected, self.a.respond_review, "lead", **accept)
        self.assertFalse(self.pointers("lead"))
        fresh = self.invite(expires=self.now[0] + 2)
        self.take(fresh)
        with patch.object(self.a, "fault", time_out):
            self.assertRaises(
                Rejected,
                self.a.review,
                "lead",
                self.doc,
                self.draft,
                "late",
                basis=self.basis,
                assignment=fresh,
            )
        self.assertFalse(
            self.a.one("SELECT 1 FROM reviews WHERE draft=?", (self.draft,))
        )
        self.assertEqual(
            self.a.one("SELECT stage FROM review_assignments WHERE id=?", (fresh,))[0],
            "accepted",
        )

    def test_competing_reviewers_and_accept_cancel_race_have_one_winner(self):
        def send(user):
            return self.call(
                "review.invite", self.invite_params(reviewer=user), self.actor
            )

        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(send, ["lead", "alternate"]))
            self.assertEqual(sorted(x[0] for x in attempts), [200, 409])
            request = next(x[1]["assignment"] for x in attempts if x[0] == 200)
            user = self.a.space_reviews(self.actor, assignment=request)["counterpart"]
            paths = [(user, "accept"), (self.actor, "withdraw")]
            args = [(who, self.response(request, who, act)) for who, act in paths]
            calls = [
                pool.submit(self.call, "review.respond", arg, who) for who, arg in args
            ]
            self.assertEqual(sorted(x.result()[0] for x in calls), [200, 409])

    def test_no_response_when_lost_before_bytes(self):
        ref = self.invite()

        def withdraw(_):
            self.server.before_chunk = None
            self.shop.release(self.order, "need", active=False)

        self.server.before_chunk = withdraw
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.call("space.reviews", dict(assignment=ref), "lead")
        self.assertEqual(err.exception.partial, b"")

    def test_timed_assignment_survives_restart_and_expires_at_exact_boundary(self):
        ref = self.invite(expires=self.now[0] + 5)
        self.take(ref)
        before = self.a.space_reviews("lead", assignment=ref)
        self.a.stop()
        self.app = None
        self.a = self.app = self.server.app = self.shop.a = self.make()
        self.assertEqual(before, self.a.space_reviews("lead", assignment=ref))
        self.now[0] += 5
        self.assertFalse(self.a.space_reviews("lead")["items"])
        self.assertRaises(Rejected, self.a.space_reviews, "lead", assignment=ref)
        self.assertNotEqual(ref, self.invite())

    def test_task_backed_branch_needs_current_task_and_its_window(self):
        self.a.review("lead", self.doc, self.draft, self.nonce(), basis=self.basis)
        head = self.a.publish("lead", self.doc, self.draft, None, self.nonce())[
            "version"
        ]
        task = self.a.watch(
            self.actor, self.doc, "synthetic", "latest", None, [], 45, 1, self.nonce()
        )["task"]
        _, self.draft = self.submit(head, task)
        self.assertRaises(Rejected, self.invite)
        ref = self.invite(expires=self.now[0] + 30)
        self.a.cancel(self.actor, task, self.nonce())
        self.assertFalse(self.pointers("lead"))
        self.assertRaises(Rejected, self.a.space_reviews, "lead", assignment=ref)
