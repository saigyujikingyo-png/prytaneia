"""Read-only contract probes. No ERP connection or production data."""

import http.client
import json
from threading import Event
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from central import Rejected, encode
from office_erp import SyntheticERP, VIEWS
from test_prytaneia_coordination import CoordinationFixture

EXAMPLES = {
    "inventory.available": dict(quantity="0.000000", unit="kg", review_required=False),
    "shipping.earliest": dict(date="2032-02-29"),
    "purchase.in_transit": dict(
        quantity="123.45", unit="piece", expected_on="2032-03-02"
    ),
    "document.revision": dict(state="draft"),
}


class ReadContract(CoordinationFixture):
    def setUp(self):
        super().setUp()
        self.source = self.sources["product"]
        self.api = SyntheticERP(self.app)
        self.app.erp_fixture = self.api
        self.grant = dict(
            principal="qa",
            organization="factory",
            purpose="schedule",
            resource="sample-42",
            view="inventory.available",
            document=self.source,
            policy_revision="grant-3",
            catalog="a" * 64,
            expires=1200,
            revision="revision-8",
            data=EXAMPLES["inventory.available"],
        )
        self.issue()

    def issue(self, **changes):
        self.api.issue("sample", **(self.grant | changes))

    def observe(self, who="qa", **args):
        return self.call("erp.read", dict(scope="sample") | args, who)

    def test_disabled_by_default_and_no_command_surface(self):
        del self.app.erp_fixture
        self.assertEqual(self.observe()[0], 503)
        self.assertEqual(self.call("erp.write", {}, "qa")[0], 404)
        self.assertEqual(self.call("erp.grant", {}, "qa")[0], 404)
        self.app.erp_fixture = object()
        self.assertEqual(self.observe()[0], 503)

    def test_all_four_views_are_typed_non_authoritative_and_do_not_write(self):
        a = self.app
        before = a.checkpoint(), a.db.total_changes
        self.assertEqual(set(VIEWS), set(EXAMPLES))
        with patch.object(a.engine, "generate") as llm:
            for view, data in EXAMPLES.items():
                self.issue(view=view, data=data)
                status, result = self.observe()
                self.assertEqual(status, 200)
                self.assertEqual(
                    result,
                    dict(
                        scope="sample",
                        synthetic=True,
                        status="observed",
                        resource="sample-42",
                        view=view,
                        purpose="schedule",
                        revision="revision-8",
                        data=data,
                    ),
                )
            llm.assert_not_called()
        self.assertEqual((a.checkpoint(), a.db.total_changes), before)
        self.assertIsNone(a.basis("lead", self.dest)["basis"])
        self.assertIsNone(a.one("SELECT 1 FROM connectors"))
        self.assertIsNone(a.one("SELECT 1 FROM proposals"))

    def test_even_with_project_and_document_rights_no_actor_substitution(self):
        self.app.rule("qa", self.source, "p:alt", "read", True, None, self.nonce())
        self.issue()
        with patch.object(self.api, "_reply") as call:
            for who in ("alt", "editor", "outsider", "lead", "reader"):
                self.assertEqual(self.observe(who), self.observe(who, scope="other"))
                self.assertEqual(self.observe(who)[0], 404)
            for field in (
                "fields",
                "catalog",
                "policy_revision",
                "purpose",
                "principal",
                "organization",
                "resource",
                "view",
                "version",
                "approve",
                "url",
                "actor",
                "token",
            ):
                self.assertEqual(self.observe(**{field: "override"})[0], 400)
            call.assert_not_called()
        self.assertEqual(self.observe()[0], 200)
        self.assertRaises(Rejected, self.issue, organization="trader")

    def test_existing_role_or_mock_snapshot_does_not_resurrect_after_change(self):
        self.app.rule("qa", self.source, "p:alt", "read", True, None, self.nonce())
        self.assertEqual(self.observe()[0], 409)
        self.app.rule("qa", self.source, "p:alt", "read", False, None, self.nonce())
        self.assertEqual(self.observe()[0], 409)
        self.issue()
        self.assertEqual(self.observe()[0], 200)
        self.issue_source("product")
        self.assertEqual(self.observe()[0], 409)

    def test_expiry_denial_and_missing_are_never_zero_inventory(self):
        for state, status in [
            ("unavailable", 503),
            ("stale", 409),
            ("absent", 404),
            ("denied", 404),
        ]:
            self.issue(status=state, data=None)
            code, result = self.observe()
            self.assertEqual(code, status)
            self.assertEqual(list(result), ["error"])
        self.issue()
        self.now[0] = 1200
        self.assertEqual(self.observe()[0], 404)

    def test_pending_review_has_no_quantity_and_never_supplies_an_implicit_date(self):
        data = dict(quantity="99.85", unit="box")
        for bad in [
            data,
            data | dict(review_required="false"),
            data | dict(review_required=0),
        ]:
            self.assertRaises(Rejected, self.issue, data=bad)
        self.issue(data=data | dict(review_required=True))
        status, view = self.observe()
        self.assertEqual(
            (status, view["status"], view["data"]), (200, "review_required", None)
        )
        for text in ("99.85", "box", "quantity", "date"):
            self.assertNotIn(text, json.dumps(view))
        self.issue(data=data | dict(review_required=False), revision="revision-9")
        status, view = self.observe()
        self.assertEqual(status, 200)
        self.assertEqual(view["data"]["quantity"], "99.85")
        self.assertNotIn("date", view["data"])

    def test_known_scope_with_insufficient_evidence_never_guesses_a_revision(self):
        baseline = self.app.db.total_changes
        for view, reason in [
            ("inventory.available", "review_required"),
            ("shipping.earliest", "insufficient_evidence"),
            ("purchase.in_transit", "insufficient_evidence"),
            ("document.revision", "insufficient_evidence"),
        ]:
            self.issue(view=view, revision=None, status=reason, data=None)
            status, body = self.observe()
            self.assertEqual(status, 200)
            self.assertEqual(
                body,
                dict(
                    scope="sample",
                    synthetic=True,
                    resource="sample-42",
                    view=view,
                    purpose="schedule",
                    status=reason,
                    revision=None,
                    data=None,
                ),
            )
            self.assertEqual(self.observe(who="reader")[0], 404)
            self.assertRaises(Rejected, self.issue, view=view, status=reason, data=None)
            self.assertRaises(
                Rejected,
                self.issue,
                view=view,
                status=reason,
                revision=None,
                data=EXAMPLES[view],
            )
            self.assertRaises(
                Rejected, self.issue, view=view, revision=None, data=EXAMPLES[view]
            )
        self.assertEqual(self.app.db.total_changes, baseline)

    def test_placeholder_is_bound_to_the_authorized_observation(self):
        reply = self.api._reply
        for expected, injection in [
            ("unavailable", dict(status="review_required")),
            ("review_required", dict(status="insufficient_evidence")),
            ("insufficient_evidence", dict(data=EXAMPLES["shipping.earliest"])),
            (
                "insufficient_evidence",
                dict(status="ok", revision=None, data=EXAMPLES["inventory.available"]),
            ),
        ]:
            self.issue(revision=None, status=expected, data=None)

            def wrong(q, sample):
                return encode(json.loads(reply(q, sample)) | injection).encode()

            with patch.object(self.api, "_reply", wrong):
                self.assertEqual(self.observe()[0], 502)
        self.issue(status="insufficient_evidence", revision=None, data=None)
        self.server.before_chunk = lambda n: self.api.revoke("sample")
        with self.assertRaises(http.client.IncompleteRead) as stopped:
            self.observe()
        self.assertEqual(stopped.exception.partial, b"")

    def test_failures_without_source_versions_stay_errors(self):
        for outcome, http_status in [
            ("denied", 404),
            ("absent", 404),
            ("unavailable", 503),
            ("stale", 409),
        ]:
            self.issue(revision=None, status=outcome, data=None)
            code, body = self.observe()
            self.assertEqual((code, list(body)), (http_status, ["error"]))

    def test_strict_projections_no_partial_reply_or_type_coercion(self):
        for data in (
            [{"quantity": "1"}],
            dict(unit="kg"),
            dict(unit="kg", quantity=5),
            dict(unit="kg", quantity=True),
            dict(unit="kg", quantity="1e2"),
            dict(unit="kg", quantity="1.0000000"),
            dict(unit="kg", quantity={"value": 1}),
            dict(unit="kg", quantity="1", notes="hidden"),
            dict(unit="../box", quantity="1"),
            dict(unit="kg", quantity="-1"),
        ):
            if isinstance(data, dict):
                data["review_required"] = False
            self.assertRaises(Rejected, self.issue, data=data)
        for value in ("2031-02-29", "20250101", "not-a-day", 1):
            self.assertRaises(
                Rejected, self.issue, view="shipping.earliest", data=dict(date=value)
            )
        self.assertRaises(Rejected, self.issue, view="post.invoice")
        self.assertRaises(Rejected, self.issue, catalog="not-digested")

    def test_tampered_response_or_expired_request_cannot_be_reused(self):
        real = self.api._reply
        previous = []

        def capture(q, s):
            raw = real(q, s)
            previous.append(raw)
            return raw

        with patch.object(self.api, "_reply", capture):
            self.assertEqual(self.observe()[0], 200)
        for raw in [previous[0], b"[]", b"{", b"\xff", b" " * 8193]:
            with patch.object(self.api, "_reply", return_value=raw):
                self.assertEqual(self.observe()[0], 502)

        def duplicate(q, s):
            return real(q, s).replace(b'"unit":', b'"unit":"old","unit":')

        with patch.object(self.api, "_reply", duplicate):
            self.assertEqual(self.observe()[0], 502)
        for changes, code in [
            ({"revision": "other"}, 409),
            ({"data": dict(quantity="300", unit="kg", review_required=False)}, 502),
            ({"status": "denied"}, 502),
            ({"unsafe": "write"}, 502),
        ]:

            def corrupt(q, s):
                return encode(json.loads(real(q, s)) | changes).encode()

            with patch.object(self.api, "_reply", corrupt):
                self.assertEqual(self.observe()[0], code)

    def test_provider_cannot_select_more_columns_or_issue_a_side_command(self):
        real = self.api._reply

        def mutate(query, sample):
            query["fields"].append("notes")
            return real(query, sample)

        with patch.object(self.api, "_reply", mutate):
            self.assertEqual(self.observe()[0], 502)

    def test_timeout_is_returned_once_without_automatic_retry(self):
        with patch.object(
            self.api, "_reply", side_effect=TimeoutError("private details")
        ) as fetch:
            code, reply = self.observe()
            self.assertEqual(code, 503)
            self.assertNotIn("private", str(reply))
            self.assertEqual(fetch.call_count, 1)

    def test_revoke_and_regrant_during_read_fences_the_in_flight_request(self):
        real = self.api._reply
        original = self.api._current["sample"]
        entered, release = Event(), Event()

        def pause(query, sample):
            if sample is original:
                entered.set()
                if not release.wait(2):
                    raise TimeoutError()
            return real(query, sample)

        with patch.object(self.api, "_reply", pause), ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.observe)
            try:
                self.assertTrue(entered.wait(1))
                self.api.revoke("sample")
                self.issue()
            finally:
                release.set()
            self.assertEqual(result.result(2)[0], 404)
        self.assertEqual(self.observe()[0], 200)

    def test_response_fence_after_last_local_check(self):
        for effect in ("expiry", "reinstall", "disable"):
            self.now[0] = 1000.0
            self.issue()

            def revoke(position):
                if effect == "expiry":
                    self.now[0] = 1200.0
                elif effect == "reinstall":
                    self.issue()
                else:
                    del self.app.erp_fixture

            self.server.before_chunk = revoke
            with self.assertRaises(http.client.IncompleteRead) as stopped:
                self.observe()
            self.assertEqual(stopped.exception.partial, b"")
