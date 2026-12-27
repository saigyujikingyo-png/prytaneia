"""Employee-granted read-only website task. No model-selectable destinations or ambient login."""

from pathlib import Path
import re
import threading
from time import monotonic

from office_browser import (
    BLOCKED_SITES,
    Reader,
    Scope,
    TestPages,
    PublicPages,
    WebIssue,
    LAB,
    DEMO,
    address,
)
from office_browser_codex import browse, direct, search
from office_files import fail
from office_library import exact
from office_forms import checksum


class WebPlugin:
    def __init__(self, bundle, *, public=False, codex=None, exercise_model=None):
        self.bundle = Path(bundle) if bundle else None
        self.runtime = codex
        self.public = bool(public and BLOCKED_SITES)
        self.exercise_model = exercise_model
        self.gate = threading.BoundedSemaphore(2)

    def available(self):
        return (
            self.bundle is not None
            and all(
                (self.bundle / f).is_file()
                for f in [
                    "web_window.cjs",
                    "web_reader.cjs",
                    "electron/electron",
                    "node_modules/playwright-core/package.json",
                ]
            )
            and all(
                Path(path).is_file()
                for path in ["/usr/bin/bwrap", "/usr/bin/node", "/usr/bin/prlimit"]
            )
        )

    def specification(self):
        return dict(
            runtime="codex" if self.runtime else "local",
            public=self.public,
            readOnly=True,
            modelDemo=self.exercise_model is not None,
            tools=[
                "hestia_browser_open",
                "hestia_browser_follow",
                "hestia_browser_find",
            ],
        )

    def approved(self, msg):
        exact(msg, "op", "mode", "url", "find", "follow")
        is_demo = msg["mode"] == "exercise"
        if not is_demo and msg["mode"] != "public":
            fail(400)
        if not self.public and not is_demo:
            raise WebIssue("disabled")
        if not self.available():
            raise WebIssue("not_installed")
        follow = msg["follow"]
        if (
            follow is not None
            and follow != "search"
            and (type(follow) is not int or not is_demo or follow not in (1, 2))
        ):
            fail(400)
        if (
            type(msg["find"]) is not str
            or len(msg["find"]) > 80
            or re.search("[\\x00-\\x1f]", msg["find"])
        ):
            fail(400)
        if is_demo and (type(msg["url"]) is not str or msg["url"] not in DEMO):
            fail(400)
        if follow == "search":
            if not msg["find"].strip():
                fail(400)
        elif follow is not None and msg["url"] != LAB:
            fail(400)
        url = address(msg["url"], sample=is_demo)
        return is_demo, url

    def run(self, current, scope, msg):
        # The user supplies the literal URL in trusted chrome. The app server sees
        # only a handle. Local text search is never added to the URL.
        is_demo, url = self.approved(msg)
        if not self.gate.acquire(blocking=False):
            raise WebIssue("busy")
        reader = None
        try:
            identity = Scope(
                scope.actor, scope.company, scope.audience, monotonic() + 55
            )

            def granted(other):
                current()
                return other == identity

            reader = Reader(
                self.bundle,
                TestPages() if is_demo else PublicPages(),
                identity,
                granted,
                url,
                term=msg["find"],
                allow_links=msg["follow"] is not None,
            )
            strategy = "explicit"
            choose = direct(follow=msg["follow"])
            if msg["follow"] == "search":
                # The optional local model sees only fixed exercise pages and phrases.
                if (
                    is_demo
                    and self.exercise_model
                    and reader.term in {"20 kg", "阴凉", "净重", "不存在"}
                ):
                    choose = self.exercise_model.web(reader)
                    strategy = "glimmer_demo"
                else:
                    choose = search
                    strategy = "same_site"
            try:
                response = browse(reader, runtime=self.runtime, propose=choose)
                if msg["follow"] == "search" and reader.menu():
                    raise WebIssue("not_read")
            except (ValueError, RuntimeError) as exc:
                current()
                raise WebIssue("not_read") from exc
            reader.current()
            return dict(
                response,
                strategy=strategy,
                pin=checksum(
                    [scope.audience, [p["digest"] for p in response["pages"]]]
                ),
            )
        finally:
            if reader:
                reader.clear()
            self.gate.release()
