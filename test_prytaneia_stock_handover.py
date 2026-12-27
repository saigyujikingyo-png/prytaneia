"""A stock alert can outlive one reading only as a human commitment."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from central import Rejected, encode
from office_briefing import ranking_input
from office_files import sha
from office_web import Handler
from qa_stock_handover_recovery import recovery
from qa_stock_groups import trial, signals, notified, VISIBLE
from qa_stock_handover import (
    SCOPE,
    Shifts,
    active,
    night,
    preview,
    private,
    provision,
    review,
    take,
)


def recheck(f, available="52", **kwargs):
    group = provision(f, available=available, **kwargs)
    for i in range(len(f.orders)):
        f.process(i)
    return group


def open_count(f):
    return f.app.one("SELECT count(*) FROM followups WHERE closed IS NULL")[0]


class StockHandoverTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))

    def current(self, *, handler="lead", **kwargs):
        f = self.stack.enter_context(trial(self.root, **kwargs))
        self.group = f.pair(review_scope=SCOPE)
        self.until = f.app.now() + 3600
        case = take(f, handler, self.until, "take")["case"]
        return f, case

    def test_incomplete_overnight_check_then_recurrence(self):
        result = night()
        self.assertEqual(result["desks"], 10)
        self.assertEqual(result["unaffected"], 7)
        self.assertEqual(result["requested_reads"], 8)
        self.assertEqual(result["paired_receipts"], 8)
        self.assertEqual(result["automatic_reads"], 0)
        self.assertEqual(result["first_state"], "unverified")
        self.assertEqual(result["after_next_restart"], "reviewed")
        self.assertEqual(result["recurring_priority"], list(VISIBLE))

    def test_forced_exit_on_both_sides_of_handover_and_finish(self):
        results = recovery()
        for step in ("handover", "finish"):
            before, after = (
                results[step]["before_commit"],
                results[step]["after_commit"],
            )
            self.assertEqual(before["active"], ["lead"])
            self.assertEqual(after["active"], ["editor"] if step == "handover" else [])
            self.assertFalse(before["receipt"])
            self.assertTrue(after["receipt"])
            for row in (before, after):
                self.assertEqual(row["reply"], "UNKNOWN")
                self.assertEqual(row["additional_reads"], 0)

    def test_single_check_cannot_be_silently_upgraded(self):
        f = self.stack.enter_context(trial(self.root))
        old = f.plan()
        # Keep the original wire format independent of optional group fields.
        self.assertIsNone(old.review_scope)
        self.assertIsNone(old.schedule)
        body = {
            "team": old.team,
            "domain": old.domain,
            "lines": tuple(asdict(line) for line in old.lines),
        }
        self.assertEqual(
            old.pin, sha(encode(["stock.combined-shortfall.v1", body]).encode())
        )
        for invalid in (False, "sku", "A" * 64):
            with self.assertRaises(Rejected):
                f.plan(review_scope=invalid)
        self.assertNotEqual(old.pin, f.plan(review_scope=SCOPE).pin)
        f.pair()
        (cue,) = signals(f.client.call("lead", "workday.get"))
        self.assertNotIn("reviewable", cue)
        f.client.call("lead", "followup.preview", 404, ref=cue["ref"])
        self.assertTrue(all(o.review["use"] == "combined_shortfall" for o in f.orders))
        self.assertEqual(open_count(f), 0)

    def test_review_is_opted_in_for_every_member(self):
        f = self.stack.enter_context(trial(self.root))
        old, new = f.plan(), f.plan(review_scope=SCOPE)
        f.approve(old)
        f.offer(new)
        a, b = f.orders
        self.assertEqual(a.review["use"], "stock_followup")
        self.assertIn("recheck_status", a.review["discloses"])
        self.assertNotIn(SCOPE, encode(a.review))
        self.assertNotIn(b.target, encode(a.review))
        f.client.call(
            a.actor, "workspace.read", 409, job=a.handle, accept_stock=b.review["pin"]
        )
        self.assertEqual(f.provider.book.counts()["issued"], 0)
        f.process(0, 403)
        self.assertFalse(notified(f.panel()))
        self.assertEqual(open_count(f), 0)

    def test_cannot_steal_assign_or_dismiss_someone_elses_job(self):
        f, case = self.current()
        c = f.client
        v = preview(f, "clerk")
        self.assertNotIn("case", v)
        self.assertEqual(v["state"], "handling")
        self.assertEqual(v["handler"], "lead")
        take(f, "clerk", self.until, "steal", view=v, status=409)
        hand = review(f, "lead", case)["handoff_pin"]
        c.call(
            "lead",
            "followup.handoff",
            400,
            case=case,
            pin=hand,
            nonce="force",
            owner="clerk",
        )
        c.call("lead", "followup.handoff", 409, case=case, pin="a" * 64, nonce="stale")
        c.call("lead", "followup.finish", 409, case=case, proof=hand, nonce="skip")
        for actor in ("manager", "viewer", "buyer", "clerk", f.orders[0].actor):
            c.call(actor, "followup.get", 404, case=case)
            c.call(actor, "followup.handoff", 404, case=case, pin=hand, nonce="steal")
            c.call(actor, "followup.release", 404, case=case, nonce="lost")
            c.call(actor, "followup.finish", 404, case=case, proof=hand, nonce="skip")
            self.assertEqual(c.call(actor, "followup.mine")["items"], [])
        mine = preview(f, "lead")
        for op, args in (
            ("wait", dict(doc=f.orders[0].target, slot="product")),
            ("resume", {}),
        ):
            c.call(
                "lead",
                "followup." + op,
                409,
                ref=mine["ref"],
                pin=mine["pin"],
                nonce=op,
                **args,
            )
        self.assertEqual(open_count(f), 1)

    def test_voluntary_handoff_concurrent_claim_and_retry(self):
        f, case = self.current()
        c = f.client
        pin = review(f, "lead", case)["handoff_pin"]
        offered = dict(case=case, pin=pin, nonce="handoff")
        expected = c.call("lead", "followup.handoff", **offered)
        self.assertEqual(expected, {"offered": case})
        self.assertEqual(active(f.panel()), list(VISIBLE))
        self.assertEqual(review(f, "lead", case)["state"], "offered")
        take(f, "lead", self.until, "self", status=409)
        c.call("lead", "followup.handoff", 409, **dict(offered, nonce="repeat"))
        candidates = {actor: preview(f, actor) for actor in ("clerk", "editor")}
        ready = threading.Barrier(2)

        def accept(actor):
            v = candidates[actor]
            ready.wait(5)
            try:
                return f.app.take_followup(actor, v["ref"], v["pin"], self.until, "new")
            except Rejected as error:
                return error.status

        with ThreadPoolExecutor(2) as pool:
            outcomes = dict(zip(candidates, pool.map(accept, candidates), strict=True))
        (winner,) = [a for a, val in outcomes.items() if isinstance(val, dict)]
        self.assertIn(409, outcomes.values())
        self.assertEqual(open_count(f), 1)
        self.assertEqual(active(f.panel()), [winner])
        self.assertEqual(review(f, "lead", case)["state"], "superseded")
        self.assertEqual(c.call("lead", "followup.handoff", **offered), expected)
        self.assertEqual(
            take(f, winner, self.until, "new", view=candidates[winner]),
            outcomes[winner],
        )
        take(f, winner, self.until + 1, "new", view=candidates[winner], status=409)
        self.assertEqual(f.app.one("SELECT count(*) FROM followups")[0], 2)

    def test_due_with_current_evidence_has_no_public_handler(self):
        f = self.stack.enter_context(trial(self.root))
        f.pair(review_scope=SCOPE)
        deadline = f.app.now() + 2
        stale = preview(f, "clerk")
        case = take(f, "lead", deadline, "morning")["case"]
        with patch.object(f.app, "now", return_value=deadline):
            v = preview(f, "clerk")
            self.assertNotIn("handler", v)
            self.assertEqual(v["state"], "due")
            take(f, "clerk", deadline + 10, "old", view=stale, status=409)
            take(f, "clerk", deadline + 10, "fresh", view=v)
        self.assertEqual(review(f, "lead", case)["state"], "superseded")

    def test_cannot_commit_beyond_own_permissions(self):
        f = self.stack.enter_context(trial(self.root))
        deadline = f.app.now() + 120
        f.app.rule("lead", f.orders[0].target, "p:clerk", "edit", True, deadline, "end")
        f.grant()
        f.pair(review_scope=SCOPE)
        for i, bad in enumerate((deadline, deadline + 1, f.app.now() - 1)):
            take(f, "clerk", bad, "bad-" + str(i), status=409)
        case = take(f, "clerk", deadline - 1, "ok")["case"]
        self.assertEqual(review(f, "clerk", case)["check_at"], deadline - 1)

    def test_new_issuer_version_same_gap_keeps_priority_but_not_old_pin(self):
        f, case = self.current()
        old = review(f, "lead", case)["handoff_pin"]
        recheck(f, "42")
        self.assertEqual(active(f.panel()), ["lead"])
        self.assertEqual(preview(f, "editor")["state"], "handling")
        f.client.call("lead", "followup.handoff", 409, case=case, pin=old, nonce="old")
        recheck(f, "41")
        self.assertEqual(active(f.panel()), list(VISIBLE))
        v = preview(f, "editor")
        self.assertEqual(v["state"], "changed")
        fresh = take(f, "editor", self.until, "help", view=v)["case"]
        self.assertNotEqual(case, fresh)
        self.assertEqual(review(f, "lead", case)["state"], "superseded")
        self.assertEqual(active(f.panel()), ["editor"])

    def test_expired_proof_is_private_and_can_offer_without_a_source_read(self):
        f, case = self.current()
        c = f.client
        f.provider.book.revoke(handle=f.orders[1].scope)
        day = f.panel()
        self.assertFalse(notified(day))
        self.assertEqual([a for a, d in day.items() if private(d)], ["lead"])
        (cue,) = private(day["lead"])
        self.assertEqual(cue["priority"], 4)
        self.assertNotIn(case, encode(ranking_input(day["lead"]["briefing"])))
        self.assertEqual(cue["inventory"], "unverified")
        self.assertNotIn("shortfall", encode(cue))
        self.assertNotIn("jobs", encode(cue))
        pin = review(f, "lead", case)["handoff_pin"]
        c.call("lead", "followup.handoff", case=case, pin=pin, nonce="offer")
        self.assertTrue(review(f, "lead", case)["offered"])
        self.assertFalse(active(f.panel()))
        self.assertEqual(f.provider.book.counts()["issued"], 2)
        recheck(f, "42")
        self.assertEqual(preview(f, "editor")["state"], "offered")

    def test_sufficient_recheck_is_personal_and_requires_acknowledgement(self):
        f, case = self.current()
        c = f.client
        recheck(f, "50")
        p = review(f, "lead", case)
        self.assertEqual(p["state"], "verified")
        self.assertFalse(notified(f.panel()))
        self.assertEqual(active(f.panel()), ["lead"])
        c.call(
            "editor", "followup.finish", 404, case=case, proof=p["proof"], nonce="guess"
        )
        c.call("lead", "followup.finish", 409, case=case, proof="0" * 64, nonce="wrong")
        recheck(f, "51")
        c.call(
            "lead", "followup.finish", 409, case=case, proof=p["proof"], nonce="stale"
        )
        fresh = review(f, "lead", case)
        args = dict(case=case, proof=fresh["proof"], nonce="ack")
        self.assertEqual(c.call("lead", "followup.finish", **args), {"reviewed": case})
        f.app.erp.close(f.orders[1].desk)
        self.assertEqual(c.call("lead", "followup.finish", **args), {"reviewed": case})
        self.assertEqual(review(f, "lead", case)["state"], "reviewed")
        self.assertEqual(open_count(f), 0)
        self.assertFalse(private(c.call("lead", "workday.get")))

    def test_revoking_one_source_before_finish_cannot_count_as_success(self):
        f, case = self.current()
        recheck(f)
        proof = review(f, "lead", case)["proof"]
        f.provider.book.revoke(handle=f.orders[0].scope)
        f.client.call(
            "lead", "followup.finish", 409, case=case, proof=proof, nonce="stale"
        )
        self.assertEqual(review(f, "lead", case)["state"], "unverified")
        self.assertEqual(open_count(f), 1)

    def test_different_period_cannot_supply_a_result_for_the_previous_period(self):
        f, case = self.current()
        recheck(f, "52", scope=sha(b"same warehouse / following week"))
        self.assertEqual(review(f, "lead", case)["state"], "unverified")
        recheck(f, "53", scope=None)
        self.assertEqual(review(f, "lead", case)["state"], "unverified")
        recheck(f, "54")
        self.assertEqual(review(f, "lead", case)["state"], "verified")

    def test_reconfirmation_is_new_work_unrelated_edit_is_quiet(self):
        f, case = self.current()
        o = f.orders[0]
        required = f.read(0)["event"]

        def record(topic, value, expected=0):
            f.client.call(
                o.actor,
                "field.set",
                doc=o.source,
                version=o.version,
                topic=topic,
                value=value,
                expected=expected,
            )

        record("other.note", "not on the bill")
        self.assertEqual(active(f.panel()), ["lead"])
        record("stock.required", o.quantity, required)
        recheck(f, "43")
        self.assertEqual(preview(f, "editor")["state"], "open")
        self.assertEqual(review(f, "lead", case)["state"], "unverified")
        f.client.call("lead", "followup.release", case=case, nonce="withdraw")
        self.assertEqual(review(f, "lead", case)["state"], "released")
        self.assertEqual(active(f.panel()), list(VISIBLE))

    def test_no_regrant_revival_or_detail_after_loss(self):
        f, case = self.current(handler="clerk")
        c = f.client
        target = f.orders[-1].target
        for active_now in (False, True):
            f.app.rule(
                "lead", target, "p:clerk", "discover", active_now, None, str(active_now)
            )
            c.call("clerk", "followup.get", 404, case=case)
            (entry,) = c.call("clerk", "followup.mine")["items"]
            self.assertEqual(
                entry, dict(case=case, check_at=self.until, state="unavailable")
            )
            self.assertFalse(private(c.call("clerk", "workday.get")))
        c.call("clerk", "followup.release", case=case, nonce="release")
        self.assertEqual(open_count(f), 0)

    def test_owner_of_group_does_not_displace_individual_urgency(self):
        f, _ = self.current(available="22")
        day = f.client.call("editor", "workday.get")
        (cluster,) = [a for a in day["agenda"] if a["action"] == "coordinate"]
        (group,) = signals(day)
        self.assertEqual(cluster["priority"], 2)
        self.assertEqual(len(cluster["refs"]), 2)
        self.assertEqual(cluster["refs"][-1], group["ref"])
        self.assertEqual(group["priority"], 4)
        self.assertTrue(group["reviewable"])

    def test_one_storekeeper_sixteen_receipts_make_one_case(self):
        f, case = self.current(amounts=("2",) * 16, available="30", one_operator=True)
        self.assertEqual(len(review(f, "lead", case)["jobs"]), 16)
        self.assertEqual(open_count(f), 1)
        self.assertEqual(f.provider.book.counts()["spent"], 16)
        self.assertEqual(active(f.panel()), ["lead"])
        f.provider.book.revoke(handle=f.orders[7].scope)
        self.assertFalse(notified(f.panel()))
        self.assertEqual(review(f, "lead", case)["state"], "unverified")

    def test_old_preparation_never_authorizes_new_day(self):
        shifts = Shifts(self.root, self.stack)
        f = self.stack.enter_context(shifts.shift())
        shifts.load(f)
        f.pair(review_scope=SCOPE)
        a, c = f.app, f.client
        due = shifts.now + 200
        case = take(f, "lead", due, "take")["case"]
        view = c.call("lead", "workday.get")
        c.call(
            "lead",
            "briefing.mark",
            revision=view["briefing"]["revision"],
            return_at=due + 10,
            nonce="mark",
        )
        day = c.call("lead", "workday.get")
        a.enable_preparation()

        def wait_ready(revision):
            end = time.monotonic() + 4
            while time.monotonic() < end:
                with a.cv:
                    cache = a._prepared.get("lead")
                    if cache and cache[0] == revision:
                        self.assertNotIn(case, cache[1])
                        self.assertNotIn("shortfall", cache[1])
                        return
                time.sleep(0.01)
            self.fail("Preparation never reached latest authorized revision")

        wait_ready(day["revision"])
        (alert,) = signals(day)
        before = a.checkpoint()
        with a.cv:
            shifts.advance(90)
            a.cv.notify_all()
        new = c.call("lead", "workday.get")
        (cue,) = private(new)
        self.assertIn(cue["ref"], new["before_return"])
        self.assertEqual(cue["priority"], 4)
        task = next(j for j in new["agenda"] if cue["ref"] in j["refs"])
        self.assertTrue(task["before_return"])
        self.assertEqual(task["priority"], 2)
        wait_ready(new["revision"])
        c.call("lead", "workday.trace", 409, revision=day["revision"], ref=alert["ref"])
        self.assertFalse(signals(new))
        self.assertEqual(before, a.checkpoint())
        self.assertEqual(f.provider.book.counts()["spent"], 2)

    def test_private_deadline_wakes_only_the_volunteer(self):
        f = self.stack.enter_context(trial(self.root))
        f.pair(review_scope=SCOPE)
        case = take(f, "lead", f.app.now() + 1, "soon")["case"]
        f.app.erp.close(f.orders[0].desk)
        c = f.client
        mine = c.call("lead", "briefing")
        other = c.call("editor", "briefing")
        original = f.app.checkpoint()
        self.assertEqual(private(dict(briefing=mine))[0]["priority"], 4)
        after = c.call("lead", "briefing", since=mine["revision"], wait_ms=2800)
        self.assertEqual(private(dict(briefing=after))[0]["priority"], 2)
        self.assertNotEqual(mine["revision"], after["revision"])
        self.assertTrue(review(f, "lead", case)["due"])
        self.assertEqual(c.call("editor", "briefing"), other)
        self.assertEqual(f.app.checkpoint(), original)

    def test_recheck_cannot_cross_a_new_source_authority(self):
        f, case = self.current()
        recheck(f)
        self.assertEqual(review(f, "lead", case)["state"], "verified")
        g = f.app.erp._grants
        ref = f.orders[1].scope
        old = g[ref]
        # Isolate authority matching from the provider's own proof checks.
        other = replace(
            old, stock=replace(old.stock, authority=sha(b"another authority"))
        )
        with f.app.cv, patch.dict(g, {ref: other}):
            self.assertEqual(f.app.read_followup("lead", case)["state"], "unverified")

    def test_no_inventory_details_or_live_handles_in_the_case(self):
        f, case = self.current()
        row = f.app.one("SELECT * FROM followups WHERE id=?", (case,))
        value = encode([row["members"], row["consent"]])
        for o in f.orders:
            for raw in (
                o.handle,
                o.session,
                o.scope,
                o.desk,
                o.run,
                o.source,
                o.version,
                o.item.sku,
            ):
                self.assertNotIn(raw, value)
        for key in (
            "shortfall",
            "balance",
            "available_quantity",
            "unit",
            "stock.required",
            SCOPE,
        ):
            self.assertNotIn(key, value)
        self.assertEqual(len(review(f, "lead", case)["jobs"]), 2)
        with f.app.cv:
            f.app.db.execute(
                "UPDATE followups SET binding=? WHERE id=?", ("a" * 64, case)
            )
        f.client.call("lead", "followup.get", 409, case=case)
        f.client.call("lead", "workday.get", 409)

    def test_commit_fence_loss_before_take_rolls_back_everything(self):
        f = self.stack.enter_context(trial(self.root))
        group = f.pair(review_scope=SCOPE)
        v = preview(f, "lead")
        a = f.app
        old = a.checkpoint()

        def remove(point):
            if point == "before_commit":
                a.store.path(group.lines[-1].original).unlink()

        with patch.object(a, "fault", remove), self.assertRaises(Rejected) as e:
            a.take_followup("lead", v["ref"], v["pin"], a.now() + 60, "gone")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(open_count(f), 0)
        self.assertEqual(a.checkpoint(), old)
        self.assertIsNone(a.one("SELECT 1 FROM receipts WHERE op='followup.take'"))

    def test_commit_fence_loss_or_expiry_at_finish_does_not_close(self):
        f, case = self.current()
        g = recheck(f)
        app = f.app
        original = app.checkpoint()
        bound = min(f.read(i)["valid_until"] for i in (0, 1))
        token = review(f, "lead", case)["proof"]
        clock = [app.now()]

        def expire(point):
            if point == "before_commit":
                clock[0] = bound

        def remove(point):
            if point == "before_commit":
                app.store.path(g.lines[0].original).unlink()

        for stop in (expire, remove):
            clock[0] = app.now()
            with (
                patch.object(app, "now", lambda: clock[0]),
                patch.object(app, "fault", stop),
                self.assertRaises(Rejected) as e,
            ):
                app.finish_followup("lead", case, token, "close")
            self.assertEqual(e.exception.status, 409)
            self.assertEqual(open_count(f), 1)
            self.assertEqual(app.checkpoint(), original)
            self.assertIsNone(
                app.one("SELECT 1 FROM receipts WHERE op='followup.finish'")
            )
        self.assertEqual(review(f, "lead", case)["state"], "unverified")

    def test_headers_recheck_all_personal_views_after_file_loss(self):
        original = Handler.send_parts
        for op, code in [
            ("followup.preview", 404),
            ("followup.get", 409),
            ("followup.mine", 409),
        ]:
            with (
                self.subTest(op=op),
                tempfile.TemporaryDirectory() as d,
                trial(Path(d)) as f,
            ):
                group = f.pair(review_scope=SCOPE)
                case = take(f, "lead", f.app.now() + 300, "commit")["case"]
                v = preview(f, "lead")
                self.assertEqual(v["state"], "handling")
                params = {
                    "followup.preview": dict(ref=v["ref"]),
                    "followup.get": dict(case=case),
                    "followup.mine": {},
                }
                gone = []

                def lose(handler, status, parts, length, mime, guard):
                    if status == 200 and handler.path == "/api/" + op and guard:
                        gone.append(op)
                        f.app.store.path(group.lines[-1].original).unlink()
                    return original(handler, status, parts, length, mime, guard)

                with patch.object(Handler, "send_parts", lose):
                    f.client.call("lead", op, code, **params[op])
                self.assertEqual(gone, [op])
                self.assertEqual(review(f, "lead", case)["state"], "unverified")
                self.assertEqual(f.provider.book.counts()["spent"], 2)
