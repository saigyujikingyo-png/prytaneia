"""Isolated, CPU-only browser fixture shared by workbench acceptance checks."""


def chromium(pw):
    return pw.chromium.launch(
        headless=True,
        args=[
            "--disable-gpu",
            "--disable-software-rasterizer",
            "--disable-background-networking",
            "--disable-dev-shm-usage",
            "--disable-component-update",
            "--no-first-run",
            "--disable-sync",
        ],
    )


def local_page(browser, origin, rejected, *, width=1280, height=860, seen=None):
    context = browser.new_context(
        service_workers="block",
        locale="zh-CN",
        viewport={"width": width, "height": height},
    )

    def restrict(route):
        url = route.request.url
        if not url.startswith(origin):
            rejected.append("non-fixture request")
            return route.abort()
        if seen is not None:
            seen.append(url[len(origin) :])
        return route.continue_()

    context.route("**/*", restrict)
    return context.new_page()
