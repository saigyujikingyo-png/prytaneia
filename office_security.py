"""Shared backend HTTP response policy, loopback audience and gateway checks."""

from http.server import BaseHTTPRequestHandler

from central import Rejected


class JsonHandler(BaseHTTPRequestHandler):
    """Use the same transport policy for API replies and parser-level errors."""

    error_content_type = "application/json"
    error_message_format = '{"error":"HTTP request rejected","status":%(code)d}'

    def log_message(self, *args):
        # Request targets and fields may contain sensitive values.
        pass

    def send_error(self, code, message=None, explain=None):
        # Do not reflect an untrusted method or request line in the status text.
        super().send_error(code)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        super().end_headers()


def local_origin(handler):
    hosts = handler.headers.get_all("Host") or []
    origins = handler.headers.get_all("Origin") or []
    valid = {
        "127.0.0.1:" + str(handler.server.server_port),
        "localhost:" + str(handler.server.server_port),
    }
    if (
        len(hosts) != 1
        or hosts[0] not in valid
        or (origins and origins != ["http://" + hosts[0]])
        or handler.headers.get("Sec-Fetch-Site") == "cross-site"
    ):
        raise Rejected(403, "Untrusted request origin")


class Gateway:
    """HMAC capabilities from one configured local TLS/identity terminator."""

    def __init__(self, key, audience="galatea-office-alpha"):
        if len(key) < 32:
            raise ValueError("Gateway key too short")
        self.key, self.audience = key, audience

    def verify(self, token, app):
        import base64
        import hashlib
        import hmac
        import json
        from central import ident

        try:
            if len(token) > 1500:
                raise ValueError()
            encoded, signature = token.split(".")
            mac = hmac.new(
                self.key, encoded.encode("ascii"), hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(mac, signature):
                raise ValueError()
            c = json.loads(
                base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            )
            if (
                not isinstance(c, dict)
                or set(c) - {"staff_revision"}
                != {"iss", "aud", "sub", "nbf", "exp", "sid"}
                or c["iss"] != "office-gateway"
                or c["aud"] != self.audience
            ):
                raise ValueError()
            if (
                type(c["exp"]) is not int
                or type(c["nbf"]) is not int
                or not c["nbf"] <= app.now() < c["exp"] <= c["nbf"] + 300
            ):
                raise ValueError()
            actor = ident(c["sub"])
            ident(c["sid"])
            with app.cv:
                if not app.one("SELECT 1 FROM persons WHERE id=?", (actor,)):
                    raise ValueError()
                managed = app.staff.state(actor)
                if managed:
                    if (
                        not managed["active"]
                        or type(c.get("staff_revision")) is not int
                        or c["staff_revision"] != managed["revision"]
                    ):
                        raise ValueError()
                elif "staff_revision" in c:
                    raise ValueError()
            return actor
        except (Rejected, KeyError, ValueError, TypeError, UnicodeError):
            raise Rejected(401, "Invalid or expired gateway session") from None
