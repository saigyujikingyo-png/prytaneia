"""Rehearse the administrator-installed Hestia AI bundle with temporary synthetic people.
All requests are sent to our own loopback TLS server. Public HTTP, external delivery
and language models stay off. The test emits timings and counters only.
"""

import argparse
from http.client import HTTPSConnection
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_browser import LAB, render
from office_forms import checksum
from office_plugin_bundle import failures
from qa_form_examples import book, ONE
from qa_team_check import audit, rehearse
from qa_team_vault import vault
from office_storage import filehash
from test_team_vault import connected
from test_office_form_desk import register, item


def timed(client, actor):
    profile = client.profiles[actor]

    def request(**fields):
        conn = HTTPSConnection(
            "127.0.0.1", profile["port"], context=client.ctx, timeout=75
        )
        try:
            conn.request(
                "POST",
                "/desk/team",
                body=encode(fields).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + profile["session"],
                },
            )
            result = conn.getresponse()
            if result.status != 200:
                raise ValueError("Unexpected lab response")
            return json.loads(result.read())
        finally:
            conn.close()

    return request


def browser(request):
    assert request(
        op="form.tool.web",
        mode="public",
        url="https://www.chromium.org/",
        find="",
        follow=None,
    ) == dict(status="disabled")
    begin = monotonic()
    result = request(
        op="form.tool.web", mode="exercise", url=LAB, find="阴凉", follow="search"
    )
    assert result["status"] == "synthetic_reference" and result["harness"] == "codex", (
        result["status"]
    )
    assert not result["authoritative"] and not result["uploads"]
    pages = result["pages"]
    assert [page["url"] for page in pages] == [LAB, LAB + "technical", LAB + "safety"]
    assert len(result["matches"]) == 1 and result["matches"][0]["page"] == 3
    assert "阴凉" in result["matches"][0]["text"]
    assert result["steps"] == [
        "hestia_browser_" + part
        for part in ("open", "find", "follow", "find", "follow", "find")
    ]
    return dict(
        pages=len(pages),
        matches=len(result["matches"]),
        tools=result["steps"],
        elapsed_ms=round(1000 * (monotonic() - begin)),
    )


def example(plugins, manifest):
    if not __debug__:
        raise RuntimeError("Checks require assertions")
    plugins = plugins.resolve(strict=True)
    manifest = manifest.resolve(strict=True)
    assert not failures(plugins, manifest.read_text("utf-8"))
    inert = render(
        plugins / "browser",
        LAB,
        """<!doctype html><title>资料</title>
        <main><p>正文</p><span hidden>隐含</span><div style="opacity:0">隐含</div>
        <form><p>隐含</p></form><script>document.body.innerText="隐含"</script>
        <a href="/ok">继续</a><a href="https://outside.invalid">站外</a></main>""",
    )
    assert (
        "正文" in inert["text"]
        and "隐含" not in str(inert)
        and inert["links"] == [dict(label="继续", url=LAB + "ok")]
    )
    actor = "clerk"
    with TemporaryDirectory() as temp:
        path = Path(temp) / "lab"
        archive = Path(temp) / "backup"
        opts = dict(plugins=plugins, plugin_manifest=manifest)
        with vault(path, backup_to=archive, **opts) as lab:
            client = connected(lab)
            req = timed(client, actor)
            state = req(op="form.tool.status")
            assert state["web"]["runtime"] == "codex" and not state["web"]["public"]
            assert state["capabilities"] == dict(
                browser="limited",
                mail="limited",
                tables="ready",
                ocr="ready",
                documents="ready",
            )
            assert req(op="form.source")["status"] == "unknown_not_clear"
            template = req(**register(book(), ONE))["id"]
            manual = req(op="form.fill", item=item(template), nonce="offline")
            assert manual["status"] == "verified_private_draft"
            req(**client.prepare(actor, dict(kind="link")))
            fact = req(op="form.source")
            assert fact["status"] == "verified_source"
            action = dict(
                op="form.fill", item=item(template, pin=fact["pin"]), nonce="authorised"
            )
            start = monotonic()
            receipt = req(op="form.execute", action=action)
            view = req(op="form.inspect", item=receipt["result"]["id"])
            elapsed = round(1000 * (monotonic() - start), 2)
            assert (
                view["status"] == "verified_private_draft"
                and view["inputs"][-1]["value"] == "30800.00"
            )
            assert (
                req(op="form.resolve", nonce=action["nonce"], pin=checksum(action))
                == receipt
            )
            start = monotonic()
            page = req(op="form.tool.preview", digest=view["digest"], item=view["id"])
            preview_ms = round(1000 * (monotonic() - start))
            assert (
                page["status"] == "private_preview"
                and page["firstPage"]
                and "30,800.00" in page["pages"][0]["text"]
            )
            pending = req(op="form.sales")
            assert pending["status"] == "pending"
            # One desk has no company membership at all. The other eight
            # have no matching grant. None learns of the open event.
            assert len(client.profiles) == 10
            for person in client.profiles:
                if person == actor:
                    continue
                if person == "bookkeeper":
                    client.request(person, dict(op="form.sales"), 404)
                    continue
                other = client.request(person, dict(op="form.sales"))
                assert (
                    other["status"] != "pending"
                    and "key" not in other
                    and "quantity" not in other
                )
            owner = lab.lab.team.forms.provider
            owner.advance("JB", reversal="rearranged")
            outcome = req(op="form.sales")
            assert (
                outcome["status"] == "settled"
                and pending["key"] == outcome["key"]
                and pending["revision"] != outcome["revision"]
            )
            owner.online = False
            assert req(op="form.sales")["status"] == "unknown_not_clear"
            owner.online = True
            req(**client.prepare(actor, dict(kind="unlink")))
            assert req(op="form.inspect", item=view["id"])["status"] in (
                "deny_and_hide",
                "unknown_not_clear",
            )
            assert (
                req(op="form.inspect", item=manual["id"])["status"]
                == "verified_private_draft"
            )
            proof = browser(req)
        check = audit(path)
        restored = rehearse(archive, filehash(archive / "manifest.json"))
        assert restored["fenced"] and check["objects"] == restored["objects"] >= 2
        with vault(
            path, resume=True, disabled=("browser", "ocr", "codex"), **opts
        ) as lab:
            req = timed(connected(lab), actor)
            assert req(op="form.tool.status")["capabilities"]["browser"] == "disabled"
            assert (
                req(op="form.tool.web", mode="exercise", url=LAB, find="", follow=None)[
                    "status"
                ]
                == "disabled"
            )
            assert (
                req(op="form.inspect", item=manual["id"])["status"]
                == "verified_private_draft"
            )
        return dict(
            synthetic=True,
            source="fixture",
            production=False,
            externalDelivery=False,
            backend_fill_to_read_ms=elapsed,
            print_conversion_ms=preview_ms,
            amount="30800.00",
            same_template=True,
            nonmanual_fields=["customer", "unit_price", "date"],
            other_desks_pending=0,
            witnesses=len(client.profiles),
            read_only_followup="settled",
            browser=proof,
            prior_copy_after_disable=True,
            restored_objects=restored["objects"],
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--plugins", type=Path, required=True)
    parser.add_argument("--plugin-manifest", type=Path, required=True)
    args = parser.parse_args()
    print(encode(example(args.plugins, args.plugin_manifest)))
