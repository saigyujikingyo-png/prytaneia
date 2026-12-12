"""Optional real browser acceptance. No tokens or document bodies written to evidence."""

import argparse
import hashlib
import json
import tempfile
import threading
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

from qa_loopback import chromium, local_page
from office_authority import Office
from office_web import Server, demo_seed


def inbox_walk(app, page, out):
    """Generate long synthetic history and exercise it through a live browser session."""
    doc = page.locator("#doc").input_value()
    version = page.locator("#head").input_value()
    for n in range(6):
        app.follow_field("alice", doc, "delivery", "alice", 3600, 32, f"sales{n}")
    event = 0
    for n in range(19):
        event = app.set_field(
            "alice",
            doc,
            "delivery",
            version,
            f"<i>试算</i> · 修订 {n}",
            event,
            f"new{n}",
        )["event"]
    page.locator("#latestMail").click()
    rows = page.locator("#result .mail-entry")
    updates = page.locator("#result .mail-entry:not(.expired)")
    expect(rows).to_have_count(20)
    expect(updates).to_have_count(6)
    expect(updates.first).to_contain_text("<i>试算</i> · 修订 18")
    expect(page.locator("#result i")).to_have_count(0)
    expect(page.locator("#result")).not_to_contain_text("修订 17")
    page.locator("#result").scroll_into_view_if_needed()
    page.screenshot(path=str(out / "inbox.png"))
    receipts = []
    pages = 0
    while True:
        pages += 1
        assert pages <= 6
        receipts += page.locator("#result .mail-entry small").all_text_contents()
        if not page.locator("#olderMail").is_visible():
            break
        page.locator("#olderMail").click()
        expect(page.locator("#olderMail")).to_be_enabled()
        expect(rows).to_have_count(20 if pages < 5 else 15)
    ids = [int(r.split("#")[1].split()[0]) for r in receipts]
    assert len(ids) == 115 and ids == sorted(set(ids), reverse=True)
    app.set_field("alice", doc, "delivery", version, None, event, "withdraw")
    page.locator("#latestMail").click()
    expect(page.locator("#mailStatus")).to_contain_text("本页有效 0 条")
    expect(updates).to_have_count(0)
    expect(page.locator("#result")).not_to_contain_text("修订 18")
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#mailPager").scroll_into_view_if_needed()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(out / "inbox-mobile.png"))
    return {"pages": pages, "unique": len(ids), "six_current_then_withdrawn": True}


def main(out):
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        app = Office(Path(tmp) / "office")
        try:
            tokens = demo_seed(app)
            with Server(0, app) as s, sync_playwright() as pw:
                t = threading.Thread(
                    target=s.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True
                )
                t.start()
                browser = chromium(pw)
                report = {
                    "browser": browser.version,
                    "transport": "loopback",
                    "steps": [],
                    "screens": [],
                }
                errors = []
                url = f"http://127.0.0.1:{s.server_port}/"
                page = local_page(browser, url, errors)
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on(
                    "console",
                    lambda m: errors.append(m.text) if m.type == "error" else None,
                )
                try:
                    page.goto(url)
                    expect(page).to_have_title("Galatea Office · 工作台")
                    page.locator("#token").fill(tokens["alice"])
                    page.locator("#enter").click()
                    expect(page.locator("#who")).to_have_text("alice")
                    page.locator("#title").fill("采购计划 · 合成示例")
                    page.locator("#create").click()
                    expect(page.locator("#documents button")).to_have_text(
                        "采购计划 · 合成示例"
                    )
                    page.locator("#upload").set_input_files(
                        {
                            "name": "approved.txt",
                            "mimeType": "text/plain",
                            "buffer": "交期为周四。".encode(),
                        }
                    )
                    page.locator("#makeDraft").click()
                    expect(page.locator("#result")).to_contain_text('"draft"')
                    page.locator("#review").click()
                    expect(page.locator("#result")).to_contain_text('"reviewed"')
                    page.locator("#publish").click()
                    expect(page.locator("#result")).to_contain_text('"version"')
                    page.locator("#read").click()
                    expect(page.locator("#result")).to_contain_text("交期为周四")
                    report["steps"] += [
                        "page identity",
                        "authenticated login",
                        "create document",
                        "upload draft",
                        "review",
                        "publish",
                        "current read",
                    ]
                    page.locator("#v").fill("")
                    page.screenshot(path=str(out / "desktop.png"))
                    page.locator('[data-tab="tasks"]').click()
                    page.locator("#watch").click()
                    expect(page.locator("#result")).to_contain_text('"task"')
                    page.locator("#inbox").click()
                    expect(page.locator("#result")).to_contain_text("交期为周四")
                    report["steps"] += ["subscribe", "committed inbox"]
                    report["mail"] = inbox_walk(app, page, out)
                    page.locator('[data-tab="files"]').click()
                    expect(page.locator("#files h1")).to_be_visible()
                    expect(page.locator("#mailPager")).to_be_hidden()
                    expect(page.locator("#result .mail-entry")).to_have_count(0)
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= innerWidth"
                    )
                    page.screenshot(path=str(out / "mobile.png"))
                    page.locator("#logout").click()
                    expect(page.locator("#login")).to_be_visible()
                    page.locator("#token").fill(tokens["ben"])
                    page.locator("#enter").click()
                    expect(page.locator("#who")).to_have_text("ben")
                    expect(page.locator("#documents button")).to_have_count(0)
                    report["steps"] += [
                        "mobile viewport",
                        "logout",
                        "second principal empty view",
                    ]
                    report["screens"] = [
                        {
                            "file": f.name,
                            "sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
                        }
                        for f in sorted(out.glob("*.png"))
                    ]
                    assert not errors, errors
                    report.update(
                        console_errors=errors,
                        page_errors=0,
                        viewports=[[1280, 860], [390, 844]],
                        result="PASS",
                    )
                    (out / "browser.json").write_text(
                        json.dumps(report, indent=2) + "\n"
                    )
                finally:
                    browser.close()
                    s.shutdown()
                    t.join(2)
        finally:
            app.stop()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True, type=Path)
    out = p.parse_args().out
    if out.resolve().is_relative_to(Path(__file__).resolve().parent):
        p.error("Use a new directory outside this checkout")
    main(out)
