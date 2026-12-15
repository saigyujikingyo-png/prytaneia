"""Cross-role warnings without new read, dispatch or approval rights."""

from concurrent.futures import ThreadPoolExecutor
from decimal import localcontext
import http.client
import io
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch

from central import Rejected, encode
from office_authority import Office, Offline
from office_briefing import ranking_input
from office_comparisons import compare
from test_prytaneia_sessions import HttpFixture

MATERIAL = dict(id="parts", kind="materials", need="start", supply="eta", team="build")
DISPATCH = dict(id="ship", kind="dispatch", need="promise", supply="ready", team="sell")
STOCK = dict(
    id="availability",
    kind="stock",
    need="request",
    supply="free",
    team="stock",
    sku="M7",
    unit="pcs",
)


def amount(n, **extra):
    return encode(dict({"sku": "M7", "unit": "pcs", "quantity": n}, **extra))


class Signals(HttpFixture):
    def make(self):
        return Office(self.root, Offline(), workers=0, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.a = self.app
        self.tokens.update(
            self.a.seed(
                [
                    "sales",
                    "production",
                    "buyer",
                    "store",
                    "observer",
                    "other",
                    "reader",
                    "alt",
                ],
                {
                    "order": [
                        "sales",
                        "production",
                        "buyer",
                        "store",
                        "observer",
                        "other",
                        "reader",
                        "alt",
                    ],
                    "inputs": ["production", "buyer", "store", "alt", "sales"],
                },
                [
                    (
                        "desk",
                        "order",
                        ["sales", "production", "buyer", "store", "observer", "reader"],
                    ),
                    ("sell", "order", ["sales", "production", "other", "reader"]),
                    ("build", "order", ["production", "buyer"]),
                    ("stock", "order", ["store", "production"]),
                    ("review", "order", ["sales"]),
                    (
                        "source",
                        "inputs",
                        ["production", "buyer", "store", "alt", "sales"],
                    ),
                ],
            )
        )
        self.target = self.a.create("sales", "order", "Order-7", self.nonce())["doc"]
        for person in ("production", "buyer", "store", "observer", "other", "reader"):
            for right in ["read"] + ([] if person == "reader" else ["edit"]):
                self.a.rule(
                    "sales", self.target, "p:" + person, right, True, None, self.nonce()
                )
        self.inputs = {}
        for slot, actor, topic, value in [
            ("promise", "sales", "ship.promised", "2032-02-28"),
            ("ready", "production", "ship.earliest", "2032-03-01"),
            ("start", "production", "production.need_by", "2032-02-10"),
            ("eta", "buyer", "purchase.expected_on", "2032-02-11"),
            ("request", "production", "stock.request", amount("20.000001")),
            ("free", "store", "stock.available", amount("17", review_required=False)),
            ("quality", "alt", "quality.level", "NO-EXPOSURE"),
        ]:
            doc = self.a.create(actor, "inputs", "private " + slot, self.nonce())["doc"]
            self.inputs[slot] = dict(
                slot=slot,
                actor=actor,
                source=doc,
                topic=topic,
                team="source",
                version=self.issue(actor, doc),
                expected=0,
                event=0,
            )
            self.confirm(slot, value)
        self.config = dict(
            doc=self.target,
            purpose="supply-order",
            reviewers="review",
            recipients="desk",
            inputs=[
                {k: r[k] for k in ("slot", "source", "topic", "team")}
                for r in self.inputs.values()
            ],
            entities={"order": "front", "inputs": "ops"},
            nonce="configure",
            reusable=True,
        )
        self.rules = [DISPATCH, MATERIAL, STOCK]

    def issue(self, actor, doc, parent=None, basis=None):
        n = self.nonce()
        v = self.a.draft(
            actor, doc, io.BytesIO(b"source content"), parent, "manual", n
        )["draft"]
        self.a.review(actor, doc, v, n, basis=basis)
        return self.a.publish(actor, doc, v, parent, n)["version"]

    def confirm(self, slot, value):
        r = self.inputs[slot]
        r["event"] = self.a.set_field(
            r["actor"],
            r["source"],
            r["topic"],
            r["version"],
            value,
            r["event"],
            self.nonce(),
        )["event"]

    def release(self, slot, active=True, ttl=120):
        r = self.inputs[slot]
        r["expected"] = self.a.attest(
            r["actor"],
            self.target,
            slot,
            r["source"],
            r["version"] if active else None,
            r["event"] if active else None,
            r["expected"],
            active,
            self.now[0] + ttl if active else None,
            self.nonce(),
        )["decision"]

    def arm(self, *slots):
        self.a.configure_release("local-operator", **self.config, checks=self.rules)
        for k in slots:
            self.release(k)

    def details(self, user="production"):
        return {r["id"]: r for r in self.a.basis(user, self.target)["checks"]}

    def alerts(self, user="production"):
        return {
            r["comparison"]: r["action"]
            for r in self.a.briefing(user)["items"]
            if "comparison" in r
        }

    def test_partial_evidence_early_alert_and_live_owner_only(self):
        self.arm("ready")
        self.assertEqual(self.details()["ship"]["state"], "waiting")
        self.assertEqual(self.alerts(), {})
        self.release("promise")
        self.assertIsNone(self.a.basis("production", self.target)["basis"])
        self.assertEqual(self.details()["ship"]["days_late"], 2)
        for who in ("sales", "production"):
            self.assertEqual(self.alerts(who), {"ship": "coordinate"})
            items = self.a.handover(who)["items"]
            (signal,) = [x for x in items if "comparison" in x]
            self.assertEqual(set(signal), {"doc", "purpose", "action", "comparison"})
            self.assertTrue(any(x["action"] == "await_inputs" for x in items))
            peer = self.inputs["promise" if who == "production" else "ready"]
            self.assertRaises(Rejected, self.a.read, who, peer["source"])
            view = self.a.briefing(who)
            for private in (
                "2032-",
                "NO-EXPOSURE",
                peer["source"],
                peer["version"],
                "days_late",
            ):
                self.assertNotIn(private, encode(view))
            self.assertNotIn("ship", encode(ranking_input(view)))
        for who in ("store", "buyer", "observer", "alt", "other", "reader", "p0"):
            self.assertEqual(self.alerts(who), {})
        for who in ("alt", "other", "reader", "p0"):
            self.assertRaises(Rejected, self.a.basis, who, self.target)
        self.assertNotIn("checks", self.a.basis("observer", self.target))

    def test_no_text_for_missing_peer_or_unrelated_slots(self):
        self.arm("promise", "free", "quality")
        with patch.object(
            self.a, "_confirmed_value", wraps=self.a._confirmed_value
        ) as read:
            self.a.briefing("production")
            self.assertEqual(read.call_count, 0)
            self.release("ready")
            self.a.handover("production")
            self.assertCountEqual(
                [c.args[0] for c in read.call_args_list],
                [self.inputs[s]["event"] for s in ("promise", "ready")],
            )
            read.reset_mock()
            self.a.briefing("observer")
            self.assertFalse(read.called)

    def selector(self, who="production", check="ship"):
        (task,) = (
            t for t in self.a.briefing(who)["items"] if t.get("comparison") == check
        )
        return {k: task[k] for k in ("doc", "comparison", "ref")}

    def test_expand_only_one_authorized_pair_without_other_input_text(self):
        self.arm(*self.inputs)
        selector = self.selector()
        before = self.a.checkpoint()
        with patch.object(
            self.a, "_confirmed_value", wraps=self.a._confirmed_value
        ) as read:
            status, data = self.call("comparison.get", selector, "production")
        self.assertEqual(status, 200)
        self.assertEqual(
            data,
            dict(
                id="ship",
                kind="dispatch",
                need="promise",
                supply="ready",
                state="conflict",
                days_late=2,
                values=dict(promise="2032-02-28", ready="2032-03-01"),
            ),
        )
        self.assertCountEqual(
            [c.args[0] for c in read.call_args_list],
            [self.inputs[s]["event"] for s in ("promise", "ready")],
        )
        self.assertEqual(self.a.checkpoint(), before)
        for who in ("other", "buyer", "reader", "store", "observer", "p0"):
            self.assertEqual(self.call("comparison.get", selector, who)[0], 404)
        # Sales can see a warning of their own but cannot use production's ref.
        self.assertEqual(self.call("comparison.get", selector, "sales")[0], 409)
        self.assertEqual(
            self.call(
                "comparison.get", dict(selector, comparison="parts"), "production"
            )[0],
            409,
        )
        self.assertEqual(
            self.call("comparison.get", dict(selector, ref="x"), "production")[0], 400
        )
        self.assertEqual(
            self.call("comparison.get", dict(selector, actor="sales"), "production")[0],
            400,
        )

    def test_expansion_reference_scoped_to_personal_mark_pair_and_grant(self):
        self.arm(*self.inputs)

        def read(selector):
            return self.call("comparison.get", selector, "production")[0]

        selector = self.selector()
        self.release("eta", False)
        self.assertEqual(read(selector), 200)
        self.release("ready", False)
        self.assertEqual(read(selector), 409)
        self.release("ready")
        self.assertEqual(read(selector), 409)
        fresh = self.selector()
        self.assertNotEqual(selector, fresh)
        self.assertEqual(read(fresh), 200)
        view = self.a.briefing("production")
        self.a.mark_briefing("production", view["revision"], self.nonce())
        self.assertEqual(read(fresh), 409)
        fresh = self.selector()
        for active, expected in [(False, 404), (True, 409)]:
            self.a.rule(
                "sales", self.target, "p:production", "edit", active, None, self.nonce()
            )
            self.assertEqual(read(fresh), expected)
        self.assertEqual(read(self.selector()), 200)

    def test_text_that_failed_checks_does_not_reach_warning_details(self):
        self.arm("promise", "ready")
        self.confirm("ready", "invalid, check sensitive notes")
        self.release("ready")
        status, result = self.call("comparison.get", self.selector(), "production")
        self.assertEqual(status, 200)
        self.assertEqual(
            result,
            dict(
                id="ship",
                kind="dispatch",
                need="promise",
                supply="ready",
                state="unverified",
                reason="invalid_format",
            ),
        )

    def test_release_expiry_or_withdrawal_before_http_delivery(self):
        self.arm("promise", "ready")
        for which in ("withdraw", "expire"):
            with self.subTest(which):
                self.release("ready", ttl=2)
                selector = self.selector()

                def change(_):
                    self.server.before_chunk = None
                    if which == "withdraw":
                        self.release("ready", False)
                    else:
                        self.now[0] += 2

                self.server.before_chunk = change
                with self.assertRaises(http.client.IncompleteRead) as error:
                    self.call("comparison.get", selector, "production")
                self.assertEqual(error.exception.partial, b"")
                self.assertEqual(
                    self.call("comparison.get", selector, "production")[0], 409
                )

    def test_incomplete_pair_does_not_verify_unrelated_source_bytes(self):
        self.arm("promise", "quality")
        checked = []
        released = self.a._released

        def track(rule, decision, field, *, verify=False):
            if verify:
                checked.append(rule["slot"])
            return released(rule, decision, field, verify=verify)

        with patch.object(self.a, "_released", side_effect=track):
            self.alerts()
            self.assertEqual(checked, [])
            self.release("ready")
            checked.clear()
            self.alerts()
            self.assertCountEqual(checked, ["promise", "ready"])

    def test_three_signals_only_for_routed_coordinators(self):
        self.arm(*self.inputs)
        self.assertEqual(self.details()["availability"]["shortfall"], "3.000001")
        self.assertEqual(self.details()["parts"]["days_late"], 1)
        for who, checks in dict(
            production={"ship", "parts", "availability"},
            buyer={"parts"},
            sales={"ship"},
            store={"availability"},
            observer=set(),
        ).items():
            self.assertEqual(set(self.alerts(who)), checks)
        self.assertTrue(self.a.basis("sales", self.target)["basis"])
        for actor in ("production", "sales"):
            code, v = self.call("basis.get", dict(doc=self.target), actor)
            self.assertEqual(code, 200)
            self.assertEqual(v, self.a.basis(actor, self.target))
        self.assertEqual(
            self.call("basis.get", dict(doc=self.target, team="build"), "sales")[0], 400
        )
        self.assertEqual(self.call("handover", dict(_snapshot=True), "sales")[0], 400)
        self.assertEqual(self.call("briefing", dict(actor="sales"), "other")[0], 400)

    def test_simultaneous_handover_change_and_own_mark(self):
        self.arm("promise", "ready", "start", "eta")
        user = "production"
        before = self.a.briefing(user)
        self.a.mark_briefing(user, before["revision"], "seen")
        same = self.a.briefing(user)

        def changes(view):
            return {
                r["comparison"]: r["change"] for r in view["items"] if "comparison" in r
            }

        self.assertEqual(changes(same), {"ship": "ongoing", "parts": "ongoing"})
        self.confirm("ready", "2032-03-02")
        self.release("ready")
        self.assertEqual(
            changes(self.a.briefing(user)), {"ship": "changed", "parts": "ongoing"}
        )
        self.assertRaises(Rejected, self.a.mark_briefing, user, same["revision"], "bad")
        self.confirm("ready", "2032-02-28")
        self.release("ready")
        self.assertEqual(self.details()["ship"]["state"], "aligned")
        self.assertEqual(changes(self.a.briefing(user)), {"parts": "ongoing"})

    def test_scoped_record_ignores_note_change_but_never_revives_old_slot(self):
        slot = self.inputs["ready"]
        source = slot["source"]
        topic = slot["topic"]
        policy = dict(id="SO7", watch=[topic], ignore=["note"])
        for rule in self.config["inputs"]:
            if rule["source"] == source:
                rule["record"] = policy

        def publish(day, note):
            body = encode(
                dict(
                    format="prytaneia.record.v1",
                    id="SO7",
                    fields={topic: day, "note": note},
                )
            )
            parent = slot["version"]
            v = self.a.draft(
                "production",
                source,
                io.BytesIO(body.encode()),
                parent,
                "manual",
                self.nonce(),
            )["draft"]
            self.a.review("production", source, v, self.nonce())
            slot["version"] = self.a.publish(
                "production", source, v, parent, self.nonce()
            )["version"]

        publish("2032-03-01", "private-1")
        slot["event"] = 0
        self.confirm("ready", "2032-03-01")
        self.arm("promise")
        proof = self.a.inspect_basis("production", self.target, "ready")
        self.a.attest(
            "production",
            doc=self.target,
            slot="ready",
            source=source,
            version=slot["version"],
            event=slot["event"],
            expected=0,
            active=True,
            expires=self.now[0] + 300,
            nonce=self.nonce(),
            anchor=proof["anchor"],
        )
        marker = self.a.briefing("sales")["revision"]
        self.a.mark_briefing("sales", marker, self.nonce())
        selector = self.selector("sales")
        initial = self.a.briefing("sales")
        publish("2032-03-01", "private-2")
        self.assertEqual(self.a.briefing("sales"), initial)
        status, pair = self.call("comparison.get", selector, "sales")
        self.assertEqual(status, 200)
        self.assertEqual(pair["days_late"], 2)
        self.assertNotIn("private", encode(pair))
        with patch.object(self.a, "_record_object", return_value=None):
            self.assertEqual(self.alerts("sales"), {})
            self.assertEqual(self.call("comparison.get", selector, "sales")[0], 409)
        for value in ("2032-03-02", "2032-03-01"):
            publish(value, "private-3")
            self.assertEqual(self.alerts("sales"), {})
            self.assertEqual(self.call("comparison.get", selector, "sales")[0], 409)
            self.assertEqual(self.details("sales")["ship"]["state"], "waiting")

    def test_expiry_replacement_and_withdrawal_never_fall_back(self):
        self.arm("promise")
        self.release("ready", ttl=3)
        self.assertEqual(self.alerts("sales"), {"ship": "coordinate"})
        self.now[0] += 3
        self.assertEqual(self.details()["ship"]["state"], "waiting")
        self.release("ready")
        self.release("ready", False)
        self.assertEqual(self.alerts("sales"), {})
        self.release("ready")
        self.confirm("ready", None)
        self.assertEqual(self.alerts("sales"), {})
        self.confirm("ready", "2032-03-03")
        self.release("ready")
        self.assertIn("ship", self.alerts())
        r = self.inputs["ready"]
        r["version"] = self.issue(r["actor"], r["source"], r["version"])
        self.assertNotIn("ship", self.alerts())
        self.assertEqual(self.details()["ship"]["state"], "waiting")

    def test_loss_of_release_or_target_authority_and_fresh_grant(self):
        self.arm("promise", "ready")
        r = self.inputs["ready"]
        for active in (False, True):
            self.a.rule(
                "production", r["source"], "p:alt", "read", active, None, self.nonce()
            )
            self.assertFalse(self.alerts("sales"))
        self.release("ready")
        self.assertIn("ship", self.alerts())
        self.a.rule(
            "sales", self.target, "p:production", "edit", False, None, self.nonce()
        )
        self.assertFalse(self.alerts())
        self.assertEqual(self.alerts("sales"), {"ship": "coordinate"})
        self.assertRaises(Rejected, self.a.basis, "production", self.target)

    def test_signal_and_original_workflow_priorities_coexist(self):
        self.arm(*self.inputs)
        previous = self.a.basis("sales", self.target)["basis"]
        issued = self.issue("sales", self.target, basis=previous)
        self.assertEqual(self.a.version("sales", self.target)["id"], issued)
        self.assertIn("ship", self.alerts("sales"))
        self.confirm("ready", "2032-03-02")
        self.release("ready")
        actions = [row["action"] for row in self.a.briefing("sales")["items"]]
        self.assertIn("coordinate", actions)
        self.assertIn("recheck", actions)
        self.assertEqual(self.a.version("sales", self.target)["id"], issued)
        self.assertFalse(self.a.one("SELECT 1 FROM proposals"))

    def test_template_copies_policy_only_and_plan_nonce_is_bound(self):
        self.arm("ready", "promise")
        self.a.configure_release(
            "local-operator", **self.config, checks=self.rules[::-1]
        )
        self.assertRaises(
            Rejected,
            self.a.configure_release,
            "local-operator",
            **self.config,
            checks=self.rules[:1],
        )
        fresh = self.a.open_release("sales", self.target, "new", "open")["doc"]
        self.assertRaises(Rejected, self.a.basis, "production", fresh)
        for right in ("read", "edit"):
            self.a.rule("sales", fresh, "p:production", right, True, None, self.nonce())
        basis = self.a.basis("production", fresh)
        self.assertEqual(len(basis["checks"]), 3)
        self.assertTrue(all(c["state"] == "waiting" for c in basis["checks"]))
        self.assertIsNone(basis["basis"])
        self.assertEqual(self.alerts("sales"), {"ship": "coordinate"})

    def test_offline_cli_installs_live_checks_once_and_restart_preserves_mark(self):
        path = self.root.parent / "plan.json"
        self.a.stop()
        self.app = None

        def install(checks):
            path.write_text(encode(dict(self.config, checks=checks)))
            return subprocess.run(
                [
                    sys.executable,
                    "-SB",
                    str(Path(__file__).resolve().with_name("office_web.py")),
                    "configure-release",
                    "--data",
                    str(self.root),
                    "--plan",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )

        for bad in (None, [], [dict(DISPATCH, team="unrelated")]):
            self.assertNotEqual(install(bad).returncode, 0)
        result = install(self.rules)
        self.assertEqual(result.returncode, 0, result.stderr)
        repeated = install(self.rules[::-1])
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(result.stdout, repeated.stdout)
        self.assertNotEqual(install([DISPATCH]).returncode, 0)
        self.app = self.a = self.server.app = self.make()
        self.release("promise")
        self.release("ready")
        self.a.mark_briefing(
            "sales", self.a.briefing("sales")["revision"], self.nonce()
        )
        selector = self.selector("sales")
        saved = self.a.briefing("sales")
        self.a.stop()
        self.app = None
        self.app = self.a = self.server.app = self.make()
        self.assertEqual(self.a.briefing("sales"), saved)
        status, result = self.call("comparison.get", selector, "sales")
        self.assertEqual(status, 200)
        self.assertEqual(result["days_late"], 2)
        self.assertEqual(self.a.one("SELECT count(*) FROM release_plans")[0], 1)

    def test_policy_rejects_unknown_grants_kinds_slots_and_duplicate_checks(self):
        for bad in (
            [],
            "x",
            [1],
            [MATERIAL] * 9,
            [MATERIAL, MATERIAL],
            [dict(MATERIAL, id="same"), dict(DISPATCH, id="same")],
            [dict(MATERIAL, id="z"), MATERIAL],
            [dict(MATERIAL, team="source")],
            [dict(MATERIAL, kind="execute")],
            [dict(MATERIAL, supply="missing")],
            [dict(MATERIAL, need="eta", supply="start")],
            [dict(DISPATCH, expected="earlier")],
            [dict(STOCK, unit="")],
            [dict(STOCK, sku=None)],
        ):
            with self.subTest(spec=bad):
                self.assertRaises(
                    Rejected,
                    self.a.configure_release,
                    "local-operator",
                    **self.config,
                    checks=bad,
                )
        self.assertRaises(
            Rejected,
            self.a.configure_release,
            "sales",
            **self.config,
            checks=self.rules,
        )
        self.assertFalse(self.a._plan(self.target))
        self.a.configure_release("local-operator", **self.config)
        self.release("promise")
        self.release("ready")
        self.assertNotIn("checks", self.a.basis("sales", self.target))
        self.assertEqual(self.alerts(), {})

    def test_unknown_stock_cannot_mean_shortfall_or_sufficient(self):
        self.arm("request", "free")
        for body in (
            amount("0", review_required=True),
            amount("0", review_required=False, unit="kg"),
            amount("20", review_required=False, sku="different"),
            amount(0, review_required=False),
            amount("1e3", review_required=False),
            amount("-1", review_required=False),
            amount("0", review_required=0),
            amount("7"),
            '["1"]',
            "{",
            '{"sku":"M7","unit":"pcs","quantity":"0","quantity":"30","review_required":false}',
            "[" * 999 + "0" + "]" * 999,
        ):
            with self.subTest(sample=body[:64]):
                self.confirm("free", body)
                self.release("free")
                self.assertEqual(self.details()["availability"]["state"], "unverified")
                self.assertEqual(self.alerts("store"), {"availability": "check_inputs"})
        self.confirm("free", amount("0", review_required=False))
        self.release("free")
        self.assertEqual(self.details()["availability"]["shortfall"], "20.000001")
        self.confirm("free", amount("20.000001", review_required=False))
        self.release("free")
        self.assertEqual(self.details()["availability"]["state"], "aligned")
        self.assertEqual(self.alerts("store"), {})

    def test_strict_calendars_decimal_precision_and_zero_demand(self):
        for value in (
            "20320302",
            "2032-W16-2",
            "2031-02-29",
            "2032-03-01T00:00",
            " 2032-03-02",
        ):
            self.assertEqual(
                compare([DISPATCH], {"ready": value, "promise": "2032-02-28"})[0][
                    "state"
                ],
                "unverified",
            )
        with localcontext() as ctx:
            ctx.prec = 3
            self.assertEqual(
                compare(
                    [STOCK],
                    {
                        "request": amount("999999999999999.999999"),
                        "free": amount("999999999999999.999998", review_required=False),
                    },
                )[0]["shortfall"],
                "0.000001",
            )
        self.assertEqual(
            compare(
                [STOCK],
                {"request": amount("0"), "free": amount("1", review_required=False)},
            )[0]["state"],
            "unverified",
        )

    def test_rolled_back_decision_and_concurrent_same_expected(self):
        self.arm("promise")
        r = self.inputs["ready"]

        def confirm(v):
            return self.a.attest(
                r["actor"],
                self.target,
                "ready",
                r["source"],
                r["version"],
                r["event"],
                0,
                True,
                self.now[0] + 100,
                v,
            )

        def stop(point):
            if point == "before_commit":
                raise RuntimeError("simulated failure")

        self.a.fault = stop
        self.assertRaises(RuntimeError, confirm, "die")
        self.a.fault = lambda _: None
        self.assertFalse(self.alerts("sales"))
        gate = threading.Barrier(2)

        def race(n):
            gate.wait(3)
            try:
                return bool(confirm(n))
            except Rejected as exc:
                self.assertEqual(exc.status, 409)
                return False

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(
                list(pool.map(race, ["cas-a", "cas-b"])), [True, False]
            )
        self.assertEqual(self.alerts("sales"), {"ship": "coordinate"})

    def test_long_poll_reacts_to_other_role_not_to_unrelated_order(self):
        self.arm("promise")
        first = self.a.briefing("production")
        gate = threading.Event()
        wait = self.a.cv.wait

        def barrier(timeout):
            gate.set()
            return wait(timeout)

        with patch.object(self.a.cv, "wait", barrier), ThreadPoolExecutor(1) as pool:
            job = pool.submit(
                self.call,
                "briefing",
                {"since": first["revision"], "wait_ms": 2500},
                "production",
            )
            self.assertTrue(gate.wait(1))
            self.a.workspace_put("p1", "private", b"x", 30, "else")
            self.release("ready")
            code, result = job.result(3)
        self.assertEqual(code, 200)
        self.assertTrue(any(r.get("comparison") == "ship" for r in result["items"]))
