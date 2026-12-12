"""Local synthetic workbench. Delay reads and acknowledgments across selection changes."""

import argparse
import io
import json
import tempfile
import threading
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from qa_loopback import chromium, local_page
from office_authority import Office, Offline
from office_web import Server


def hold(page, button, op):
    # Only delay the first completion of the original operation. The HTTP
    # request still runs once and the upload still reads a real File.
    page.evaluate(
        """([id, op]) => {
        const node = document.getElementById(id);
        const click = node.onclick;
        node.onclick = function (...args) {
            node.onclick = click;
            window.commandFinished = click.apply(this, args);
            return window.commandFinished;
        };
        delete document.body.dataset.testing;
        function pending() {
            return new Promise(resolve => {
                window.unblock = resolve;
                document.body.dataset.testing = 'held';
            });
        }
        if (op === 'file') {
            const read = File.prototype.arrayBuffer;
            File.prototype.arrayBuffer = async function () {
                File.prototype.arrayBuffer = read;
                const bytes = await read.call(this);
                await pending();
                return bytes;
            };
        } else {
            const fetch = window.fetch;
            window.fetch = async (...args) => {
                const response = await fetch(...args);
                if (args[0] === '/api/' + op) {
                    window.fetch = fetch;
                    await pending();
                }
                return response;
            };
        }
    }""",
        [button, op],
    )
    page.click("#" + button)
    expect(page.locator("body")).to_have_attribute("data-testing", "held")


def release(page):
    page.evaluate("() => { window.unblock(); return window.commandFinished; }")


def browser_test(app, server, out):
    identities = app.seed(
        ["editor", "viewer"], {"atlas": ["editor"], "north": ["editor", "viewer"]}
    )
    docs = {}
    for label, project in (("one", "atlas"), ("two", "atlas"), ("three", "north")):
        doc = app.create("editor", project, label, label)["doc"]
        draft = app.draft(
            "editor", doc, io.BytesIO((label + "-only").encode()), None, "manual", label
        )["draft"]
        app.review("editor", doc, draft, label)
        app.publish("editor", doc, draft, None, label)
        docs[label] = doc
    observations = {}
    network = []
    errors = []
    start = f"http://127.0.0.1:{server.server_port}/"
    with sync_playwright() as pw:
        browser = chromium(pw)
        try:
            page = local_page(browser, start, errors, width=1200, seen=network)
            page.set_default_timeout(4000)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on(
                "console",
                lambda m: errors.append(m.type)
                if m.type in ("warning", "error")
                else None,
            )
            page.goto(start)
            page.fill("#token", identities["editor"])
            hold(page, "enter", "me")
            observations["one_identity_in_flight"] = page.is_disabled(
                "#token"
            ) and page.is_disabled("#enter")
            release(page)
            expect(page.locator("#who")).to_have_text("editor")
            expect(page.locator("#documents button")).to_have_count(2)

            def select(label):
                page.locator(f'#documents [data-doc-id="{docs[label]}"]').click()
                expect(page.locator("#doc")).to_have_value(docs[label])

            def upload():
                page.set_input_files(
                    "#upload",
                    {
                        "name": "synthetic.txt",
                        "mimeType": "text/plain",
                        "buffer": b"first destination only",
                    },
                )

            def drafts():
                return [
                    len([r for r in app.history("editor", d) if r["kind"] == "draft"])
                    for d in docs.values()
                ]

            select("one")
            upload()
            initial = drafts()
            hold(page, "makeDraft", "file")
            select("two")
            release(page)
            expect(page.locator("#earlier")).to_be_hidden()
            observations["interrupted_local_upload"] = {
                "posts": network.count("api/draft"),
                "draft_delta": [a - b for a, b in zip(drafts(), initial)],
                "file_discarded": not page.input_value("#upload"),
            }
            select("one")
            upload()
            initial = drafts()
            count = network.count("api/draft")
            hold(page, "makeDraft", "draft")
            select("two")
            release(page)
            expect(page.locator("#earlier")).to_be_visible()
            expect(page.locator("#earlier")).not_to_contain_text(docs["one"])
            page.click("#dismissEarlier")
            expect(page.locator("#earlier")).to_be_hidden()
            observations["ack_after_switch"] = {
                "posts": network.count("api/draft") - count,
                "draft_delta": [a - b for a, b in zip(drafts(), initial)],
                "old_reference_absent": not page.input_value("#v")
                and "draft" not in page.inner_text("#result"),
            }
            select("one")
            hold(page, "read", "read")
            page.select_option("#project", "north")
            expect(page.locator("#documents button")).to_have_count(1)
            select("three")
            release(page)
            observations["late_read_hidden"] = "one-only" not in page.inner_text(
                "#result"
            )
            page.select_option("#project", "atlas")
            select("one")
            hold(page, "read", "read")
            select("two")
            select("one")
            release(page)
            observations["round_trip_read_hidden"] = "one-only" not in page.inner_text(
                "#result"
            )
            select("one")
            hold(page, "read", "read")
            page.click("#hist")
            expect(page.locator("#result")).to_contain_text("parent")
            release(page)
            observations["latest_action_wins"] = "parent" in page.inner_text("#result")
            select("one")
            upload()
            hold(page, "makeDraft", "file")
            page.fill("#doc", docs["two"])
            release(page)
            observations["typed_document_clears_selection"] = all(
                not page.input_value("#" + id) for id in ("head", "v", "upload")
            )
            select("one")
            upload()
            count = network.count("api/draft")
            page.click("#makeDraft")
            expect(page.locator("#result")).to_contain_text('"draft"')
            page.click("#review")
            expect(page.locator("#result")).to_contain_text('"reviewed"')
            page.click("#publish")
            expect(page.locator("#result")).to_contain_text('"version"')
            page.click("#read")
            expect(page.locator("#result")).to_contain_text("first destination only")
            observations["authorized_publication"] = network.count(
                "api/draft"
            ) == count + 1 and [app.read("editor", d) for d in docs.values()] == [
                b"first destination only",
                b"two-only",
                b"three-only",
            ]
            page.fill("#title", "A pending file")
            hold(page, "create", "create")
            page.select_option("#project", "north")
            expect(page.locator("#documents button")).to_have_count(1)
            release(page)
            observations["creation_result_in_original_project"] = (
                len(app.listing("editor", "atlas")) == 3
                and len(app.listing("editor", "north")) == 1
                and page.input_value("#doc") == ""
                and page.input_value("#target") == ""
                and network.count("api/create") == 1
            )
            observations["browser"] = browser.version
            observations["errors"] = errors
        finally:
            browser.close()

    (out / "result.json").write_text(json.dumps(observations, indent=2) + "\n")
    print(json.dumps(observations))
    assert observations.pop("interrupted_local_upload") == dict(
        posts=0, draft_delta=[0, 0, 0], file_discarded=True
    )
    assert observations.pop("ack_after_switch") == dict(
        posts=1, draft_delta=[1, 0, 0], old_reference_absent=True
    )
    assert not observations.pop("errors")
    observations.pop("browser")
    assert all(value is True for value in observations.values())


def scenario(out):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as temp:
        app = Office(Path(temp) / "office", engine=Offline(), workers=1)
        try:
            with Server(0, app) as server:
                thread = threading.Thread(
                    target=server.serve_forever, args=(0.02,), daemon=True
                )
                thread.start()
                try:
                    browser_test(app, server, out)
                finally:
                    server.shutdown()
                    thread.join(2)
        finally:
            app.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.resolve().is_relative_to(Path(__file__).resolve().parent):
        parser.error("Use a new directory outside this checkout")
    scenario(args.out)
