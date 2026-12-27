"""Run the local inventory-provider contract with one synthetic order and ten desks.

No address, login or tenant arguments. The three TLS handlers below use fresh
loopback listeners, distinct clients and a temporary provider-owned ledger.
"""

from contextlib import ExitStack
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import secrets
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import Rejected, encode
from office_documents import Sandbox
from office_files import sha
from office_inventory_source import Authority, read_form
from office_wedrive import Folder, read_json
from qa_backend import require
from qa_coordination import Client
from qa_enterprise import Tenant, enroll
from qa_inventory_partner import Book
from qa_office_pipelines import TEAM
from qa_pipeline_inputs import CSV, ITEM, content, preview, scan_file
from qa_provider import Response, _server, certificate
from qa_service_recovery import count, opened, store
from qa_service_sources import PATH, PROOF, STREAM, Notices, _basic, answer
from qa_workweek import delegate, handoff


def _form_request(method, headers, raw, client, secret):
    require(
        method == "POST"
        and headers.get("Authorization") == _basic(client, secret)
        and headers.get("Content-Type") == "application/x-www-form-urlencoded"
        and not headers.get("Cookie"),
        "unexpected confidential client",
    )
    return read_form(raw)


class Partner(Tenant):
    def __init__(self, root, *, provider=None):
        super().__init__()
        self.book = Book(root / "fixture.db") if provider is None else provider
        self.external_fixture = provider is not None
        self.verifier = secrets.token_urlsafe(40)
        self.fault = None

    def issue(self, method, path, headers, raw):
        if path == "/oauth2/introspect":
            return self._owner(method, path, headers, raw)
        fields = _form_request(method, headers, raw, "test-server", self.secret)
        if path == PATH:
            history = Notices(self.owner)
            for handle in self.book.withdrawals():
                history.append(dict(inventory_scope=handle))
            return answer(history.page(fields))
        require(path == "/oauth2/token", "unexpected exchange")
        token = fields.pop("subject_token", None)
        login = self.tokens.get(token)
        if not (
            token in self.sources
            and login["active"]
            and login["iat"] <= self.book.clock() < login["exp"]
        ):
            return Response(b"", 403)
        try:
            # Route only within this employee's allowlist. Book.issue still
            # checks the entire request against the selected independent grant.
            request = read_json(fields["prytaneia_read"].encode(), 4096)
            source = self.sources[token][request["document"]]
            return answer(self.book.issue(fields, source=source))
        except (PermissionError, Rejected, KeyError, TypeError):
            return Response(b"", 403)

    def withdraw(self):
        self.book.revoke(self.handle)

    def regrant(self):
        self.book.authorize(None)
        self.authority = replace(
            self.authority, generation=sha(secrets.token_bytes(32))
        )
        self.book.authorize(self.authority)

    def read(self, method, path, headers, raw):
        kind, _, lease = headers["Authorization"].partition(" ")
        require(
            kind == "Bearer" and lease not in self.tokens and not headers.get("Cookie"),
            "incorrect resource credential",
        )
        try:
            data, revision, *extra = self.book.read(
                lease,
                method,
                path,
                raw,
                after_claim=self.regrant
                if self.fault == "regrant_before_read"
                else None,
            )
        except (PermissionError, Rejected):
            return Response(b"", 403)
        if self.fault == "changed_bytes":
            data += b" "
        if self.fault == "overflow":
            revision = 2**63
        response = Response(data, headers={"Content-Type": "application/json"})
        if extra and self.fault != "missing_plan":
            from office_supply import HEADER

            response.headers[HEADER] = (
                extra[0] if self.fault != "changed_plan" else "0" * 64
            )
        if self.fault != "no_revision":
            response.headers["X-Prytaneia-Inventory-Revision"] = str(revision)
        return response

    def prove(self, method, path, headers, raw):
        require(path == PROOF, "unexpected witness request")
        fields = _form_request(method, headers, raw, "test-verifier", self.verifier)
        if self.fault == "regrant_before_proof":
            self.regrant()
        if self.fault in ("reserved_then_restored", "reservation_before_proof"):
            self.book.change(self.short)
            if self.fault == "reserved_then_restored":
                self.book.change(self.full)
        try:
            proof = self.book.verify(fields)
        except (PermissionError, Rejected):
            return Response(b"", 403)
        if self.fault == "withdraw_after_proof":
            self.withdraw()
        return answer(proof)

    def configure(
        self,
        stack,
        app,
        root,
        doc,
        item,
        full,
        short,
        *,
        quantity="42",
        delivery=None,
        joint=False,
    ):
        self.ca, tls = certificate(root / "issuer")
        self.owner = stack.enter_context(_server(tls, self.issue, backlog=24))
        ca, tls = certificate(root / "api")
        api = stack.enter_context(_server(tls, self.read))
        independent, tls = certificate(root / "proof")
        witness = stack.enter_context(_server(tls, self.prove))
        self.full, self.short = full, short
        accounts = {p: self.credential(app, p) for p in TEAM}
        self.employee = accounts["qa"]
        self.sources = {self.employee: {doc: 1}}
        login = self.tokens[self.employee]
        approved = dict(
            company_code=item.company,
            sku_code=item.sku,
            warehouse_code=item.warehouse,
            unit=item.unit,
            required_quantity=quantity,
        )
        self.authority = Authority(
            resource=api,
            session=sha(encode(["office.session", self.owner, login["jti"]]).encode()),
            subject="member1",
            company=item.company,
            team="quality",
            document=doc,
            purpose="offer",
            staff_revision=login["staff_revision"],
            arguments_sha256=sha(encode(approved).encode()),
            generation=sha(secrets.token_bytes(32)),
            expires=login["exp"],
            delivery_sha256=delivery,
            joint=joint,
        )
        if self.external_fixture:
            require(full is None and short is None, "Use only the supplied source")
            self.book.authorize(self.authority)
        else:
            self.book.create(self.authority, full)
        issuer = self.config() | dict(revocation_stream=STREAM)
        verify = dict(
            issuer=witness,
            resource=api,
            client_id="test-verifier",
            client_secret=self.verifier,
            ca_file=str(independent),
        )
        for name, cfg in (("issuer", issuer), ("verifier", verify)):
            path = root / (name + ".json")
            path.touch(mode=0o600, exist_ok=False)
            path.write_text(encode(cfg))
        # File bytes come from the in-memory fixture. No drive job is dispatched.
        return Client(accounts), dict(
            inventory_api=api,
            drive_api="https://127.0.0.1:1",
            downloads=["https://127.0.0.1:2"],
            ca_file=str(ca),
        )


def _order(a, client, token, doc, version, item, *, author="qa", quantity="42"):
    data = CSV.replace(b"P-01", item.sku.encode()).replace(
        b"C2", item.warehouse.encode()
    )
    if quantity != "42":
        from office_supply import qty

        qty(quantity, positive=True)
        require(data.count(b",42,kg,") == 1, "missing fixture quantity")
        data = data.replace(b",42,kg,", b"," + quantity.encode("ascii") + b",kg,")
    folder = Folder("qa", item.company, doc, "offer", "member1", "room", "folder", 1)
    feed = a.drive.authorize(token, folder, a.now() + 900)
    scan, original = scan_file(a, "qa", feed, "scan", data)
    run = a.drive.select("qa", feed, scan, original, "select")["run"]
    a.drive.step("qa", run, reader=content(data))
    a.drive.step("qa", run)
    a.drive.step("qa", run, reviewer=Sandbox())
    client.call(
        author,
        "field.set",
        doc=doc,
        topic="stock.required",
        version=version,
        value=quantity,
        expected=0,
    )
    return run


def exercise(item, full, short, empty):
    """Use three unmodified synthetic reply bodies, without trusting their origin."""
    with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
        root = Path(folder)
        p = Partner(root)
        with store(root) as initial:
            _, doc, version, target = enroll(initial, item=item)
            c, routes = p.configure(stack, initial, root, doc, item, full, short)
        a, port, actor, desk, _ = stack.enter_context(
            opened(root, c, routes, item=item)
        )
        for name in TEAM:
            if name != "qa":
                c.call(name, "workspace.open")
        run = _order(a, c, actor.token, doc, version, item)
        cases = []

        def attempt(name, status, comparison=None, quantity=None):
            p.fault = name
            scope = p.handle = delegate(
                a, actor.token, doc, target, desk=desk, item=item
            )
            job = port.offer(actor.ref, run, scope=scope, item=item)
            prior = count(a)
            c.call("lead", "workspace.read", 404, job=job)
            c.call("qa", "workspace.read", status, job=job)
            cases.append(
                dict(case=name, status=c.calls[-1]["status"], comparison=comparison)
            )
            c.call("qa", "workspace.read", 404, job=job)
            c.call("lead", "erp.check", 404, scope=scope)
            require(
                count(a) == prior + int(status == 200), "wrong inventory receipt count"
            )
            if status != 200:
                c.call("qa", "erp.check", 404, scope=scope)
                return
            view = c.call("qa", "erp.check", scope=scope)
            require(
                view["preview_only"]
                and view["anchor"] is None
                and view["comparison"] == comparison,
                "wrong advisory",
            )
            if quantity is None:
                require(
                    view["status"] == "review_required" and view["data"] is None,
                    "unconfirmed stock presented as zero",
                )
            else:
                require(
                    Decimal(view["data"]["quantity"]) == quantity,
                    "wrong comparable quantity",
                )
            return scope

        first = attempt("full", 200, "compatible", 42)
        p.book.change(short)
        # No new job or delegation may hide a missing source withdrawal.
        c.call("qa", "erp.check", 404, scope=first)
        reserved = attempt("reserved", 200, "conflict", 9)
        before, _ = handoff(c, "qa", "coordinate")
        require(before == ["editor", "lead", "qa"], "wrong conflict recipients")
        p.regrant()
        c.call("qa", "erp.check", 404, scope=reserved)
        after, _ = handoff(c, "qa", "check_erp")
        require(not after, "stale conflict after withdrawal")
        p.book.change(empty)
        attempt("no_buckets", 200, "unverified")
        p.book.change(full)
        attempt("regrant_before_read", 403)
        attempt("regrant_before_proof", 403)
        attempt("reserved_then_restored", 403)
        attempt("reservation_before_proof", 403)
        attempt("changed_bytes", 502)
        attempt("no_revision", 502)
        attempt("overflow", 502)
        attempt("withdraw_after_proof", 403)
        fresh = attempt("fresh", 200, "conflict", 9)
        require(handoff(c, "qa", "coordinate")[0] == before, "fresh conflict missing")
        p.book.change(full)
        c.call("qa", "erp.check", 404, scope=fresh)
        require(
            not handoff(c, "qa", "check_erp")[0], "released stock still in conflict"
        )
        handles = Book(p.book.path).withdrawals()
        require(
            handles[:2] == [first, reserved] and handles[-1] == fresh,
            "missing committed withdrawal after restart",
        )
        require(
            c.call("qa", "drive.report", run=run)["order"]["quantity"] == "42",
            "inventory failure damaged order",
        )
        receipts = p.book.counts()
        require(
            receipts == dict(issued=12, spent=12, recorded=11, verified=6, revoked=8),
            "wrong number of claims, reads or proofs",
        )
        return dict(
            synthetic=True,
            production=False,
            desks=len(TEAM),
            cases=cases,
            before=before,
            after=after,
            source=receipts,
            office_previews=count(a),
            withdrawn_before_next_job=["reservation", "regrant", "release"],
        )


def example():
    return exercise(
        ITEM,
        *(
            encode(body).encode()
            for body in (
                preview("42"),
                preview("9"),
                preview("0", buckets=[], matched_bucket_count=0, matched_lot_count=1),
            )
        ),
    )


if __name__ == "__main__":
    print(encode(example()))
