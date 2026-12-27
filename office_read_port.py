"""Host-approved, employee-triggered reads. No caller-selected provider inputs."""

from dataclasses import dataclass

from central import Rejected, encode, ident
import office_supply as supply
import office_portfolio as portfolio
from office_availability import Item
from office_connectors import Evidence, Inventory, Lease, WeDrive, WEWORK
from office_drive import ACTIVE, MAX_PAGES
from office_files import fail, finite, key, sha
from office_https import origin
from office_identity import ConfidentialClient
from office_wedrive import CHUNK, digest
from office_stock_groups import Consent, Group, plan as stock_plan

ACCESS = "urn:ietf:params:oauth:token-type:access_token"
EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
SCOPES = {
    ("wedrive", "wedrive/file_list"): "prytaneia.directory.list",
    ("wedrive", "wedrive/file_download"): "prytaneia.file.read",
    ("inventory", "inventory/availability/preview"): "prytaneia.inventory.preview",
}


class InventoryVerifier(ConfidentialClient):
    """Ask a second authority without supplying the expected answer or version."""

    def __init__(self, *, issuer, client_id, client_secret, resource, ca_file=None):
        super().__init__(issuer, client_id, client_secret, ca_file)
        origin(resource)
        self.resource = resource

    def confirm(self, read, binding, check, *, group=None, delivery=None, joint=False):
        if (
            read.audience != self.resource
            or set(binding) != {"session", "attempt", "request_sha256"}
            or binding["request_sha256"] != read.fingerprint
        ):
            raise PermissionError("Wrong inventory service")
        request = dict(
            **binding,
            challenge=key(),
            resource=self.resource,
            arguments_sha256=sha(read.arguments.encode()),
        )
        extra = {"revision", "response_sha256", "valid_until"}
        if joint:
            if delivery is None:
                raise PermissionError("Unbound supply review")
            extra.add("supply")
        if delivery is not None:
            if group is not None:
                raise PermissionError("One inventory disclosure purpose per read")
            request["delivery_sha256"] = digest(delivery)
        scheduled = group is not None and group.schedule is not None
        if scheduled:
            extra.add("supply")
        if group is not None:
            request["group_sha256"] = group.pin
            extra.update(("balance_sha256", "demand_sha256"))
        proof = self._post("/prytaneia/inventory-proof", request, check)
        if (
            set(proof) != set(request) | extra
            or any(proof[k] != v for k, v in request.items())
            or type(proof["revision"]) is not int
            or not 0 < proof["revision"] < 2**63
        ):
            raise PermissionError("Wrong inventory proof")
        if (joint or scheduled) and type(proof["supply"]) is not dict:
            raise PermissionError("Missing supply review")
        return Evidence(
            read.fingerprint,
            digest(proof["response_sha256"]),
            proof["revision"],
            finite(proof["valid_until"]),
            Consent(
                group, digest(proof["balance_sha256"]), digest(proof["demand_sha256"])
            )
            if group is not None
            else None,
            delivery=delivery,
            plan=encode(proof["supply"]) if joint or scheduled else None,
        )


@dataclass(frozen=True)
class Job:
    session: str
    run: str
    revision: int
    operation: str
    until: float
    steps: int
    scope: str | None
    item: Item | None
    group: Group | None = None
    delivery: str | None = None
    joint: bool = False

    def review(self, handle):
        # Consent belongs to one employee offer. No common identifier is
        # shared between employees, and no other order is named here.
        use = "combined_shortfall"
        fields = ["targets", "shortfall", "unit"]
        if self.group.schedule is not None:
            use = "schedule_options"
            fields = [
                "targets",
                "dates",
                "conflicts",
                "shift_options",
                "supply_dependencies",
            ]
        if self.group.review_scope is not None:
            use = "stock_followup"
            fields += ["personal_review_targets", "recheck_status"]
        return dict(
            use=use,
            team=self.group.team,
            discloses=fields,
            pin=sha(
                encode(
                    ["stock.accept.v1", self.session, handle, self.group.pin]
                ).encode()
            ),
        )

    def view(self, handle):
        return dict(
            job=handle,
            run=self.run,
            operation=self.operation,
            expires=self.until,
            scope=self.scope,
            steps=self.steps,
            **({"stock_review": self.review(handle)} if self.group else {}),
        )


class _Exchange:
    """One request thread. No upstream token, URL or lease retained in the queue."""

    def __init__(self, port, session, job, bearer):
        self.port = port
        self.session = session
        self.job = job
        self.bearer = bearer
        self.last = None

    def _check(self):
        try:
            self.port.check(self.session, self.job, initial=False)
        except Rejected:
            raise PermissionError("Workspace source unavailable") from None

    def _live(self):
        self._check()
        return True

    def issue(self, read):
        self._check()
        port = self.port
        owner = port.workspaces.issuer
        provider = "inventory" if self.job.scope else "wedrive"
        scope = SCOPES.get((read.provider, read.operation))
        if (
            not scope
            or read.provider != provider
            or read.audience != port.apis[provider]
            or read.person != self.session.person
            or read.revision != self.session.revision
        ):
            raise PermissionError("Unexpected read")
        if self.job.group and self.job.group.schedule is not None:
            if provider != "inventory" or self.job.delivery or self.job.joint:
                raise PermissionError("Unbound schedule")
            scope = portfolio.SCOPE
        if self.job.joint:
            if provider != "inventory" or not self.job.delivery:
                raise PermissionError("Unbound supply job")
            scope = supply.SCOPE
        # The issuer sees only the binding and a digest of the wire arguments.
        # The inventory quantity, raw file bytes and original document stay out.
        correlation = dict(
            session=self.session.ref,
            attempt=key(),
            request_sha256=read.fingerprint,
        )
        context = dict(
            **correlation,
            provider=provider,
            subject=read.subject,
            company=read.company,
            team=read.team,
            document=read.document,
            purpose=read.purpose,
            staff_revision=read.revision,
            arguments_sha256=sha(read.arguments.encode()),
            until=min(read.until, self.job.until),
        )
        mode = {"group_sha256": self.job.group.pin} if self.job.group else {}
        if self.job.delivery is not None:
            mode["delivery_sha256"] = self.job.delivery
        context.update(mode)
        if port.workspaces.sync is not None:
            # Give the owner a revocation handle, never a capability to grant.
            if self.job.scope:
                context["withdraw"] = {"inventory_scope": self.job.scope}
            else:
                with port.app.cv:
                    row, _, _ = port._source(self.session, self.job.run, None, None)
                    context["withdraw"] = {"drive_feed": row["feed"]}
        start = port.app.now()
        reply = owner._post(
            "/oauth2/token",
            dict(
                grant_type=EXCHANGE,
                requested_token_type=ACCESS,
                subject_token_type=ACCESS,
                subject_token=self.bearer,
                resource=read.audience,
                scope=scope,
                prytaneia_read=encode(context),
            ),
            self._check,
        )
        lifetime = reply.get("expires_in")
        token = reply.get("access_token")
        if (
            type(lifetime) is not int
            or not 0 < lifetime <= 60
            or start + lifetime > context["until"]
            or type(token) is not str
            or token in (self.bearer, self.session.token, owner._basic)
            or reply
            != dict(
                **correlation,
                **mode,
                access_token=token,
                token_type="Bearer",
                issued_token_type=ACCESS,
                resource=read.audience,
                scope=scope,
                expires_in=lifetime,
            )
        ):
            raise PermissionError("Unconfirmed read lease")
        if port.workspaces.sync is not None:
            port.workspaces.sync.refresh()
            self._check()
        self.last = correlation
        return Lease(read.fingerprint, token, start + lifetime, self._live)

    def witness(self, read, digest):
        if not self.last or self.last["request_sha256"] != read.fingerprint:
            raise PermissionError("Unbound inventory observation")
        if self.port.verifier is not None:
            proof = self.port.verifier.confirm(
                read,
                self.last,
                self._check,
                group=self.job.group,
                **({"delivery": self.job.delivery} if self.job.delivery else {}),
                **({"joint": True} if self.job.joint else {}),
            )
            self.port.workspaces.sync.refresh()
            self._check()
            return proof
        expected = dict(**self.last, response_sha256=digest)
        proof = self.port.workspaces.issuer._post(
            "/prytaneia/evidence", expected, self._check
        )
        if (
            set(proof) != set(expected) | {"revision", "valid_until"}
            or any(proof[k] != v for k, v in expected.items())
            or type(proof["revision"]) is not int
            or proof["revision"] <= 0
        ):
            raise PermissionError("Wrong source confirmation")
        return Evidence(
            read.fingerprint, digest, proof["revision"], proof["valid_until"]
        )


class ReadPort:
    """Temporary offers over existing, revocable drive and ERP grants.

    The operator approves a specific job revision. An employee can consume
    the offer once, never create one or change the declared source.
    """

    def __init__(
        self,
        workspaces,
        *,
        downloads,
        inventory_api,
        drive_api=WEWORK,
        ca_file=None,
        reviewer=None,
        verifier=None,
    ):
        if workspaces.reads is not None:
            raise ValueError("A read port is already installed")
        self.app = workspaces.app
        self.workspaces = workspaces
        self.reviewer = reviewer
        self.ca_file = ca_file
        self.apis = dict(inventory=inventory_api, wedrive=drive_api)
        self.downloads = WeDrive.destinations(drive_api, downloads)
        services = [
            origin(x)
            for x in (workspaces.issuer.issuer, *self.apis.values(), *self.downloads)
        ]
        if verifier is not None:
            owner = workspaces.issuer
            if (
                type(verifier) is not InventoryVerifier
                or workspaces.sync is None
                or verifier.resource != inventory_api
                or verifier.client_id == owner.client_id
                or verifier._secret_id == owner._secret_id
            ):
                raise ValueError("Require an independent inventory authority")
            services.append(origin(verifier.issuer))
        self.verifier = verifier
        if len(set(services)) != len(services):
            raise ValueError("Separate issuer, API and download services required")
        self._pending = {}
        workspaces.reads = self

    def _source(self, session, run, scope, item):
        a = self.app
        self.workspaces.require(session)
        r, f, folder, _ = a.drive._job(session.person, run, issuer=session.login)
        until = f["expires"]
        if scope is None:
            if item is not None or folder.mode != "directory":
                fail(400, "Expected one approved directory source")
            if (
                folder.userid
                != a.staff.source(
                    session.token, "wedrive", folder.company, folder.document
                )["subject"]
            ):
                fail()
            operation = "file" if r["remote"] else "directory"
        else:
            if self.workspaces.sync is not None and self.verifier is None:
                fail(503, "Independent inventory verifier required")
            w, g = a.erp._authorized(ident(scope))
            access = g.access
            if (
                w.login != session.login
                or type(item) is not Item
                or item.catalog != access.catalog
                or r["state"] != "complete"
                or not r["item"]
                or access.resource != item.resource
                or (access.organization, access.document, access.purpose)
                != (folder.company, folder.document, folder.purpose)
            ):
                fail()
            a.staff.source(
                session.token, "inventory", access.organization, access.document
            )
            until = min(until, access.expires)
            operation = "inventory"
        return r, operation, until

    def stock_plan(self, team, orders, *, review_scope=None):
        """Trusted host only. Independently authorize each member before using it."""
        return stock_plan(self, team, orders, review_scope=review_scope)

    def schedule_plan(self, team, orders):
        """An exact order set, including local dispatch consents, never sent as dates."""
        return stock_plan(self, team, orders, scheduling=True)

    def offer_stock(self, group, orders):
        """Install the whole approved set atomically. Reads stay independent."""
        with self.app.cv:
            if (
                type(group) is not Group
                or stock_plan(
                    self,
                    group.team,
                    orders,
                    review_scope=group.review_scope,
                    scheduling=group.schedule is not None,
                )
                != group
            ):
                fail(409, "Review the exact group again")
            prior = set(self._pending)
            try:
                return tuple(
                    self._offer(ref, run, scope=scope, item=item, group=group)
                    for ref, run, scope, item in orders
                )
            except BaseException:
                # Do not revive entries that expired or lost authorization.
                for handle in self._pending.keys() - prior:
                    del self._pending[handle]
                raise

    def offer(self, ref, run, *, scope=None, item=None, steps=None):
        """Trusted host only. The host supplies the sealed original and item."""
        return self._offer(ref, run, scope=scope, item=item, steps=steps)

    def _offer(self, ref, run, *, scope, item, steps=None, group=None):
        with self.app.cv:
            session = self.workspaces.for_host(ref)
            r, operation, until = self._source(session, run, scope, item)
            if steps is None:
                steps = 1 if scope else 64
                if operation == "file":
                    # A full-size file takes 63 data checkpoints, assembly and review.
                    remaining = r["bytes"] - r["progress"]
                    reads = (
                        max(1, (remaining + CHUNK - 1) // CHUNK)
                        if r["state"] == "read"
                        else 0
                    )
                    steps = reads + int(r["state"] != "inspect") + 1
            if (
                type(steps) is not int
                or not 1 <= steps <= MAX_PAGES
                or (scope and steps != 1)
            ):
                fail(400, "Invalid read budget")
            if scope is None and r["state"] not in ACTIVE:
                fail(409, "No active transfer")
            delivery = None
            joint = False
            if scope is not None:
                grant = self.app.erp._authorized(scope)[1]
                if grant.preview:
                    fail(409, "Preview already used")
                delivery = grant.delivery
                joint = grant.joint
                if delivery and (
                    group or not self.verifier or not self.workspaces.sync
                ):
                    fail(409, "Delivery requires its own witnessed, revocable preview")
            if group is not None:
                group.check(self.app, scope, run, item, r)
            job = Job(
                ref,
                run,
                r["revision"],
                operation,
                until,
                steps,
                scope,
                item,
                group,
                delivery,
                joint,
            )
            for handle, old in list(self._pending.items()):
                same = (old.session, old.run, old.scope) == (ref, run, scope)
                if self.app.now() >= old.until or (
                    same and old.revision != job.revision
                ):
                    self._pending.pop(handle)
                elif old == job:
                    return handle
                elif same:
                    fail(409, "An earlier offer is still pending")
            if len(self._pending) >= 1024:
                fail(429, "Pending read limit reached")
            handle = key()
            self._pending[handle] = job
            return handle

    def discard(self, ref):
        with self.app.cv:
            for handle, job in list(self._pending.items()):
                if job.session == ref:
                    self._pending.pop(handle)

    def check(self, session, job, *, initial):
        with self.app.cv:
            if session.ref != job.session or self.app.now() >= job.until:
                fail()
            r, _, until = self._source(session, job.run, job.scope, job.item)
            if job.group:
                job.group.check(self.app, job.scope, job.run, job.item, r)
            if (
                until != job.until
                or r["state"] in ("cancelled", "retired", "blocked")
                or initial
                and r["revision"] != job.revision
            ):
                fail(409, "Read authority changed")

    def jobs(self, session):
        with self.app.cv:
            self.workspaces.require(session)
            rows = []
            for handle, job in list(self._pending.items()):
                if job.session == session.ref:
                    try:
                        self.check(session, job, initial=True)
                    except Rejected:
                        self._pending.pop(handle)
                    else:
                        rows.append(job.view(handle))
            return dict(jobs=rows)

    def guard(self, session, result):
        with self.app.cv:
            self.workspaces.require(session)
            r, _, _, _ = self.app.drive._job(
                session.person, result["run"], issuer=session.login
            )
            if (
                r["state"] in ("cancelled", "retired", "blocked")
                or self.app.now() >= result["expires"]
            ):
                fail(409, "Read authority changed")
            if result["scope"]:
                self.app.erp._personal(session.person, result["scope"], session.login)

    def dispatch(self, session, bearer, op, data):
        if op == "workspace.jobs" and data == {}:
            return self.jobs(session)
        if (
            op != "workspace.read"
            or type(data) is not dict
            or set(data) not in ({"job"}, {"job", "accept_stock"})
        ):
            fail(400, "Expected one approved read")
        handle = ident(data["job"])
        with self.app.cv:
            job = self._pending.get(handle)
            if not job or job.session != session.ref:
                fail()
            if job.group:
                if data.get("accept_stock") != job.review(handle)["pin"]:
                    fail(409, "Confirm this stock review before reading")
            elif "accept_stock" in data:
                fail(400, "No stock review on this job")
            self._pending.pop(handle)
            self.check(session, job, initial=True)
        request = _Exchange(self, session, job, bearer)
        if job.scope is None:
            drive = WeDrive(
                request.issue,
                downloads=self.downloads,
                api=self.apis["wedrive"],
                ca_file=self.ca_file,
            )
            status = drive.resume(
                self.app,
                session.token,
                job.run,
                reviewer=self.reviewer,
                limit=job.steps,
                expected_revision=job.revision,
            )
            if status["error"]:
                fail(503, "Read interrupted. Inspect drive status")
        else:
            inventory = Inventory(
                request.issue,
                request.witness,
                api=self.apis["inventory"],
                independent=self.verifier is not None,
                ca_file=self.ca_file,
            )
            inventory.check(self.app, session.token, job.scope, job.run, job.item)
        self.check(session, job, initial=False)
        return job.view(handle)
