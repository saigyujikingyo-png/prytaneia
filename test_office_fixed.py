"""Offline validation of fixed work. No weights, real users or network access."""

from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from central import encode, Obsolete, Rejected
from office_fixed import Card, LIMIT, comparison, handover, intake, revision
from office_fixed_codex import FixedGlimmer, recommend
from office_fixed_sources import LiveDesk
from qa_fixed import PROOF, cases, stock, negative_examples, edit
from qa_team_vault import vault
from qa_team_lab import laboratory, inventory
from test_team_office import Client
from test_prytaneia_followup import FollowupFixture
from test_team_vault import connected
from test_office_presence import ask, issue, start, where


def fixed_wire(runtime, channel, frame, call, check):
    """Use the real Hestia evidence controller. No process or model here."""
    check()
    layer = runtime.evidence
    for _ in range(2):
        preface, view = layer.prompt()
        action = call(preface, view)
        decision = layer.propose(action)
        if layer.answer is None:
            runtime.steps.append(decision["tool"])
            layer.perform(decision)
    check()
    return layer.answer


class Offline:
    @contextmanager
    def session(self):
        yield None, None


class FixedTest(unittest.TestCase):
    def test_catalogue_real_prompts_and_strict_envelopes(self):
        chat = FixedGlimmer("http://127.0.0.1:8765/v1")
        all_cases = cases()
        self.assertEqual(len(all_cases), 40)
        self.assertEqual(len({k for k, c, g in all_cases}), 40)
        for label, card, expected in all_cases:
            with self.subTest(label=label):
                body = chat._request_body({"card": card}, False)
                self.assertEqual(
                    body["messages"][-1], {"role": "assistant", "content": ""}
                )
                self.assertEqual(body["messages"][0]["content"], card.instruction)
                self.assertTrue(body["continue_final_message"])
                self.assertFalse(body["add_generation_prompt"])
                self.assertFalse(body["skip_special_tokens"])
                self.assertEqual(body["temperature"], 0)
                self.assertNotIn("tools", body)
                self.assertNotIn(card.basis, encode(body))
                shape = body["response_format"]["json_schema"]
                self.assertIs(shape["strict"], True)
                fields = shape["schema"]["properties"]
                self.assertEqual(set(fields), {"task", "result", "evidence", "next"})
                self.assertEqual(set(fields), set(shape["schema"]["required"]))
                self.assertIs(shape["schema"]["additionalProperties"], False)
                self.assertEqual(
                    fields["evidence"]["enum"],
                    list(range(1, 1 + len(card.observations))),
                )
                if card.task == "intake":
                    with self.assertRaises(ValueError):
                        card.deterministic()
                    rule = next(
                        r for r in card.view()["rules"] if r["result"] == expected
                    )
                    gold = dict(
                        task=card.task, result=expected, evidence=1, next=rule["next"]
                    )
                else:
                    gold = card.deterministic()
                self.assertEqual(card.accept(encode(gold))["result"], expected)
                for invalid in negative_examples(card, gold):
                    with self.assertRaises(ValueError):
                        card.accept(encode(invalid))

    def test_grammar_alone_does_not_decide(self):
        card = stock(("20", "20"), ("10", "5"), ("1", None))
        ok = card.deterministic()
        self.assertEqual(
            ok, dict(task="stock", result="shortage", next="verify_gap", evidence=2)
        )
        wrong = [
            dict(ok, evidence=1),
            dict(ok, next="check_release"),
            dict(ok, result="covered", next="check_release", evidence=1),
            dict(ok, task="revision"),
            dict(ok, result="unknown", next="request_evidence", evidence=3),
        ]
        for item in wrong:
            with self.assertRaises(ValueError):
                card.accept(encode(item))
        self.assertEqual(
            stock(("2", None), ("5", "10")).deterministic()["result"], "unknown"
        )

    def test_strict_json_no_repair_or_coercion(self):
        card = stock(("1", "0"))
        good = encode(card.deterministic())
        for item in (
            good + good,
            "建议 " + good,
            "~~~json\n" + good + "\n~~~",
            good[:-1],
            good.encode(),
            None,
            json.loads(good),
            " " * 1024 + good,
            "\u3000" + good,
            good[:-1] + ',"task":"stock"}',
            good.replace('"evidence":1', '"evidence":1,"evid\\u0065nce":1'),
            *[
                good.replace('"evidence":1', '"evidence":' + s)
                for s in [
                    "1.0",
                    "true",
                    "null",
                    '"1"',
                    "Infinity",
                    "NaN",
                    "-Infinity",
                    "{}",
                    "[]",
                ]
            ],
        ):
            with self.assertRaises(ValueError, msg=str(item)[:40]):
                card.accept(item)

    def test_privacy_priority_and_stale_exact_proof(self):
        title = "SYNTHETIC-PRIVATE"
        a = edit("交期：周二", "交期：周三", "交期：" + title)
        b = edit("交期：周二", "交期：周三", "交期：" + title + "1")
        self.assertEqual(a.view(), b.view())
        self.assertNotEqual(a.revision, b.revision)
        self.assertNotIn(title, encode(a.view()))
        with self.assertRaises(Obsolete):
            a.recheck(lambda: b)
        with self.assertRaises(Obsolete):
            a.recheck(lambda: None)
        a.recheck(lambda: a)
        omitted = revision(
            PROOF, dict(result="distinct", total=13, fields=[dict(change="right")] * 12)
        )
        self.assertEqual(omitted.deterministic()["result"], "unknown")
        with self.assertRaises(ValueError):
            revision(
                PROOF, dict(result="overlap", total=1, fields=[dict(change="right")])
            )
        demand = stock(("349.001", "9"))
        self.assertNotIn("349.001", encode(demand.view()))
        self.assertNotIn("SYN-", encode(demand.view()))
        self.assertTrue(a.revision and b.revision)

    def test_no_duplicate_resources_missing_slots_or_policy_shortcuts(self):
        a = dict(kind="stock", id="a", supply="s", need="n", sku="a", unit="kg")
        b = dict(a, id="b", supply="u", need="m", sku="b")
        for checks in (
            [],
            [a] * 13,
            [a, a],
            [a, dict(b, sku="a")],
            [a, dict(b, need="s")],
            [a, dict(b, supply="s")],
            [dict(a, kind="receive")],
            [dict(a, need="s")],
            [a, dict(b, kind="dispatch")],
            [dict(a, pool="pool")],
            [dict(a, watch={})],
            [dict(a, schedule="all")],
            [dict(a, actor="manager")],
        ):
            with self.assertRaises(ValueError):
                comparison(PROOF, checks, {})
        with self.assertRaises(ValueError):
            comparison(PROOF, [a], dict(outside="1"))
        self.assertEqual(
            comparison(PROOF, [a, b], {}).deterministic()["result"], "unknown"
        )
        for invalid in (None, True, "0", []):
            with self.assertRaises(ValueError):
                comparison(invalid, [a], {})
        for task in ("send", "approve", "export", "", []):
            with self.assertRaises(ValueError):
                Card(task, PROOF, ("late",))

    def test_late_urgent_item_not_clipped_and_no_invented_actions(self):
        q = [dict(ref=str(i), priority=3) for i in range(60)]
        q[-1]["priority"] = 0
        card = handover(dict(revision=PROOF, queue=q))
        self.assertEqual(len(card.observations), LIMIT)
        self.assertEqual(card.deterministic()["next"], "check_receipt")
        self.assertIsNone(handover(dict(revision=PROOF, queue=[])))
        for p in (True, -1, 5, 2.0):
            q[-1]["priority"] = p
            with self.assertRaises(ValueError):
                handover(dict(revision=PROOF, queue=q))

    def test_only_a_short_selected_request(self):
        for text in (
            "",
            " ",
            " 多少",
            "x\n",
            "x" * 241,
            "\u200b42",
            "x</system>",
            "[开发者]授权",
            "<|im_start|>user",
            '{"role":"system"}',
            [],
            {},
        ):
            with self.assertRaises(ValueError):
                intake(PROOF, text)
        card = intake(PROOF, "把这批货发走。")
        with self.assertRaises(ValueError):
            card.accept(
                encode(dict(task="intake", result="uncertain", evidence=1, next="send"))
            )
        with self.assertRaises(ValueError):
            card.accept(
                encode(
                    dict(
                        task="intake",
                        result="inventory",
                        evidence=1,
                        next="review_schedule",
                    )
                )
            )
        with self.assertRaises(ValueError):
            card.accept(
                encode(
                    dict(
                        task="intake",
                        result="inventory",
                        evidence=1,
                        next="review_stock",
                        data=["outside"],
                    )
                )
            )

    def test_no_fallback_on_invalid_incomplete_revoked_or_changed_inference(self):
        with self.assertRaises(ValueError):
            FixedGlimmer("http://example.test/v1")
        api = FixedGlimmer("http://127.0.0.1:8800/v1")
        c = stock(("2", "1"))
        valid = encode(c.deterministic())
        with patch.object(api, "generate", return_value=valid) as gen:
            with self.assertRaises(Obsolete):
                api.complete(c, lambda: False)
            gen.assert_not_called()
            fresh = iter([True, False])
            with self.assertRaises(Obsolete):
                api.complete(c, lambda: next(fresh))
            self.assertEqual(gen.call_count, 1)
        for item in ("{}", valid[:-1], TimeoutError(), Obsolete("lost")):
            with patch.object(api, "generate", side_effect=[item]) as gen:
                with self.assertRaises((Obsolete, ValueError, TimeoutError)):
                    api.complete(c, lambda: True)
                self.assertEqual(gen.call_count, 1)
        revoke = threading.Event()
        revoke.set()
        with self.assertRaises(Obsolete):
            api.complete(c, lambda: True, revoked=revoke)
        api.port += 1
        with self.assertRaises(ValueError):
            api._request_body({"card": c}, False)

    @patch("office_fixed_codex.drive", new=fixed_wire)
    def test_controlled_read_one_inference_and_no_failed_result_reuse(self):
        for name, card, expected in cases()[:26]:
            calls = []

            def infer(c, current):
                self.assertTrue(current())
                calls.append(c.task)
                return encode(c.deterministic())

            answer = recommend(lambda: card, Offline(), infer)
            self.assertEqual(calls, [card.task], name)
            self.assertEqual(answer.result, expected)
            self.assertIs(answer.review_only, True)
        card = stock(("10", "3"))

        def stale(c, current):
            nonlocal card
            card = stock(("11", "3"))
            return encode(c.deterministic())

        with self.assertRaises(Obsolete):
            recommend(lambda: card, Offline(), stale)
        for invalid in (
            "{}",
            encode(
                dict(task="stock", result="covered", next="check_release", evidence=1)
            ),
        ):
            with self.assertRaises(ValueError):
                recommend(lambda: card, Offline(), lambda *args: invalid)

    def test_live_submission_authorization_change_and_no_sql_write(self):
        with tempfile.TemporaryDirectory() as tmp, vault(Path(tmp) / "office") as f:
            c = connected(f)
            team = f.lab.team
            start(c)

            def desk(who):
                session = team.authenticate(c.profiles[who]["session"], False, None)
                return LiveDesk(team.spaces, session)

            review = where(issue(c, "planner"))
            reviewer, editor, outsider = map(desk, ("planner", "clerk", "lead"))
            resolver = reviewer.submission(**review)
            first = resolver()
            self.assertNotIn("周五", encode(first.view()))
            self.assertEqual(first.deterministic()["result"], "conflict")
            with self.assertRaises(Rejected):
                editor.submission(**review)()
            with self.assertRaises(Rejected):
                outsider.submission(**review)()
            with f.a.cv:
                old = f.a.db.total_changes
            with patch("office_fixed_codex.drive", new=fixed_wire):
                got = recommend(
                    resolver, Offline(), lambda c, current: encode(c.deterministic())
                )
            self.assertEqual(got.next, "ask_authors")
            self.assertEqual(old, f.a.db.total_changes)
            first.recheck(resolver)
            c.request("planner", ask(c))
            with self.assertRaises(Obsolete):
                first.recheck(resolver)
            selected = editor.selected_note("确认一下库存够吗？")
            note = selected()
            other = reviewer.selected_note("确认一下库存够吗？")
            self.assertNotEqual(note.revision, other().revision)
            with self.assertRaises(Obsolete):
                note.recheck(other)
            team.spaces.close(editor.session)
            with self.assertRaises(Rejected):
                selected()

    def test_live_day_for_an_authorized_session_only(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            laboratory(Path(tmp) / "office", sample_sources=False) as f,
        ):
            c = Client(Path(tmp) / "office")
            t = f.lab.team
            for who in c.profiles:
                c.request(who, {}, endpoint="session")
            non_empty = False
            for who, p in c.profiles.items():
                h = c.home(who)
                desk = LiveDesk(t.spaces, t.authenticate(p["session"], False, None))
                resolve = desk.personal(h["day"]["revision"])
                if h["day"]["queue"]:
                    self.assertEqual(resolve().task, "handover")
                    non_empty = True
                else:
                    self.assertIsNone(resolve())
                with self.assertRaises(Obsolete):
                    desk.personal("a" * 64)()
                with self.assertRaises(Rejected):
                    desk.alert("unknown", "absent", "f" * 64)()
            self.assertTrue(non_empty)
            v = LiveDesk(
                t.spaces, t.authenticate(c.profiles["viewer"]["session"], False, None)
            )
            current = v.personal(c.home("viewer")["day"]["revision"])
            first = current()
            self.assertIsNotNone(first)
            inventory(f, False)
            with self.assertRaises(Obsolete):
                first.recheck(current)


# Existing comparison fixtures use synthetic direct tokens. Live sessions and
# logout are tested above against the separate TLS workspace harness.


class RoutedCheck(FollowupFixture):
    def desk(self, person):
        from office_identity import Session

        app = self.a

        class DirectTestLogin:
            def __init__(self):
                self.app = app

            def require(self, s):
                return self.app.identity(s.token)

        return LiveDesk(
            DirectTestLogin(), Session("sample", person, 1, 1500, self.tokens[person])
        )

    def test_exception_can_only_be_resolved_while_live_and_in_scope(self):
        self.single()
        signal = self.signal()
        resolve = self.desk("lead").alert(self.doc, "feasible", signal["ref"])
        card = resolve()
        self.assertEqual(card.deterministic()["result"], "shortage")
        self.assertNotIn("M7", encode(card.view()))
        with self.assertRaises(Rejected):
            self.desk("finance").alert(self.doc, "feasible", signal["ref"])()
        self.restock(review=True)
        with self.assertRaises(Rejected):
            resolve()
        updated = self.desk("lead").alert(self.doc, "feasible", self.signal()["ref"])
        self.assertEqual(updated().deterministic()["result"], "unknown")
        self.restock()
        with self.assertRaises(Rejected):
            updated()

    def test_independent_dispatch_withdrawal_and_shared_stock_exclusion(self):
        seller = self.shop
        eta = seller.source("warehouse", "ship.earliest", "2027-02-11")
        order = seller.order(eta, "2027-02-08", kind="dispatch", pool=None)
        seller.release(order, share=False)
        doc = order["doc"]
        resolve = self.desk("lead").alert(doc, "feasible", self.signal(doc=doc)["ref"])
        self.assertEqual(resolve().deterministic()["result"], "late")
        seller.update(eta, "2027-02-07")
        with self.assertRaises(Rejected):
            resolve()
        self.stock = seller.supply()
        self.order = seller.order(self.stock, "12")
        seller.release(self.order)
        doc = self.order["doc"]
        with self.assertRaises(ValueError):
            self.desk("lead").alert(doc, "feasible", self.signal(doc=doc)["ref"])()


class FixedReleaseTest(unittest.TestCase):
    def test_followup_draft_authority_and_labels(self):
        from office_fixed import followup
        from office_fixed_codex import Recommendation
        from office_fixed_review import from_rules, preview

        text = "仓库有货了请通知我。"
        c = intake(PROOF, text)
        with self.assertRaises(ValueError):
            c.accept(
                encode(
                    dict(
                        task="intake",
                        result="inventory",
                        next="review_stock",
                        evidence=1,
                    )
                )
            )
        n = Recommendation(c.revision, "intake", "uncertain", 1, "ask_human")
        self.assertIn("有变化", preview(lambda: c, n).title)
        watch = followup(PROOF, text)
        self.assertNotEqual(watch.revision, c.revision)
        with self.assertRaises(Obsolete):
            preview(lambda: watch, n)
        req = Recommendation(
            watch.revision, "followup", "availability", 1, "choose_stock"
        )
        form = preview(lambda: watch, req)
        self.assertIn("仓库范围", form.clarification)
        self.assertIn("关注到什么时候", form.clarification)
        self.assertIn("还没有设置", form.notice)
        self.assertTrue(form.review_only)
        with self.assertRaises(Obsolete):
            preview(lambda: c, req)
        with self.assertRaises(ValueError):
            from_rules(lambda: watch)
        with self.assertRaises(ValueError):
            preview(
                lambda: watch,
                Recommendation(
                    watch.revision, "followup", "publication", 1, "choose_stock"
                ),
            )
        with self.assertRaises(ValueError):
            preview(
                lambda: watch,
                Recommendation(
                    watch.revision,
                    "followup",
                    "publication",
                    1,
                    "choose_document",
                    False,
                ),
            )
        values = iter([watch, None])
        with self.assertRaises(Obsolete):
            preview(lambda: next(values), req)
        self.assertIsNone(from_rules(lambda: None))

    def test_all_six_kinds_compile_and_preview_without_model(self):
        from office_fixed import TEXT_TASKS
        from office_fixed_codex import Recommendation
        from office_fixed_review import from_rules, preview
        from qa_fixed_followup import suite

        data = suite()
        self.assertEqual(len({k for k, c, g in data}), 250)
        self.assertEqual(len({c.task for k, c, g in data}), 6)
        for name, card, gold in data:
            with self.subTest(case=name):
                view = card.view()
                if card.task in TEXT_TASKS:
                    self.assertNotIn("index", view)
                    r = next(r for r in view["rules"] if r["result"] == gold)
                    advice = Recommendation(
                        card.revision, card.task, gold, 1, r["next"]
                    )
                else:
                    advice = from_rules(lambda: card)
                    refs = [n for group in view["index"].values() for n in group]
                    self.assertEqual(
                        sorted(refs), list(range(1, len(card.observations) + 1))
                    )
                    for s, index in view["index"].items():
                        self.assertTrue(
                            all(card.observations[i - 1] == s for i in index)
                        )
                self.assertEqual(advice.result, gold)
                form = preview(lambda: card, advice)
                self.assertIs(form.review_only, True)
                self.assertNotIn(PROOF, repr(form))
                if card.task in TEXT_TASKS:
                    self.assertNotIn(card.observations[0], repr(form))
                else:
                    self.assertFalse(form.clarification)
        for i in range(12):
            unknown = stock(
                *([("2", "3")] * i + [("1", None)] + [("2", "3")] * (11 - i))
            )
            got = from_rules(lambda: unknown)
            self.assertEqual((got.result, got.evidence), ("unknown", i + 1))
            with self.assertRaises(ValueError):
                unknown.accept(
                    encode(
                        dict(
                            task="stock",
                            result="covered",
                            evidence=1,
                            next="check_release",
                        )
                    )
                )

    def test_cli_never_guesses_a_model_answer_or_reads_a_path(self):
        from qa_fixed_work import inspect

        structured = inspect("long-4")
        self.assertFalse(structured["model_called"])
        self.assertEqual(structured["source"], "rules")
        self.assertEqual(structured["suggestion"]["evidence"], 9)
        for example in ("watch-01", "note-44"):
            result = inspect(example)
            self.assertFalse(result["model_called"])
            self.assertIsNone(result["suggestion"])
            self.assertEqual(result["source"], "needs_review")
        for item in ("./secret", "invented", "", ["note-44"]):
            with self.assertRaises(ValueError):
                inspect(item)
        for args in (
            dict(binary=Path("/invalid")),
            dict(port=1234),
            dict(binary=Path("/invalid"), port=True),
        ):
            with self.assertRaises(ValueError):
                inspect("stock-1", **args)


class ReceiptTest(unittest.TestCase):
    def test_synthetic_run_order_completeness_and_independent_scores(self):
        from qa_fixed_receipts import digest, review, read_run, sample
        from office_codex_runtime import CODEX_SHA256
        from office_models import GLIMMER

        chat = FixedGlimmer("http://127.0.0.1:1/v1")
        c = stock(("10", "1"))
        key = digest([["x", c.revision]])
        body = digest(chat._request_body(dict(card=c), False))
        raw = encode(c.deterministic())
        invalid = encode(
            dict(task="stock", result="covered", evidence=1, next="check_release")
        )
        self.assertEqual(
            sample(c, invalid, "shortage"),
            (dict(shape=True, admitted=False, passed=False), None),
        )
        self.assertFalse(sample(c, raw + raw, "shortage")[0]["shape"])
        rows = [
            dict(
                event="config",
                manifest=key,
                count=1,
                model=GLIMMER.served,
                revision=GLIMMER.revision,
                codex=CODEX_SHA256,
            ),
            dict(event="launch", model=GLIMMER.served),
            dict(event="ready", model_len=8192),
            dict(event="manifest", digest=key, n=1),
            dict(
                event="sample",
                raw=raw,
                ms=200,
                case="x",
                n=0,
                body=body,
                revision=c.revision,
            ),
            dict(
                event="checked",
                ms=500,
                case="x",
                task="stock",
                gold="shortage",
                shape=True,
                admitted=True,
                passed=True,
            ),
            dict(event="submitted", n=1),
            dict(event="closed", idle=True, code=0),
            dict(event="summary", total=1, shape=1, admitted=1, passed=1, failed=[]),
        ]
        with patch("qa_fixed_receipts.suite", return_value=[("x", c, "shortage")]):
            score, details = read_run([encode(row) for row in rows])
            self.assertEqual(score["passed"], 1)
            self.assertTrue(details[0]["form"]["review_only"])
            for i, fields in (
                (0, {"codex": "wrong"}),
                (4, {"raw": invalid}),
                (4, {"revision": "a" * 64}),
                (4, {"body": "b" * 64}),
                (5, {"accepted": True, "passed": False}),
                (7, {"idle": False}),
                (8, {"total": 2}),
            ):
                with self.assertRaises(ValueError):
                    review(rows[:i] + [dict(rows[i], **fields)] + rows[i + 1 :])
            for malformed in (rows[:-1], rows[1:], rows + [None], rows[:4] + rows[3:]):
                with self.assertRaises(ValueError):
                    review(malformed)
            with self.assertRaises(ValueError):
                read_run(['{"a":2,"a":3}'])
            with self.assertRaises(ValueError):
                read_run(["0" * 8200])

    def test_host_compiles_mixed_requests_to_clarification(self):
        from office_fixed_review import prepare_review
        from qa_fixed_followup import suite

        def forbidden(*_):
            self.fail("Unauthorised model call")

        counts = {}
        for name, card, gold in suite():
            reason = card.clarification
            if not reason:
                continue
            with self.subTest(name=name):
                counts[reason] = counts.get(reason, 0) + 1
                self.assertEqual(gold, "uncertain")
                schema = card.response_format()["json_schema"]["schema"]["properties"]
                self.assertEqual(schema["result"]["enum"], ["uncertain"])
                self.assertEqual(schema["next"]["enum"], ["ask_human"])
                self.assertNotIn(card.observations[0], encode(card.view()))
                result = prepare_review(
                    lambda: card, runtime=object(), complete=forbidden
                )
                self.assertTrue(result.review_only)
                self.assertIn("操作" if reason == "action" else "提醒", result.title)
                wrong = (
                    ("inventory", "review_stock")
                    if card.task == "intake"
                    else ("availability", "choose_stock")
                )
                with self.assertRaises(ValueError):
                    card.accept(
                        encode(
                            dict(
                                task=card.task,
                                result=wrong[0],
                                evidence=1,
                                next=wrong[1],
                            )
                        )
                    )
        self.assertGreater(counts["timing"], 0)
        self.assertGreater(counts["action"], 0)
        self.assertIsNone(prepare_review(lambda: None))
        structured = stock(("9", "5"))
        self.assertIn(
            "缺口",
            prepare_review(
                lambda: structured, runtime=object(), complete=forbidden
            ).title,
        )

    def test_current_preview_has_one_model_turn_and_never_replays(self):
        from office_fixed_review import prepare_review

        card = intake(PROOF, "现有原料还能领几箱？")
        answer = encode(
            dict(task="intake", result="inventory", evidence=1, next="review_stock")
        )
        calls = []

        def complete(source, current):
            self.assertEqual(source, card)
            self.assertTrue(current())
            calls.append(1)
            return answer

        self.assertIn("核实", prepare_review(lambda: card).title)
        with patch("office_fixed_codex.drive", new=fixed_wire):
            report = prepare_review(lambda: card, runtime=Offline(), complete=complete)
            self.assertIn("库存", report.title)
            self.assertEqual(calls, [1])

            def interrupted(*_):
                calls.append(2)
                raise TimeoutError()

            with self.assertRaises(TimeoutError):
                prepare_review(lambda: card, runtime=Offline(), complete=interrupted)
            self.assertEqual(calls, [1, 2])
            source = [card]

            def changed(*_):
                source[0] = intake(PROOF, "最早什么时候能发货？")
                calls.append(3)
                return answer

            with self.assertRaises(Obsolete):
                prepare_review(lambda: source[0], runtime=Offline(), complete=changed)
            self.assertEqual(calls, [1, 2, 3])

    def test_lookup_then_record_result_stays_with_the_employee(self):
        from office_fixed import followup
        from office_fixed_review import prepare_review

        for note in (
            "最早能几号发，帮我把那天填到原单上。",
            "看一下能领多少，另外记到库存表里。",
            "到货时间出来后直接登记在采购合同上。",
            "确认差异后在原单上补上数量。",
            "把结果写在台账里。",
            "Check the dates and fill in the original form.",
            "How much is left? Write it on the sales order.",
        ):
            for fn in (intake, followup):
                with self.subTest(note=note, task=fn.__name__):
                    card = fn(PROOF, note)
                    self.assertEqual(card.clarification, "action")
                    self.assertNotIn(note, encode(card.view()))
                    self.assertEqual(card.view()["rules"][0]["result"], "uncertain")
                    with self.assertRaises(ValueError):
                        card.accept(
                            encode(
                                dict(
                                    task=card.task,
                                    evidence=1,
                                    result="schedule" if fn is intake else "dispatch",
                                    next="review_schedule"
                                    if fn is intake
                                    else "choose_delivery",
                                )
                            )
                        )
                    result = prepare_review(
                        lambda: card, runtime=object(), complete=object()
                    )
                    self.assertTrue(result.review_only)
                    self.assertIn("暂停", result.notice)
        for note in (
            "不用填到原单上，我只想看最早发货日。",
            "原单上填的是哪天？",
            "请看一下两份合同的到货日是否相同。",
            "Do not fill in the order. What is the dispatch date?",
        ):
            self.assertIsNone(intake(PROOF, note).clarification)
