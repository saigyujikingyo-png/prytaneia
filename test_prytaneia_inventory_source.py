"""Receiver-side authorization checks. Synthetic local material only."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from urllib.parse import urlencode

from central import Rejected, encode
from office_availability import PREVIEW_PATH, inspect_preview, preview_arguments
from office_files import sha
from office_inventory_source import Authority, SCOPE, bind, read_form
from office_read_port import ACCESS, EXCHANGE
from qa_inventory_partner import Book
from qa_inventory_probe import plan
from qa_pipeline_inputs import preview

QUESTION = plan()["exact"].encode()
BODY = encode(preview("42")).encode()
RIGHT = Authority(
    resource="https://stock.example.invalid",
    session=sha(b"identity-session"),
    subject="staff-1",
    company="factory",
    team="quality",
    document="order",
    purpose="offer",
    staff_revision=7,
    arguments_sha256=sha(QUESTION),
    generation=sha(b"first"),
    expires=200,
)
BINDING = dict(
    session=RIGHT.session,
    attempt="b" * 32,
    request_sha256=sha(b"approved-request"),
    arguments_sha256=RIGHT.arguments_sha256,
)
CHALLENGE = dict(**BINDING, resource=RIGHT.resource, challenge="f" * 32)
CONTEXT = dict(
    **BINDING,
    provider="inventory",
    withdraw={"inventory_scope": "opaque"},
    subject=RIGHT.subject,
    staff_revision=7,
    company=RIGHT.company,
    team=RIGHT.team,
    document=RIGHT.document,
    purpose=RIGHT.purpose,
    until=190,
)
FIELDS = dict(
    scope=SCOPE,
    grant_type=EXCHANGE,
    resource=RIGHT.resource,
    requested_token_type=ACCESS,
    subject_token_type=ACCESS,
    prytaneia_read=encode(CONTEXT),
)
DENIED = (PermissionError, Rejected)


def fields(**changes):
    return dict(FIELDS, prytaneia_read=encode(CONTEXT | changes))


class Receiver(unittest.TestCase):
    def setUp(self):
        self.p = bind(RIGHT, FIELDS, now=100)
        self.args = (RIGHT, "POST", PREVIEW_PATH, QUESTION)
        self.o = self.p.observe(
            RIGHT, QUESTION, BODY, now=105, revision=17, valid_until=132
        )

    def test_only_the_issuer_can_add_a_credential(self):
        self.assertEqual(
            self.p.claims(),
            dict(
                session=RIGHT.session,
                attempt=BINDING["attempt"],
                resource=RIGHT.resource,
                request_sha256=BINDING["request_sha256"],
                token_type="Bearer",
                issued_token_type=ACCESS,
                expires_in=60,
                scope=SCOPE,
            ),
        )
        self.assertEqual(self.p.question(*self.args, now=102), json.loads(QUESTION))
        proof = self.o.proof(RIGHT, CHALLENGE, now=106, current_revision=17)
        self.assertEqual(
            proof,
            dict(**CHALLENGE, revision=17, response_sha256=sha(BODY), valid_until=132),
        )

    def test_parse_before_binding_never_swallows_a_field(self):
        raw = urlencode(dict(FIELDS, subject_token="only+this/attempt")).encode()
        received = read_form(raw)
        self.assertEqual(received.pop("subject_token"), "only+this/attempt")
        self.assertEqual(bind(RIGHT, received, now=100), self.p)
        self.assertEqual(read_form(urlencode(CHALLENGE).encode()), CHALLENGE)
        for bad in (
            b"a=one&a=",
            b"a=one&b=",
            b"a=one&%61=",
            b"a=one&%61=other",
            b"=name",
            b"a=bad%a",
            b"a=%FF",
            b"a=%00",
            b"a=1&&b=2",
            b"a",
            b"",
            b"a=" + b"x" * 32767,
            raw + b"&extra=yes",
        ):
            self.assertRaises(PermissionError, read_form, bad)

    def test_exact_form_and_canonical_context(self):
        for k in FIELDS:
            for damaged in (
                {n: v for n, v in FIELDS.items() if n != k},
                FIELDS | {k: "x"},
            ):
                with self.subTest(field=k), self.assertRaises(DENIED):
                    bind(RIGHT, damaged, now=100)
        for bad in (
            {"subject_token": "broad"},
            {"role": "admin"},
            {"company": "factory"},
        ):
            self.assertRaises(DENIED, bind, RIGHT, FIELDS | bad, now=100)
        for raw in (
            encode(CONTEXT) + " ",
            json.dumps(CONTEXT),
            "[]",
            '{"until":200,' + encode(CONTEXT)[1:],
            " " * 4097,
        ):
            self.assertRaises(
                DENIED, bind, RIGHT, dict(FIELDS, prytaneia_read=raw), now=100
            )
        for k in CONTEXT:
            raw = encode({n: v for n, v in CONTEXT.items() if n != k})
            self.assertRaises(
                DENIED, bind, RIGHT, dict(FIELDS, prytaneia_read=raw), now=100
            )

    def test_host_and_owner_must_agree(self):
        for patch in (
            dict(provider="wedrive"),
            dict(subject="staff-2"),
            dict(team="sales"),
            dict(purpose="pay"),
            dict(document="other"),
            dict(company="other"),
            dict(arguments_sha256="f" * 64),
            dict(session="f" * 64),
            dict(staff_revision=8),
            dict(staff_revision=7.0),
            dict(staff_revision=True),
            dict(attempt="b" * 31),
            dict(request_sha256="B" * 64),
            dict(withdraw={}),
            dict(withdraw={"drive_feed": "h"}),
            dict(withdraw={"inventory_scope": "h", "jti": "j"}),
            dict(new=True),
        ):
            with self.subTest(patch=patch), self.assertRaises(DENIED):
                bind(RIGHT, fields(**patch), now=100)
        self.assertRaises(DENIED, bind, None, FIELDS, now=100)
        self.assertRaises(DENIED, bind, replace(RIGHT, generation=""), FIELDS, now=100)

    def test_time_bounds(self):
        self.assertEqual(bind(RIGHT, fields(until=114.8), now=100).expires, 114)
        self.assertEqual(
            bind(replace(RIGHT, expires=103), FIELDS, now=100).expires, 103
        )
        for t in (-1, False, 190, float("nan"), float("inf")):
            self.assertRaises(DENIED, bind, RIGHT, FIELDS, now=t)
        for t in (99, 160, True):
            self.assertRaises(DENIED, self.p.question, *self.args, now=t)
        for t in (105, 161):
            self.assertRaises(
                DENIED,
                self.p.observe,
                RIGHT,
                QUESTION,
                BODY,
                now=105,
                revision=1,
                valid_until=t,
            )
        for t in (104, 132, 165):
            self.assertRaises(
                DENIED, self.o.proof, RIGHT, CHALLENGE, now=t, current_revision=17
            )

    def test_all_three_checkpoints_require_current_right(self):
        for r in (
            None,
            replace(RIGHT, generation=sha(b"restored")),
            replace(RIGHT, staff_revision=8),
            replace(RIGHT, document="other"),
            replace(RIGHT, subject="staff-2"),
            replace(RIGHT, session=sha(b"other")),
            replace(RIGHT, expires=201),
        ):
            self.assertRaises(DENIED, self.p.question, r, *self.args[1:], now=101)
            self.assertRaises(
                DENIED,
                self.p.observe,
                r,
                QUESTION,
                BODY,
                revision=17,
                now=105,
                valid_until=132,
            )
            self.assertRaises(
                DENIED, self.o.proof, r, CHALLENGE, now=106, current_revision=17
            )

    def test_op_and_question_are_not_caller_choices(self):
        for method, path, body in (
            ("GET", PREVIEW_PATH, QUESTION),
            ("POST", PREVIEW_PATH + "/", QUESTION),
            ("POST", PREVIEW_PATH, QUESTION.replace(b"42", b"41")),
            ("POST", PREVIEW_PATH, QUESTION.replace(b"C2", b"C3")),
        ):
            self.assertRaises(
                DENIED, self.p.question, RIGHT, method, path, body, now=102
            )
        other = replace(RIGHT, company="elsewhere")
        grant = bind(other, fields(company="elsewhere"), now=100)
        self.assertRaises(DENIED, grant.question, other, *self.args[1:], now=102)
        for bad in (
            QUESTION + b" ",
            b'{"unit":"kg",' + QUESTION[1:],
            QUESTION.replace(b'"42"', b"42"),
            QUESTION.replace(b'"42"', b'"0"'),
            QUESTION.replace(b'"42"', b'"1e6"'),
            b"{}",
            QUESTION + b"x" * 1024,
            encode(json.loads(QUESTION) | {"warehouse_id": 1}).encode(),
        ):
            self.assertRaises(DENIED, preview_arguments, bad)

    def test_one_sku_cannot_mix_products_or_multiple_warehouse_ids(self):
        first = preview("42")["buckets"][0] | dict(quantity="12")
        second = first | dict(lot_id=99, lot_no="L2", quantity="30")

        def check(row):
            b = preview(
                "42", matched_lot_count=2, matched_bucket_count=2, buckets=[first, row]
            )
            return inspect_preview(QUESTION, encode(b).encode())

        self.assertEqual(check(second)["quantity"], "42")
        for k in ("product_id", "product_sku_id", "warehouse_id"):
            self.assertRaises(DENIED, check, second | {k: 99})
        self.assertRaises(DENIED, check, dict(second, product_code="conflict"))

    def test_cannot_certify_an_invalid_observation(self):
        for rev in (True, 0, -1, 2**63):
            self.assertRaises(
                DENIED,
                self.p.observe,
                RIGHT,
                QUESTION,
                BODY,
                now=105,
                revision=rev,
                valid_until=132,
            )
        for invalid in (
            b"{}",
            BODY.replace(b"factory", b"other"),
            BODY.replace(b'"42.00"', b'"49.00"'),
        ):
            self.assertRaises(
                DENIED,
                self.p.observe,
                RIGHT,
                QUESTION,
                invalid,
                now=105,
                revision=17,
                valid_until=132,
            )

    def test_verifier_never_accepts_an_answer_from_the_requester(self):
        for patch in (
            {"revision": 17},
            {"response_sha256": sha(BODY)},
            {"challenge": "bad"},
            {"available": "42"},
            {"valid_until": 132},
            *({k: "v"} for k in CHALLENGE),
        ):
            self.assertRaises(
                DENIED,
                self.o.proof,
                RIGHT,
                CHALLENGE | patch,
                now=106,
                current_revision=17,
            )
        for v in (16, 18, True, 17.0):
            self.assertRaises(
                DENIED, self.o.proof, RIGHT, CHALLENGE, now=106, current_revision=v
            )


class OwnerTransactions(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "example.db"
        self.book = Book(self.path, clock=lambda: 100)
        self.book.create(RIGHT, BODY)
        self.token = self.book.issue(FIELDS)["access_token"]
        self.args = (self.token, "POST", PREVIEW_PATH, QUESTION)

    def test_no_new_read_needed_to_discover_withdrawals(self):
        self.book.read(*self.args)
        self.book.verify(CHALLENGE)
        other = fields(attempt="c" * 32, withdraw={"inventory_scope": "next"})
        token = self.book.issue(other)["access_token"]
        self.book.authorize(RIGHT)
        self.assertEqual(self.book.withdrawals(), [])
        # Only issued proofs depend on the previous stock. An unspent lease
        # may read the new revision if the same authority is still live.
        self.book.change(BODY)
        self.assertEqual(Book(self.path).withdrawals(), ["opaque"])
        self.assertEqual(self.book.read(token, *self.args[1:]), (BODY, 2))
        self.book.verify(CHALLENGE | {"attempt": "c" * 32})
        self.book.authorize(None)
        self.book.authorize(replace(RIGHT, generation=sha(b"second")))
        self.book.revoke("opaque")
        self.book.revoke("next")
        self.assertEqual(Book(self.path).withdrawals(), ["opaque", "next"])
        self.assertRaises(PermissionError, self.book.revoke, "absent")

    def test_right_change_retires_unused_lease(self):
        self.book.authorize(None)
        self.book.authorize(replace(RIGHT, generation=sha(b"second")))
        self.assertRaises(PermissionError, self.book.read, *self.args)
        self.assertEqual(self.book.counts()["spent"], 0)
        self.assertEqual(self.book.withdrawals(), ["opaque"])

    def test_failed_withdrawal_rolls_back_source_and_permission_change(self):
        self.book.read(*self.args)
        self.book.verify(CHALLENGE)
        with self.book.transaction() as db:
            db.execute("""CREATE TRIGGER blocked AFTER UPDATE OF withdrawal ON leases
                BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END""")
        self.assertRaises(sqlite3.IntegrityError, self.book.change, b"changed")
        self.assertRaises(sqlite3.IntegrityError, self.book.authorize, None)
        self.assertEqual(self.book.withdrawals(), [])
        with self.book.transaction() as db:
            original = db.execute("SELECT revision,body FROM source").fetchone()
            self.assertEqual(original, (1, BODY))
            self.assertEqual(self.book._current(db), RIGHT)
            db.execute("DROP TRIGGER blocked")
        self.book.change(BODY)
        self.assertEqual(self.book.withdrawals(), ["opaque"])

    def test_withdrawal_gaps_are_not_renumbered(self):
        self.book.revoke("opaque")
        with self.book.transaction() as db:
            db.execute("UPDATE leases SET withdrawal=2")
        self.assertRaises(PermissionError, self.book.withdrawals)

    def test_single_issue_and_single_confirmation_after_reopen(self):
        for duplicate in (
            FIELDS,
            fields(attempt="a" * 32),
            fields(withdraw={"inventory_scope": "other"}),
        ):
            self.assertRaises(PermissionError, self.book.issue, duplicate)
        self.assertEqual(self.book.read(*self.args), (BODY, 1))
        self.assertNotIn(self.token.encode(), self.path.read_bytes())
        other = Book(self.path, clock=lambda: 101)
        self.assertRaises(PermissionError, other.read, *self.args)
        self.assertRaises(
            PermissionError, other.verify, dict(CHALLENGE, response_sha256=sha(BODY))
        )
        self.assertEqual(other.verify(CHALLENGE)["response_sha256"], sha(BODY))
        self.assertRaises(
            PermissionError, self.book.verify, dict(CHALLENGE, challenge="e" * 32)
        )

    def test_bad_question_also_spends_the_lease(self):
        self.assertRaises(DENIED, self.book.read, *self.args[:3], b"{}")
        self.assertRaises(PermissionError, self.book.read, *self.args)
        self.assertRaises(PermissionError, self.book.verify, CHALLENGE)

    def test_withdraw_during_claim(self):
        self.assertRaises(
            PermissionError,
            self.book.read,
            *self.args,
            after_claim=lambda: self.book.revoke("opaque"),
        )
        self.assertEqual(self.book.counts()["recorded"], 0)
        self.assertRaises(PermissionError, self.book.read, *self.args)

    def test_concurrent_use_and_proof_are_single_winner(self):
        barrier = Barrier(6, timeout=10)

        def race(f):
            def invoke(_):
                barrier.wait()
                try:
                    f(Book(self.path, clock=lambda: 101))
                except PermissionError:
                    return False
                return True

            with ThreadPoolExecutor(max_workers=6) as pool:
                self.assertEqual(sum(pool.map(invoke, range(6))), 1)

        race(lambda b: b.read(*self.args))
        race(lambda b: b.verify(CHALLENGE))

    def test_process_death_after_commit_cannot_restore_a_read(self):
        # Use stdin for the disposable lease. Child never sees an employee login.
        code = """import os,sys
sys.path.insert(0,sys.argv[1])
from qa_inventory_partner import Book
from office_availability import PREVIEW_PATH
from pathlib import Path
from qa_inventory_probe import plan
Book(Path(sys.argv[2]),clock=lambda:100).read(
    sys.stdin.read(),"POST",PREVIEW_PATH,plan()["exact"].encode(),
    after_claim=lambda:os._exit(79))
"""
        child = subprocess.run(
            [
                sys.executable,
                "-ISB",
                "-c",
                code,
                str(Path(__file__).resolve().parent),
                str(self.path),
            ],
            text=True,
            input=self.token,
            timeout=10,
        )
        self.assertEqual(child.returncode, 79)
        self.assertRaises(PermissionError, self.book.read, *self.args)
        self.assertRaises(PermissionError, self.book.verify, CHALLENGE)
        self.assertEqual(
            self.book.counts(),
            dict(issued=1, spent=1, revoked=0, recorded=0, verified=0),
        )

    def test_lost_committed_proof_cannot_be_replayed_after_restart(self):
        self.book.read(*self.args)
        code = """import json, os, sys
sys.path.insert(0,sys.argv[1])
from qa_inventory_partner import Book
from pathlib import Path
Book(Path(sys.argv[2]), clock=lambda:102).verify(json.load(sys.stdin))
os._exit(81)
"""
        child = subprocess.run(
            [
                sys.executable,
                "-ISB",
                "-c",
                code,
                str(Path(__file__).resolve().parent),
                str(self.path),
            ],
            text=True,
            input=encode(CHALLENGE),
            timeout=10,
        )
        self.assertEqual(child.returncode, 81)
        reopened = Book(self.path, clock=lambda: 103)
        self.assertEqual(reopened.counts()["verified"], 1)
        self.assertRaises(PermissionError, reopened.verify, CHALLENGE)
        self.assertRaises(PermissionError, reopened.read, *self.args)

    def test_committed_change_survives_exit_before_sending_notice(self):
        self.book.read(*self.args)
        self.book.verify(CHALLENGE)
        code = """import os, sys
sys.path.insert(0,sys.argv[1])
from qa_inventory_partner import Book
from pathlib import Path
Book(Path(sys.argv[2])).change(sys.stdin.buffer.read())
os._exit(82)
"""
        child = subprocess.run(
            [
                sys.executable,
                "-ISB",
                "-c",
                code,
                str(Path(__file__).resolve().parent),
                str(self.path),
            ],
            input=BODY,
            timeout=10,
        )
        self.assertEqual(child.returncode, 82)
        reopened = Book(self.path, clock=lambda: 103)
        self.assertEqual(reopened.withdrawals(), ["opaque"])
        reopened.change(BODY)
        self.assertEqual(reopened.withdrawals(), ["opaque"])
        self.assertRaises(PermissionError, reopened.verify, CHALLENGE)

    def test_same_contents_newer_version_still_requires_new_query(self):
        self.book.read(*self.args)
        self.book.change(BODY)
        self.assertRaises(PermissionError, self.book.verify, CHALLENGE)

    def test_same_version_different_bytes_has_no_proof(self):
        self.book.read(*self.args)
        with self.book.transaction() as db:
            db.execute("UPDATE source SET body=?", (BODY + b" ",))
        self.assertRaises(PermissionError, self.book.verify, CHALLENGE)

    def test_previously_valid_proof_cannot_be_issued_after_revocation(self):
        self.book.read(*self.args)
        self.book.revoke("opaque")
        self.assertRaises(PermissionError, self.book.verify, CHALLENGE)
