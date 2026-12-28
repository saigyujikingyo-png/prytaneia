"""Bundled connectors for the isolated team rehearsal only.

All provider claims and the ERP transport are synthetic. A local, digest-pinned
copy of Hestia ERP employee MCP handles discovery and calls. Only its fixed,
read-only capability names can reach the in-process provider. No site endpoint.
"""

import importlib
from importlib.metadata import version
import io
import json
from pathlib import Path
import secrets
import sys

from central import encode, Rejected
from office_files import fail, sha
from office_library import project_role, COMPANIES
from office_links import Member, Employee
from qa_office_pipelines import TEAM
from qa_wecom_inbox import OWNER, BOT, bot
from qa_wecom_receipts import FILES

from office_plugin_bundle import TRUST

WE_FILES = {
    **FILES,
    "message_handler.py": "7273f4190c198439f33a8322026515cf94bcc6f15a9035c966c7d3aa8a838042",
}


def installed(root):
    """Only a private administrator-selected installation, never an uploaded path."""
    root = Path(root)
    if not root.is_absolute() or root.is_symlink() or root != root.resolve():
        raise ValueError("Expected a fixed absolute connector directory")
    if not TRUST:
        raise ValueError("The locally installed verification policy is required")
    _, release, pins = TRUST
    erp, sdk = root / "erp", root / "site"
    for folder, selected in ((erp, pins), (sdk / "aibot", WE_FILES)):
        if folder.resolve() != folder:
            raise ValueError("Connector directory changed")
        for name, expected in selected.items():
            file = folder / name
            if (
                not file.is_file()
                or file.is_symlink()
                or sha(file.read_bytes()) != expected
            ):
                raise ValueError("Installed connector mismatch " + name)
    # Shipped MCP modules use top-level imports and must come from this bundle.
    for name in ("catalog", "discovery", "client", "server"):
        if name in sys.modules and Path(
            getattr(sys.modules[name], "__file__", "") or ""
        ) != erp / (name + ".py"):
            raise ValueError("Ambiguous MCP module")
    before = sys.path[:]
    sys.path[:0] = [str(erp), str(sdk)]
    try:
        mcp = importlib.import_module("server")
        wecom = importlib.import_module("aibot")
        if (
            Path(wecom.__file__).parent != sdk / "aibot"
            or version("wecom-aibot-python-sdk") != "1.0.1"
            or mcp.SERVER_VERSION != release
        ):
            raise ValueError("Unexpected provider version")
        return mcp, wecom
    finally:
        sys.path[:] = before


def _evidence(view, organization, company):
    if (
        organization == company
        and view.get("view") == "inventory.available"
        and view.get("status") == "observed"
        and view.get("preview_only") is True
        and view.get("data")
        and view["data"].get("unit") == "kg"
        and view["data"].get("review_required") is False
    ):
        return dict(status="ok", unit="kg", quantity=view["data"]["quantity"])
    return dict(status="review")


def _capability(name, tool):
    return dict(
        name=name,
        tool_name=tool,
        mode="read",
        description="核对本人的合成岗位",
        input_schema=dict(
            type="object", properties={}, required=[], additionalProperties=False
        ),
        output_schema=dict(type="object", additionalProperties=True),
    )


class Directory:
    directory = "synthetic-wecom"
    tenant = "synthetic-company"
    erp = "synthetic-erp"

    def __init__(self, a, plugins, stock=None, *, use_sorter=True):
        self.a, self.stock = a, stock
        self.mcp, self.sdk = installed(plugins)
        if use_sorter and (Path(plugins) / "sorter").is_dir():
            from office_sorter import Sorter

            a.local_sorter = Sorter(Path(plugins) / "sorter")
        self.plugin, self.wecom = self.mcp.SERVER_VERSION, "1.0.1"
        self.online = True
        # Fictional, role-scoped grants supplied by this fixture's ERP issuer.
        both = frozenset({"stock", "transit", "production", "status"})
        self.read_grants = {"qa": both, "editor": both, "viewer": frozenset({"stock"}),
                            "manager": frozenset({"stock"})}
        self.members, self.employees = {}, {}
        self.calls = 0
        for actor in TEAM:
            for project, company in COMPANIES.items():
                try:
                    project_role(a, actor, project)
                except Rejected:
                    continue
                user = OWNER if actor == "qa" else "sample-" + actor
                end = int(a.now()) + 3600
                self.members[actor] = Member(
                    self.directory, self.tenant, user, actor, project, 1, end, True
                )
                self.employees[actor] = Employee(
                    self.erp,
                    self.tenant,
                    user,
                    actor,
                    "syn-" + actor,
                    company,
                    2,
                    1,
                    end,
                    True,
                )
        self._unique()
        # These fixtures independently model verified direct conversations.
        # Having a directory entry or an ERP link alone is insufficient.
        from office_reminders import DirectChat

        self.chats = {
            actor: DirectChat(member, BOT, "single", 1, member.expires, True)
            for actor in ("qa", "clerk", "planner", "editor", "buyer", "lead")
            if (member := self.members.get(actor)) is not None
        }

    def chat(self, actor):
        if not self.online:
            raise OSError("Synthetic provider offline")
        return self.chats.get(actor)

    def _unique(self):
        for rows, field in (
            (self.members, "user"),
            (self.employees, "user"),
            (self.employees, "account"),
        ):
            ids = [getattr(row, field) for row in rows.values()]
            if len(set(ids)) != len(ids):
                fail(403)

    def recipient(self, actor):
        """Local corporate identity only. No chat ID supplied by the desk."""
        if not self.online:
            raise OSError("Synthetic provider offline")
        member = self.members.get(actor)
        if (
            actor not in TEAM
            or type(member) is not Member
            or member.user != (OWNER if actor == "qa" else "sample-" + actor)
            or member.person != actor
            or member.issuer != self.directory
            or member.tenant != self.tenant
            or member.verified is not True
            or any(
                type(row) is not Member
                or type(row.user) is not str
                or (key != actor and row.user.casefold() == member.user.casefold())
                for key, row in self.members.items()
            )
        ):
            fail(403)
        return member

    def inspect(self, session):
        if not self.online:
            raise OSError("Synthetic provider offline")
        self._unique()
        return self.members.get(session.person), self.employees.get(session.person)

    def assignment(self, actor="qa"):
        """A verified chat can ask for today's desk. Only the fixture custodian can deposit."""
        from office_wecom import Assignment
        from office_reminders import verified_chat

        with self.a.cv:
            chat = verified_chat(self, actor, BOT, self.a.now())
            state = self.a.staff.state(actor)
            if not state or not state["active"]:
                fail(403)

        def check():
            return chat == verified_chat(self, actor, BOT, self.a.now())

        return Assignment(
            actor,
            chat.member.project,
            state["revision"],
            min(chat.expires, chat.member.expires, int(self.a.now()) + 300),
            actor == "qa",
            check,
        )

    async def messages(self, frames):
        """Real SDK emitter, router, queue, stream and ACK. No connection is opened."""
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import Mock

        client = self.sdk.WSClient(
            self.sdk.WSClientOptions(
                bot_id=BOT,
                secret=secrets.token_hex(32),
                logger=Mock(),
                max_reconnect_attempts=0,
            )
        )
        transport = client._ws_manager
        received = []

        async def send(raw):
            packet = json.loads(raw)
            received.append(packet["headers"]["req_id"])
            asyncio.get_running_loop().call_soon(
                transport._handle_frame,
                dict(headers=dict(packet["headers"]), errcode=0),
            )

        transport._ws = SimpleNamespace(open=True, send=send)
        channel = bot(self.a)
        channel.bindings = {}
        for actor in TEAM:
            try:
                with self.a.cv:
                    assignment = self.assignment(actor)
                    channel.bindings[self.recipient(actor).user] = assignment
            except (Rejected, OSError):
                continue
        channel.bind(client)
        for frame in frames:
            transport._handle_frame(frame)
            await asyncio.wait_for(client.wait_for_complete(), 3)
        return received

    def employee_read(self, session, employee, intent):
        """Synthetic exercise only. No connection to a real supplier or business system."""
        from office_business_scope import TITLES

        captured = self.inspect(session)
        basis = self.read_grants.get(session.person, frozenset())
        if captured[1] != employee or intent.kind not in basis:
            fail(403)
        end = min(session.expires, employee.expires, captured[0].expires, self.a.now() + 40)
        companies = ("PRK", "JB") if intent.coverage == "BOTH" else (intent.coverage,)
        rows, groups = [], []
        for company in companies:
            prefix = TITLES[company] + " " + company + " · "
            sample = {
                "stock": ("SYN-42", "合成样品 SYN-42 可用 " + ("9" if company == "JB" else "6") + " kg"),
                "transit": ("SYN-42", "合成样品 SYN-42 · 采购已下单，尚无发运依据"),
                "production": ("SYN-42", "合成工单 JB-WO-204901-001 · 生产中"),
                "status": (company + "-PO-204901-001", "合成采购单 " + company + "-PO-204901-001 · 已确认"),
            }[intent.kind]
            state, facts = "empty", []
            if intent.kind == "production" and company == "PRK":
                state = "inactive"
                message = "生产工单仅在乙公司启用"
            elif (not intent.query or intent.query.upper() == sample[0] or
                  (intent.kind == "production" and intent.query.upper() == "JB-WO-204901-001")):
                message = sample[1]
                state = "ready"
                qty = "9" if company == "JB" else "6"
                facts = [{
                    "stock": dict(product=company + "-SYN", model="SYN-42", sku=company + "-SYN-42",
                                  spec="1 kg/袋", package="袋", warehouse="成品仓", store=company + "-FG",
                                  batch="000042", balance=qty, available=qty, unit="kg", total=qty),
                    "transit": dict(number=company + "-PO-204901-001", line="1", sku=company + "-SYN-42",
                                    spec="1 kg/袋", outstanding="7.5", unit="kg", expected="未填"),
                    "production": dict(number="JB-WO-204901-001", spec="1 kg/袋", stage="生产中"),
                    "status": dict(category="采购单", number=company + "-PO-204901-001", status="已确认"),
                }[intent.kind]]
            else:
                message = "演练样例未覆盖，不能据此判断实际情况"
            rows.append(prefix + message)
            groups.append(dict(company=company, rows=facts, state=state))
        def verify():
            if (self.a.now() >= end or captured != self.inspect(session)
                    or basis != self.read_grants.get(session.person)):
                fail(409)
        return dict(source="exercise", text="\n".join(rows), validUntil=end,
                    table=dict(schema="hestia.rows/1", coverage=intent.coverage,
                               kind=intent.kind, groups=groups)), verify

    def read(self, session, employee):
        a = self.a
        captured = self.inspect(session)
        if captured[1] != employee:
            fail(409)
        now = a.now()
        ceiling = min(session.expires, employee.expires, captured[0].expires, now + 45)
        role = project_role(a, session.person, captured[0].project)
        cap = [_capability("employee.context.current", "employee_context_current")]
        # One-use capability supplied by the independent local provider.
        ticket = "eag." + secrets.token_urlsafe(32)
        self.calls += 1
        catalog = dict(
            capabilities=cap,
            session_id=secrets.token_hex(16),
            company_code=employee.company,
            company_context_version=employee.revision,
        )

        def verify():
            if a.now() >= ceiling or self.inspect(session) != captured:
                fail(409)

        def open_synthetic(req, *, timeout):
            verify()
            if req.get_header(
                "Authorization"
            ) != "Bearer " + ticket or not req.full_url.startswith(
                "http://127.0.0.1:18823/api/employee-agent/"
            ):
                fail(403)
            if (
                req.get_method() == "GET"
                and req.selector == "/api/employee-agent/capabilities"
            ):
                return io.BytesIO(encode(catalog).encode())
            if (
                req.get_method() != "POST"
                or req.selector != "/api/employee-agent/invoke"
                or json.loads(req.data)
                != dict(capability_name="employee.context.current", arguments={})
            ):
                fail(403)
            payload = dict(
                current_company=dict(
                    company_code=employee.company,
                    company_name="合成" + employee.company,
                ),
                role_names=[role],
                company_context_version=employee.revision,
            )
            return io.BytesIO(
                encode(
                    dict(capability="employee.context.current", result=payload)
                ).encode()
            )

        agent = self.mcp.EmployeeAgentClient(
            base_url="http://127.0.0.1:18823",
            session_token=ticket,
            open_url=open_synthetic,
        )

        def rpc(method, **params):
            r = self.mcp._response(
                dict(jsonrpc="2.0", id=1, method=method, params=params), client=agent
            )
            if (
                not r
                or r.get("error")
                or "result" not in r
                or r["result"].get("isError")
            ):
                fail(503)
            return r["result"]

        info = json.loads(
            rpc("resources/read", uri="aegiscore://employee/context")["contents"][0][
                "text"
            ]
        )
        if (
            info["company_code"] != employee.company
            or info["role_names"] != [role]
            or info["company_context_version"] != employee.revision
        ):
            fail(409)
        tools = rpc("tools/list")["tools"]
        if [x["name"] for x in tools] != ["employee_context_current"]:
            fail(403)
        context = rpc(
            "tools/call",
            name="employee_context_current",
            arguments={},
            _meta={self.mcp.REVISION_KEY: info["revision"]},
        )["structuredContent"]["result"]
        if context["current_company"]["company_code"] != employee.company or context[
            "role_names"
        ] != [role]:
            fail(409)
        result = dict(
            company=employee.company,
            role=role,
            revision=info["revision"],
            account="verified",
            validUntil=ceiling,
            inventory=None,
        )
        # Inventory evidence needs its own purpose-bound grant even with working MCP.
        if self.stock and session.person == "qa":
            try:
                checked = a.erp.read(session.person, self.stock(), session.login)
            except (OSError, Rejected):
                result["inventory"] = dict(status="unavailable")
            else:
                view = checked.body
                result["inventory"] = _evidence(
                    view, checked.grant.access.organization, employee.company
                )
                result["validUntil"] = min(ceiling, view["valid_until"])

                def guard():
                    verify()
                    a.erp.guard(session.person, session.login, checked)

                return result, guard
        return result, verify
