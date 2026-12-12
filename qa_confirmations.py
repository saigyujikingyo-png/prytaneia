"""Playwright test for two distinct authenticated actors on a temporary offline office."""

import argparse
import io
import json
import tempfile
import threading
from pathlib import Path
from playwright.sync_api import expect, sync_playwright

from office_authority import Office, Offline
from office_web import Server


def scenario(out):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    checks = []
    log = []
    external = []
    with tempfile.TemporaryDirectory() as temp:
        a = Office(Path(temp) / "only-fixture", engine=Offline(), workers=1)
        try:
            users = ["coordinator", "sales", "buyer"]
            tokens = a.seed(users, {"atlas": users, "mosaic": ["sales"]})
            d = a.create("coordinator", "atlas", "订单示例 · 交付计划", "d")["doc"]
            for who, actions in [
                ("sales", ["read", "discover"]),
                ("buyer", ["read", "publish", "discover"]),
            ]:
                for right in actions:
                    a.rule("coordinator", d, "p:" + who, right, True, None, who + right)

            def publish(head, ref):
                v = a.draft(
                    "coordinator", d, io.BytesIO(ref.encode()), head, "test", ref
                )["draft"]
                a.review("coordinator", d, v, ref)
                return a.publish("coordinator", d, v, head, ref)["version"]

            first = publish(None, "original")

            def save(name, page):
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= innerWidth"
                )
                assert not page.locator("vite-error-overlay,nextjs-portal").count()
                page.screenshot(
                    path=str(out / (name + ".png")),
                    animations="disabled",
                    full_page=name != "preview",
                )

            with Server(0, a) as server, sync_playwright() as pw:
                thread = threading.Thread(
                    target=server.serve_forever, args=(0.02,), daemon=True
                )
                thread.start()
                browser = pw.chromium.launch(
                    headless=True,
                    args=[
                        "--disable-gpu",
                        "--disable-software-rasterizer",
                        "--disable-background-networking",
                        "--disable-dev-shm-usage",
                        "--no-first-run",
                        "--disable-component-update",
                        "--disable-sync",
                    ],
                )
                start = "http://127.0.0.1:%d/" % server.server_port

                def filter_request(route):
                    if not route.request.url.startswith(start):
                        external.append("blocked")
                        return route.abort()
                    return route.continue_()

                def login(actor):
                    ctx = browser.new_context(
                        viewport={"width": 1280, "height": 920},
                        locale="zh-CN",
                        service_workers="block",
                    )
                    ctx.route("**/*", filter_request)
                    page = ctx.new_page()
                    page.set_default_timeout(3500)
                    page.on("pageerror", lambda e: log.append(str(e)))
                    page.on(
                        "console",
                        lambda m: log.append(m.text)
                        if m.type in ("warning", "error")
                        else None,
                    )
                    page.goto(start)
                    assert page.url == start
                    expect(page).to_have_title("Galatea Office · 工作台")
                    expect(page.locator("#login")).to_be_visible()
                    page.fill("#token", tokens[actor])
                    page.click("#enter")
                    expect(page.locator("#who")).to_have_text(actor)
                    page.locator("#documents button").first.click()
                    expect(page.locator("#doc")).to_have_value(d)
                    page.click("[data-tab=fields]")
                    expect(page.locator("#fields-title")).to_have_text("确认事项")
                    page.click("#fieldCheck")
                    expect(page.locator("#fieldStatus")).to_have_text("等待确认")
                    expect(page.locator("#fieldFile")).to_have_text(
                        "订单示例 · 交付计划"
                    )
                    assert (
                        page.evaluate("localStorage.length+sessionStorage.length") == 0
                    )
                    return page

                def preview(page, value):
                    page.fill("#fieldInput", value)
                    page.click("#fieldPreview")
                    expect(page.locator("dialog")).to_be_visible()
                    expect(page.locator("#fieldDiff")).to_contain_text(value)

                def change(page, value):
                    preview(page, value)
                    page.click("#fieldCommit")
                    expect(page.locator("#fieldFeedback")).to_contain_text("已发布")
                    expect(page.locator("#fieldValue")).to_have_text(value)

                try:
                    buyer = login("buyer")
                    sales = login("sales")
                    expect(buyer.locator("#fieldEdit")).to_be_visible()
                    expect(sales.locator("#fieldEdit")).not_to_be_visible()
                    checks.append("distinct synthetic sessions and authority")
                    sales.fill("#fieldAuthor", "buyer")
                    sales.click("#fieldFollow")
                    expect(sales.locator("#fieldTasks")).to_contain_text("等待确认")
                    expect(sales.locator("#fieldFollow")).to_be_disabled()
                    expect(buyer.locator("#fieldTasks")).to_contain_text("暂无")
                    checks.append("private subscription with named publisher")
                    preview(buyer, "暂定周三")
                    buyer.click("#fieldDismiss")
                    assert a.get_field("sales", d, "delivery")["event"] == 0
                    checks.append("cancelled preview leaves no event")
                    change(buyer, "6 月 15 日（周一）上午交货")
                    sales.click("#fieldCheck")
                    expect(sales.locator("#fieldTasks")).to_contain_text("已送达")
                    sales.get_by_role("button", name="查看回执").click()
                    expect(sales.locator("#fieldReceipt")).to_contain_text("6 月 15 日")
                    save("reader", sales)
                    checks.append("confirmed receipt visible without inference")
                    preview(buyer, "6 月 17 日（周三）下午交货")
                    save("preview", buyer)
                    buyer.click("#fieldCommit")
                    expect(buyer.locator("#fieldValue")).to_contain_text("6 月 17 日")
                    sales.click("#fieldCheck")
                    expect(sales.locator("#fieldValue")).to_contain_text("6 月 17 日")
                    sales.get_by_role("button", name="查看回执").click()
                    expect(sales.locator("#fieldReceipt")).to_contain_text("替代")
                    save("editor", buyer)
                    sales.set_viewport_size({"width": 390, "height": 844})
                    save("reader-mobile", sales)
                    buyer.set_viewport_size({"width": 360, "height": 800})
                    save("editor-mobile", buyer)
                    checks.append("corrective receipt and responsive layouts")
                    buyer.click("#fieldWithdraw")
                    expect(buyer.locator("#fieldCommit")).to_have_text("确认撤回")
                    buyer.click("#fieldCommit")
                    expect(buyer.locator("#fieldStatus")).to_have_text("已撤回")
                    sales.get_by_role("button", name="查看回执").click()
                    expect(sales.locator("#fieldFeedback")).to_contain_text(
                        "原确认已失效"
                    )
                    expect(sales.locator("#fieldValue")).to_be_empty()
                    expect(sales.locator("#fieldReceipt")).to_be_empty()
                    checks.append("withdrawal clears stale reader panel")
                    change(buyer, "<b>合成文字</b>")
                    expect(buyer.locator("#fieldValue b")).to_have_count(0)
                    checks.append("plain text in confirmation")
                    preview(buyer, "旧页面提交")
                    second = publish(first, "next")
                    buyer.click("#fieldCommit")
                    expect(buyer.locator("#fieldFeedback")).to_contain_text("重新核对")
                    assert a.get_field("sales", d, "delivery")["event"] == 0
                    assert a.get_field("sales", d, "delivery")["version"] == second
                    expect(buyer.locator("#fieldValue")).to_be_empty()
                    checks.append(
                        "head changed during human review and conflict disclosed"
                    )
                    buyer.click("#fieldCheck")
                    expect(buyer.locator("#fieldStatus")).to_have_text("等待确认")
                    change(buyer, "新版周五")
                    sales.click("#fieldCheck")
                    expect(sales.locator("#fieldValue")).to_have_text("新版周五")
                    # Delay the resolution of an actual authorized response
                    # until the person switches projects. No second POST.
                    sales.evaluate("""() => {
                      const fetch = window.fetch;
                      window.fetch = async (...args) => {
                        const reply = await fetch(...args);
                        if (args[0] === "/api/field.get") {
                          await new Promise(resolve => {
                            window.finishRead = resolve;
                            document.body.dataset.testPending = "yes";
                          });
                        }
                        return reply;
                      };
                    }""")
                    sales.click("#fieldCheck")
                    expect(sales.locator("body")).to_have_attribute(
                        "data-test-pending", "yes"
                    )
                    sales.select_option("#project", "mosaic")
                    sales.evaluate("window.finishRead()")
                    expect(sales.locator("#fieldTopic")).to_be_enabled()
                    expect(sales.locator("#fieldCard")).to_be_hidden()
                    expect(sales.locator("#fieldValue")).to_be_empty()
                    expect(sales.locator("#fieldCheck")).to_be_disabled()
                    expect(sales.locator("#fieldFile")).to_contain_text("请先")
                    checks.append("project change discards late response")
                    buyer.select_option("#fieldTopic", "")
                    expect(buyer.locator("#fieldInput")).to_be_empty()
                    buyer.fill("#fieldCustom", "eta.v2")
                    buyer.click("#fieldCheck")
                    expect(buyer.locator("#fieldStatus")).to_have_text("等待确认")
                    change(buyer, "17:30")
                    buyer.click("#fieldFollow")
                    expect(buyer.locator("#fieldTasks")).to_contain_text("已送达")
                    buyer.get_by_role("button", name="关闭跟进").click()
                    expect(buyer.locator("#fieldTasks")).to_contain_text("暂无")
                    assert a.get_field("buyer", d, "delivery")["value"] == "新版周五"
                    checks.append("custom topic and completed follow-up isolation")
                    a.rule("coordinator", d, "p:buyer", "read", False, None, "lost")
                    buyer.click("#fieldCheck")
                    expect(buyer.locator("#fieldFeedback")).to_contain_text(
                        "记录不可用"
                    )
                    expect(buyer.locator("#fieldValue")).to_be_empty()
                    expect(buyer.locator("#fieldEdit")).not_to_be_visible()
                    checks.append("revocation discloses no cached field after refresh")
                    sales.click("#logout")
                    expect(sales.locator("#login")).to_be_visible()
                    checks.append("logout")
                    assert not external, external
                    unplanned = [
                        m
                        for m in log
                        if not (
                            m.startswith("Failed to load resource")
                            and ("409" in m or "404" in m)
                        )
                    ]
                    assert not unplanned, unplanned
                    result = dict(
                        engine=a.engine.name,
                        network="loopback",
                        external_requests=len(external),
                        browser=browser.version,
                        passed=checks,
                        expected_negative_http=log,
                        unexpected_console=unplanned,
                    )
                    (out / "result.json").write_text(
                        json.dumps(result, indent=2) + "\n"
                    )
                    print(json.dumps(result))
                finally:
                    browser.close()
                    server.shutdown()
                    thread.join(2)
        finally:
            a.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", type=Path, required=True, help="New external evidence directory"
    )
    out = parser.parse_args().out.resolve()
    if out.is_relative_to(Path(__file__).resolve().parent):
        parser.error("Choose a new output directory outside the source tree")
    scenario(out)
