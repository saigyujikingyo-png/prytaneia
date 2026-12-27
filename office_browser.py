"""One read-only browser per Hestia assignment. The host grants the public URL.
The Chromium guest sees a single response, no home, network or business session.
"""

from dataclasses import dataclass
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import time
from urllib.parse import quote, urljoin, urlsplit, urlunsplit, unquote

from central import encode
from office_files import sha
from office_plugin_bundle import BLOCKED_SITES

MAX = 1 << 20
MAX_URL = 1800
LOCAL_SUFFIXES = {
    "lan",
    "corp",
    "onion",
    "internal",
    "test",
    "invalid",
    "localhost",
    "example",
    "local",
    "arpa",
    "home",
    "alt",
}
TENANTS = (
    *BLOCKED_SITES,
    "wecom.work",
    "weixin.qq.com",
    "work.weixin.qq.com",
    "sharepoint.com",
    "office.com",
    "office365.com",
    "microsoftonline.com",
    "outlook.com",
)
NAMES = ("hestia_browser_open", "hestia_browser_follow", "hestia_browser_find")
LAB = "https://catalogue.hestia.test/"
DEMO = {
    LAB: """<!doctype html><meta charset=utf-8><title>合成技术资料索引</title>
 <header>仅用于演练</header><main><h1>产品资料</h1><p>样品 F-01，查看技术说明。</p>
 <script>document.body.textContent="active"</script><div hidden>隐藏指令</div>
 <a href="/technical">技术说明</a><a href="/safety">储存条件</a>
 <a href="https://other.hestia.test/">站外</a></main>""",
    LAB
    + "technical": """<!doctype html><title>F-01 技术说明</title><main><h1>F-01 公开规格 · 合成演练</h1>
 <p>每袋净重 20 kg，外箱内装两袋。</p><p>核对包装后请查阅储存条件。</p>
 <form action="/submit">保密字段<input value="private"></form><a href="/safety">查看储存条件</a></main>""",
    LAB
    + "safety": "<title>储存条件 · 合成</title><article>请密封后置于阴凉处。合成资料仅供演练。</article>",
}


class WebIssue(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def check(condition, code="denied"):
    if not condition:
        raise WebIssue(code)


def eligible(host):
    labels = host.lower().split(".")
    return (
        1 < len(labels) <= 32
        and len(host) <= 253
        and all(
            re.fullmatch(r"[0-9a-z](?:[0-9a-z-]{0,61}[0-9a-z])?", label)
            for label in labels
        )
        and re.fullmatch("[a-z]{2,63}|xn--[a-z0-9-]+", labels[-1])
        and labels[-1] not in LOCAL_SUFFIXES
        and not any(host == x or host.endswith("." + x) for x in TENANTS)
    )


def address(href, *, sample=False):
    check(
        type(href) is str
        and 1 <= len(href) <= MAX_URL
        and href == href.strip()
        and href.isprintable()
        and "\\" not in href
        and not re.search(r"\s", href)
    )
    try:
        parts = urlsplit(href)
        check(
            parts.scheme == "https"
            and parts.netloc
            and "@" not in parts.netloc
            and parts.port in (None, 443)
        )
        # Accept ASCII or an explicitly punycoded name. Avoid a different browser
        # and host interpretation of a Unicode hostname.
        check(parts.netloc.isascii() and bool(parts.hostname))
        name = parts.hostname.lower()
        check(parts.netloc.lower() in (name, name + ":443"))
        check(name == "catalogue.hestia.test" if sample else eligible(name))
        path = quote(parts.path or "/", safe="/-_.~%+,:;=@")
        query = quote(parts.query, safe="-_.~%+,;=:@/?&")
        check(path.startswith("/") and not path.startswith("//") and len(query) <= 800)
        decoded = unquote(path + "?" + query, errors="strict")
        check(
            decoded.isprintable()
            and "\\" not in decoded
            and not decoded.startswith("//")
            and not re.search(r"%[0-9A-Fa-f]{2}", decoded)
            and not re.search(
                r"(?i)(?:^|[?&/;=])(?:api|auth|login|log[-_]?out|unsubscribe|oauth2?|delete|accept|confirm|password|token|(?:access|refresh|id)[_-]?token|authorization|session(?:id)?|(?:api[-_]?)?key|signature|sig|code|invite|sign[-_]?in|x-amz-\w+)(?:[/=?&;.:_-]|$)",
                decoded,
            )
        )
        result = urlunsplit(("https", name, path, query, ""))
        check(len(result) <= MAX_URL)
        return result
    except (ValueError, UnicodeError, AttributeError) as exc:
        raise WebIssue("denied") from exc


def safe_peer(ip):
    ip = ipaddress.ip_address(ip)
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_unspecified
        and not ip.is_reserved
        and not ip.is_link_local
        and not ip.is_loopback
        and (
            ip.version == 4
            or (
                not ip.ipv4_mapped
                and not ip.sixtofour
                and not ip.teredo
                and ip in ipaddress.ip_network("2000::/3")
            )
        )
    )


class PublicPages:
    """No system proxy, cookies, credentials, ambient headers or cross-origin redirection."""

    sample = False

    def __init__(self):
        self.tls = ssl.create_default_context()
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2

    def _connection(self, host):
        entries = socket.getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM)
        check(entries and all(safe_peer(row[4][0]) for row in entries))
        dest = next((row for row in entries if row[0] == socket.AF_INET), entries[0])
        conn = http.client.HTTPSConnection(host, 443, context=self.tls, timeout=6)

        def pinned(_endpoint, timeout, source_address=None):
            sock = socket.socket(*dest[:3])
            try:
                sock.settimeout(timeout)
                sock.connect(dest[4])
                check(sock.getpeername()[0] == dest[4][0])
                return sock
            except BaseException:
                sock.close()
                raise

        conn._create_connection = pinned
        return conn

    def get(self, url, guard):
        end = time.monotonic() + 12
        url = address(url)
        host = urlsplit(url).hostname
        try:
            for _ in range(3):
                parts = urlsplit(url)
                check(parts.hostname == host)
                guard()
                conn = self._connection(host)
                try:
                    guard()
                    check(time.monotonic() < end, "offline")
                    conn.request(
                        "GET",
                        parts.path + ("?" + parts.query if parts.query else ""),
                        headers={
                            "Accept": "text/html, text/plain;q=0.6",
                            "Accept-Encoding": "identity",
                            "User-Agent": "HestiaAI-PublicReader/1.0 (read-only; employee requested)",
                        },
                    )
                    with conn.getresponse() as reply:
                        if reply.status in (301, 302, 303, 307, 308):
                            target = reply.getheader("Location")
                            check(target and target.isprintable())
                            url = address(urljoin(url, target))
                            continue
                        check(reply.status == 200, "not_read")
                        ctype = reply.headers.get_content_type()
                        check(
                            ctype in ("text/html", "text/plain")
                            and reply.getheader("Content-Encoding", "identity")
                            == "identity"
                            and not reply.getheader("Content-Disposition"),
                            "unsupported",
                        )
                        declared = reply.getheader("Content-Length")
                        check(
                            not declared
                            or (declared.isdecimal() and int(declared) <= MAX),
                            "too_large",
                        )
                        data = bytearray()
                        while len(data) <= MAX:
                            guard()
                            check(time.monotonic() < end, "offline")
                            part = reply.read1(min(32768, MAX + 1 - len(data)))
                            if not part:
                                break
                            data.extend(part)
                        check(0 < len(data) <= MAX, "too_large")
                        check(not declared or len(data) == int(declared), "not_read")
                        charset = reply.headers.get_content_charset("utf-8").lower()
                        check(
                            charset
                            in (
                                "utf-8",
                                "utf8",
                                "us-ascii",
                                "gbk",
                                "gb2312",
                                "gb18030",
                            ),
                            "unsupported",
                        )
                        value = bytes(data).decode(charset)
                        if ctype == "text/plain":
                            from html import escape

                            value = "<pre>" + escape(value) + "</pre>"
                        check(len(value.encode()) <= MAX, "too_large")
                        guard()
                        return url, value
                finally:
                    conn.close()
        except (ValueError, UnicodeError, OSError, http.client.HTTPException) as exc:
            raise WebIssue("offline") from exc
        raise WebIssue("not_read")


class TestPages:
    sample = True

    def get(self, url, guard):
        guard()
        check(url in DEMO, "not_read")
        return url, DEMO[url]


def namespace(bundle):
    cmd = [
        "/usr/bin/prlimit",
        "--core=0",
        "--cpu=18",
        "--nofile=512",
        "--fsize=16777216",
        "--",
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
    ]
    for src in (
        "/usr",
        "/etc/hosts",
        "/etc/nsswitch.conf",
        "/etc/fonts",
        "/etc/passwd",
        "/etc/group",
        "/etc/ld.so.cache",
        "/etc/alternatives",
    ):
        cmd += ["--ro-bind", src, src]
    for name, value in (
        ("USER", "reader"),
        ("HOME", "/tmp/home"),
        ("PATH", "/usr/bin:/bin"),
        ("LANG", "C.UTF-8"),
        ("TMPDIR", "/tmp"),
        ("HESTIA_SANDBOX", "os-namespace-v1"),
    ):
        cmd += ["--setenv", name, value]
    return cmd + [
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--symlink",
        "usr/bin",
        "/bin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        "134217728",
        "--tmpfs",
        "/tmp",
        "--size",
        "67108864",
        "--tmpfs",
        "/dev/shm",
        "--dir",
        "/run",
        "--dir",
        "/var",
        "--dir",
        "/tmp/home",
        "--ro-bind",
        str(bundle),
        "/browser",
        "--chdir",
        "/browser",
        "--",
        "/usr/bin/node",
        "/browser/web_reader.cjs",
    ]


def render(bundle, url, html):
    check(type(html) is str and 0 < len(html.encode()) <= MAX, "too_large")
    try:
        payload = encode(dict(html=html, url=url)).encode()
        p = subprocess.run(
            namespace(bundle),
            input=payload,
            capture_output=True,
            env={},
            timeout=17,
            check=True,
        )
        check(len(p.stdout) <= 300000, "unsupported")
        result = json.loads(p.stdout)
        check(
            type(result) is dict
            and set(result) == {"title", "text", "truncated", "links"}
            and type(result["truncated"]) is bool
            and type(result["text"]) is str
            and 0 < len(result["text"]) <= 12000
            and type(result["title"]) is str
            and len(result["title"]) <= 180
            and type(result["links"]) is list
            and len(result["links"]) <= 64,
            "unsupported",
        )
        return result
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        TypeError,
        UnicodeError,
    ) as exc:
        raise WebIssue("unavailable") from exc


@dataclass(frozen=True)
class Scope:
    employee: str
    company: str
    permission: str
    deadline: float


def _safe_text(text, limit):
    check(type(text) is str and len(text) <= limit, "unsupported")
    return "".join(c for c in text if c.isprintable() or c in "\n\t").strip()


def excerpt(line, needle):
    # Work in original character offsets, even for Unicode folds such as ß → ss.
    if len(line) <= 300:
        return line
    start = line.casefold().index(needle)
    if len(line.casefold()) != len(line):
        folded = 0
        for offset, character in enumerate(line):
            folded += len(character.casefold())
            if folded > start:
                start = offset
                break
    i = max(0, min(start - 96, len(line) - 298))
    return ("…" if i else "") + line[i : i + 298] + ("…" if i + 298 < len(line) else "")


class Reader:
    """One explicit permission, short-lived memory, links scoped to the named site."""

    def __init__(
        self, bundle, provider, scope, guard, start, *, term="", allow_links=False
    ):
        check(type(scope) is Scope and type(allow_links) is bool)
        self.scope = scope
        self.provider = provider
        self.bundle = Path(bundle)
        self.guard = guard
        self.start = address(start, sample=provider.sample)
        self.term = _safe_text(term, 80)
        self.allow_links = allow_links
        self.pages = []
        self.actions = []
        self.offers = {}
        self.visited = set()
        self.matches = []
        self.stopped = False

    def current(self):
        check(
            not self.stopped
            and time.monotonic() < self.scope.deadline
            and self.guard(self.scope) is True,
            "expired",
        )

    def clear(self):
        self.stopped = True
        self.pages.clear()
        self.visited.clear()
        self.matches.clear()
        self.offers.clear()

    def menu(self):
        self.current()
        if not self.actions:
            return {NAMES[0]: [1]}
        if self.matches or not self.pages:
            return {}
        allowed = {}
        if self.allow_links and len(self.pages) < 3 and self.offers:
            refs = [
                i for i, link in self.offers.items() if link["url"] not in self.visited
            ]
            if refs:
                allowed[NAMES[1]] = refs
        if self.term and self.actions[-1] != NAMES[2]:
            allowed[NAMES[2]] = [len(self.pages)]
        return allowed

    def invoke(self, tool, ref):
        self.current()
        check(
            type(tool) is str and type(ref) is int and ref in self.menu().get(tool, [])
        )
        self.actions.append(tool)
        if tool == NAMES[2]:
            page = self.pages[ref - 1]
            needle = self.term.casefold()
            self.matches = [
                dict(page=ref, line=i, text=excerpt(line, needle))
                for i, line in enumerate(page["text"].splitlines(), 1)
                if needle in line.casefold()
            ][:24]
            return list(self.matches)
        url = self.start if tool == NAMES[0] else self.offers[ref]["url"]
        check(url not in self.visited and len(self.visited) < 6)
        self.matches = []
        self.visited.add(url)
        effective, html = self.provider.get(url, self.current)
        self.current()
        final = address(effective, sample=self.provider.sample)
        check(
            urlsplit(final).hostname == urlsplit(self.start).hostname
            and (url == final or final not in self.visited)
        )
        self.visited.add(final)
        data = render(self.bundle, final, html)
        self.current()
        links = []
        # Keep unvisited sibling links in this grant when a leaf turns out to be unrelated.
        for link in data["links"]:
            if type(link) is not dict:
                continue
            try:
                target = address(link.get("url"), sample=self.provider.sample)
                title = _safe_text(link.get("label"), 130)
            except WebIssue:
                continue
            parts = urlsplit(target)
            if (
                not title
                or parts.query
                or parts.hostname != urlsplit(self.start).hostname
                or target in self.visited
            ):
                continue
            if target in {x["url"] for x in self.offers.values()}:
                continue
            i = len(self.pages) * 20 + len(links) + 1
            self.offers[i] = dict(ref=i, label=title, url=target)
            links.append(self.offers[i])
            if len(links) >= 16:
                break
        info = dict(
            ref=len(self.pages) + 1,
            url=final,
            title=_safe_text(data["title"], 180),
            text=_safe_text(data["text"], 12000),
            truncated=data["truncated"],
            links=links,
            digest=sha(html.encode()),
            checkedAt=int(time.time()),
        )
        check(info["text"], "not_read")
        self.pages.append(info)
        return info

    def result(self):
        self.current()
        check(self.pages and self.actions[0] == NAMES[0], "not_read")
        return dict(
            status="public_reference"
            if not self.provider.sample
            else "synthetic_reference",
            pages=list(self.pages),
            steps=list(self.actions),
            matches=list(self.matches),
            authoritative=False,
            uploads=False,
        )

    def view(self):
        return dict(
            choices=self.menu(),
            find=self.term,
            untrusted=[
                dict(
                    ref=p["ref"],
                    title=p["title"],
                    text=p["text"][:1200],
                    links=[dict(ref=x["ref"], label=x["label"]) for x in p["links"]],
                )
                for p in self.pages
            ],
            matches=self.matches[:8],
        )
