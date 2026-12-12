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
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.locator('[data-tab="files"]').click()
                    expect(page.locator("#files h1")).to_be_visible()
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
