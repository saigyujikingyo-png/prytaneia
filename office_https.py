"""Policy for the two trusted, read-only provider ports.

Each call owns its TLS connection. There is no redirect or ambient proxy
support. A connector supplies its own fixed operation and an authorization
check to repeat after connecting and before consuming the reply.
"""

from contextlib import contextmanager
import http.client
import re
import ssl
import time
from urllib.parse import urlsplit

from office_files import fail, finite

MAX_JSON = 1 << 20
_ERR = "Upstream read interrupted"


def origin(value):
    """An exact HTTPS authority in private operator configuration."""
    if type(value) is str and re.fullmatch(
        r"https://[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?(?::[1-9][0-9]{0,4})?", value
    ):
        parsed = urlsplit(value)
        if all(
            0 < len(label) <= 63
            and not label.startswith("-")
            and not label.endswith("-")
            for label in parsed.hostname.split(".")
        ):
            try:
                return parsed.hostname, parsed.port or 443
            except ValueError:
                pass
    fail(400, "Use an exact HTTPS origin without a path")


def destination(url, approved):
    """Match before DNS or sending a cookie. Never normalize to another host."""
    if (
        type(url) is str
        and re.fullmatch(r"[\x21-\x7e]{1,8192}", url)
        and not any(c in url for c in ("#", "\\"))
    ):
        for server in approved:
            if url.startswith(server + "/"):
                path = url[len(server) :]
                if not path.startswith("//"):
                    return server, path
    fail(502, "Download destination outside the approved scope")


def _headers(response, size):
    status = response.status
    if status in (401, 403):
        raise PermissionError("Read authorization lost")
    if status in (408, 429) or 500 <= status < 600:
        raise ConnectionError(_ERR)
    if status != 200:
        fail(502, "Unexpected provider status")
    h = response.headers
    lengths = h.get_all("Content-Length", [])
    enc = h.get_all("Transfer-Encoding", [])
    invalid = (
        h.defects
        or h.get_all("Content-Encoding", ["identity"]) != ["identity"]
        or h.get_all("Content-Range")
    )
    if not invalid:
        if not enc and len(lengths) == 1 and re.fullmatch("[0-9]{1,12}", lengths[0]):
            length = int(lengths[0])
            if (size is None and length <= MAX_JSON) or length == size:
                return
        elif (
            not lengths and [v.lower() for v in enc] == ["chunked"] and response.chunked
        ):
            return
    fail(502, "Unexpected response framing or length")


class _Stream:
    def __init__(self, reply, deadline, check):
        self.reply = reply
        self.deadline = deadline
        self.check = check

    def read(self, limit, *, final):
        """Read up to the given bound, also detecting an extra chunk at EOF."""
        data = bytearray()
        while len(data) < limit + int(final):
            self.check()
            if time.monotonic() >= self.deadline:
                raise TimeoutError(_ERR)
            try:
                chunk = self.reply.read1(min(65536, limit + int(final) - len(data)))
            except (http.client.HTTPException, OSError, ValueError):
                raise ConnectionError(_ERR) from None
            if time.monotonic() >= self.deadline:
                raise TimeoutError(_ERR)
            if not chunk:
                if self.reply.length:
                    raise ConnectionError(_ERR)
                break
            data.extend(chunk)
        self.check()
        if len(data) > limit:
            fail(502, "Oversized reply")
        return bytes(data)


class Transport:
    def __init__(self, *, ca_file=None, timeout=30):
        self.timeout = finite(timeout)
        if not 0 < self.timeout <= 300:
            fail(400, "Invalid read budget")
        self.tls = ssl.create_default_context(cafile=ca_file)

    @contextmanager
    def open(self, server, path, headers, check, *, body=None, size=None):
        host, port = origin(server)
        check()
        deadline = time.monotonic() + self.timeout
        request = http.client.HTTPSConnection(
            host, port, context=self.tls, timeout=self.timeout
        )
        try:
            try:
                request.connect()
                request.auto_open = False
                check()
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                request.request(
                    "GET" if body is None else "POST",
                    path,
                    body=body,
                    headers={
                        "Connection": "close",
                        "Accept-Encoding": "identity",
                        **headers,
                    },
                )
                reply = request.getresponse()
            except PermissionError:
                raise PermissionError("Read authorization lost") from None
            except (http.client.HTTPException, OSError, ValueError):
                # http.client errors may contain a request target or status line.
                raise ConnectionError(_ERR) from None
            with reply:
                check()
                _headers(reply, size)
                yield _Stream(reply, deadline, check)
        finally:
            request.close()

    def post(self, server, path, body, check, *, headers=None):
        with self.open(
            server,
            path,
            {"Content-Type": "application/json", **(headers or {})},
            check,
            body=body.encode(),
        ) as stream:
            return stream.read(MAX_JSON, final=True)
