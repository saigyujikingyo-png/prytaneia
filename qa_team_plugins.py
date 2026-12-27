"""Bundled connectors for the isolated team rehearsal only.

All provider claims and the ERP transport are synthetic. A local, digest-pinned
copy of AegisCore's employee MCP handles discovery and calls. Only its fixed,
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

ERP_FILES = {
    "client.py": "c8638861ebaca48ee6d443da7774b3ca167b7523846fb4ed7eb5cf124496c87f",
    "catalog.py": "c7658dc9dabcc68c9e234260dc7a8051eed0f4ce658e83fecf66ea25eb56ec1a",
    "discovery.py": "ff994030b2ab748fda8cee55b0b9cffdc14094ebd17baf00247137a593f16980",
    "server.py": "730e2ff70778b4567251f83faedc7fa61f96f12b4feea7c786c6a77057b9cdb8",
    "cli.py": "f0f94cdc04a7815a548f7d4e9189441bae79f99f005045ca19cee0b6008d2911",
}
WE_FILES = {
    **FILES,
    "message_handler.py": "7273f4190c198439f33a8322026515cf94bcc6f15a9035c966c7d3aa8a838042",
}


def installed(root):
    """Only a private administrator-selected installation, never an uploaded path."""
    root = Path(root)
    if not root.is_absolute() or root.is_symlink() or root != root.resolve():
        raise ValueError("Expected a fixed absolute connector directory")
    erp, sdk = root / "erp", root / "site"
    for folder, selected in ((erp, ERP_FILES), (sdk / "aibot", WE_FILES)):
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
            or mcp.SERVER_VERSION != "0.5.0"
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

    def __init__(self, a, plugins, stock=None):
        self.a, self.stock = a, stock
        self.mcp, self.sdk = installed(plugins)
        if (Path(plugins) / "sorter").is_dir():
            from office_sorter import Sorter

            a.local_sorter = Sorter(Path(plugins) / "sorter")
        self.plugin, self.wecom = self.mcp.SERVER_VERSION, "1.0.1"
        self.online = True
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

    def _unique(self):
        for rows, field in (
            (self.members, "user"),
            (self.employees, "user"),
            (self.employees, "account"),
        ):
            ids = [getattr(row, field) for row in rows.values()]
            if len(set(ids)) != len(ids):
                fail(403)

    def inspect(self, session):
        if not self.online:
            raise OSError("Synthetic provider offline")
        self._unique()
        return self.members.get(session.person), self.employees.get(session.person)

    def assignment(self):
        """Issue a fresh capture permit for the same synthetic member used by ERP."""
        from office_wecom import Assignment

        current = self.members["qa"]

        def check():
            self._unique()
            return (
                current == self.members.get("qa")
                and current.user == OWNER
                and current.tenant == self.tenant
                and current.issuer == self.directory
                and current.person == "qa"
                and current.verified is True
                and self.online
            )

        return Assignment(
            "qa",
            current.project,
            self.a.staff.state("qa")["revision"],
            min(current.expires, int(self.a.now()) + 300),
            True,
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
        channel.bindings = {OWNER: self.assignment()}
        channel.bind(client)
        for frame in frames:
            transport._handle_frame(frame)
            await asyncio.wait_for(client.wait_for_complete(), 3)
        return received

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
