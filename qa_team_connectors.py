"""Exercise the installed SDK and employee MCP against a synthetic, offline owner."""

import asyncio
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import Rejected, encode
from office_library import inbox
from qa_backend import require
from qa_inventory_delivery import SIGNERS
from qa_pipeline_inputs import preview
from qa_team_lab import laboratory
from qa_team_vault import vault
from qa_wecom_inbox import message
from test_team_office import Client
from test_team_vault import connected


def full(bundle, root):
    with laboratory(root, plugins=bundle) as f:
        c = Client(root)
        gate = f.lab.team.links
        directory = gate.owner
        responses = {
            actor: c.home(actor)["connection"]["state"] for actor in c.profiles
        }
        require(list(responses.values()).count("ready") == 9, "Wrong employee scope")
        require(
            responses["bookkeeper"] == "unassigned",
            "An unassigned person acquired an account",
        )
        ask = dict(op="connection")
        c.request("qa", ask, 403)
        for actor in ("qa", "editor", "viewer"):
            link = c.prepare(actor, dict(kind="link"))
            ack = c.request(actor, link)
            require(c.request(actor, link) == ack, "Duplicate link")
            require(
                c.request(actor, dict(op="receipt", id=link["id"], pin=link["pin"]))
                == ack,
                "Missing evidence",
            )
        other = c.request("editor", ask)
        require(
            other["company"] == "PRK" and other["inventory"] is None, "Wrong company"
        )
        require(
            c.request("viewer", ask)["inventory"] is None,
            "Upstream details visible to sales",
        )
        read = c.request("qa", ask)
        require(
            read["inventory"] == dict(quantity="9", unit="kg", status="ok"),
            "Unexpected stock",
        )
        require(
            read["revision"] != c.request("qa", ask)["revision"], "No fresh capability"
        )
        require(
            not any(
                w in encode(read)
                for w in ("LOT-", "member1", "eag.", "token", "sample-")
            ),
            "Overshare",
        )
        a = f.a
        frame = message("official-inbox", "/上交 合成选交.txt\n人工指定交接")
        group = message("group", "/上交 反例.txt\n不接收")
        group["body"]["chattype"] = "group"
        prior = len(inbox(a, "qa"))
        require(
            asyncio.run(directory.messages([group, frame, frame]))
            == [frame["headers"]["req_id"]],
            "Incorrect WeCom event ownership or repeated reply",
        )
        require(len(inbox(a, "qa")) == prior + 1, "Incorrect import")
        membership = directory.assignment()
        before = directory.members["qa"]
        directory.members["qa"] = replace(before, generation=2)
        c.request("qa", ask, 409)
        try:
            membership.require(a, archive=True)
        except Rejected:
            pass
        else:
            raise AssertionError("Old corporate identity authorized a new deposit")
        directory.members["qa"] = before
        original = directory.employees["qa"]
        directory.employees["qa"] = replace(original, company="PRK")
        c.request("qa", ask, 403)
        directory.employees["qa"] = original
        directory.online = False
        c.request("qa", ask, 503)
        directory.online = True
        who = f.lab.team.authenticate(c.profiles["qa"]["session"], False, None)
        _, hold = gate.query(who, ask)
        directory.employees["qa"] = replace(original, generation=2)
        try:
            gate.guard(who, hold)
        except Rejected:
            pass
        else:
            raise AssertionError("Loss of authority after read")
        directory.employees["qa"] = original

        from qa_team_plugins import _evidence
        from office_erp import request, read_body, fixture_reply, Sample

        projected = a.erp.read("qa", f.scope, who.login)
        sample = Sample(
            projected.grant.access,
            3,
            encode(dict(quantity="0", unit="kg", review_required=False)),
            "ok",
        )
        q = request(f.scope, sample)
        zero = _evidence(
            dict(read_body(fixture_reply(q, sample), q, sample), preview_only=True),
            "JB",
            "JB",
        )
        require(
            zero == dict(quantity="0", unit="kg", status="ok"),
            "Zero is an explicit value",
        )
        f.owner.book.change(
            encode(
                preview("0", company_code="JB", buckets=[], matched_bucket_count=0)
            ).encode()
        )
        f.assign()
        for signer in SIGNERS:
            f.consent(signer)
        f.read()
        missing = c.request("qa", ask)
        require(
            missing["inventory"] == dict(status="review"),
            "Missing buckets cannot establish zero",
        )
        f.owner.withdraw()
        absent = c.request("qa", ask)
        require(
            absent["inventory"] == {"status": "unavailable"},
            "Lost grant must not imply zero",
        )
        c.request("qa", c.prepare("qa", dict(kind="unlink")))
        c.request("qa", ask, 403)
        return dict(
            staff=len(c.profiles),
            unassigned=1,
            cross_company="denied",
            revoked="denied",
            posts="none",
            SDK=directory.wecom,
            MCP=directory.plugin,
            private_intake="one",
            availability=[
                read["inventory"]["quantity"],
                zero["quantity"],
                missing["inventory"]["status"],
                absent["inventory"]["status"],
            ],
        )


def restart(bundle, root):
    with vault(root, plugins=bundle, samples=True) as f:
        c = connected(f)
        command = c.prepare("qa", dict(kind="link"))
        ack = c.request("qa", command)
        version = c.publish("合成资料")
    with vault(root, resume=True, plugins=bundle) as f:
        prior = c.profiles["qa"]
        prior["port"] = f.lab.server_port
        c.request("qa", {}, 401, "session")
        c = connected(f)
        require(
            c.home("qa")["connection"]["state"] == "linked", "Missing corporate link"
        )
        require(c.request("qa", dict(op="connection"))["company"] == "JB", "Reconnect")
        check = c.request(
            "qa", dict(op="receipt", id=command["id"], pin=command["pin"])
        )
        require(check == ack, "Lost receipt")
        require(
            c.request("viewer", dict(op="view", **version))["text"] == "合成资料",
            "Wrong original",
        )
        return dict(preference=True, original=True, ack=True, old_session="rejected")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        root = Path(folder)
        bundle = Path(sys.argv[1])
        print(
            encode(
                dict(
                    synthetic=True,
                    direct=full(bundle, root / "team"),
                    resume=restart(bundle, root / "vault"),
                )
            )
        )
