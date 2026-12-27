"""Small personal Office tools for the isolated Hestia host. No tenant grants."""

from pathlib import Path
import subprocess
import threading

from office_files import fail, key
from office_form_parts import Review, need
from office_library import exact
from office_browser import WebIssue
from office_plugin_web import WebPlugin
from office_plugin_documents import preview
from office_selected import selection, combine, mail, local_draft, attachment
from office_codex_runtime import Runtime
from office_plugin_bundle import FEATURES


TOOLS = ("browser", "documents", "ocr", "mail", "tables")
ACTIONS = ("status", "web", "scan", "mail", "preview", "combine")


class Plugins:
    def __init__(
        self,
        forms,
        root=None,
        *,
        public=False,
        disabled=(),
        runtime=None,
        exercise_port=None,
    ):
        self.forms = forms
        self.root = Path(root) if root else None
        if self.root and (
            not self.root.is_absolute() or self.root != self.root.resolve()
        ):
            raise ValueError("Fixed installation required")
        self.ocr = self.root / "ocr" if self.root and "ocr" not in disabled else None
        self.serial = 0
        self.gate = threading.BoundedSemaphore(2)
        self.disabled = set()
        if not set(disabled).issubset(FEATURES):
            raise ValueError("Unexpected plugin")
        self.excluded = frozenset(disabled)
        self.configure(())
        self.codex_error = "codex" in disabled
        if (
            runtime is None
            and "codex" not in disabled
            and self.root
            and (self.root / "codex/codex").is_file()
        ):
            try:
                runtime = Runtime(self.root / "codex/codex")
            except ValueError:
                self.codex_error = True
        model = None
        if exercise_port is not None:
            from office_local_choices import StructuredGlimmer

            if type(exercise_port) is not int or not 1024 <= exercise_port <= 65535:
                raise ValueError("Expected a local synthetic Glimmer port")
            model = StructuredGlimmer("http://127.0.0.1:" + str(exercise_port) + "/v1")
        self.web = WebPlugin(
            self.root / "browser" if self.root and "browser" not in disabled else None,
            public=public,
            codex=runtime,
            exercise_model=model,
        )

    def configure(self, disabled):
        unavailable = set(disabled)
        if not unavailable.issubset(TOOLS):
            raise ValueError("Unexpected tool")
        with self.forms.a.cv:
            self.serial += 1
            self.disabled = unavailable | self.excluded

    def health(self):
        def paths(*names):
            return all(Path(p).is_file() for p in names)

        rendering = paths(
            "/usr/bin/bwrap",
            "/usr/bin/prlimit",
            "/usr/bin/python3",
            "/usr/bin/pdfinfo",
            "/usr/bin/pdftotext",
            Path(__file__).with_name("office_doc_guest.py"),
        )
        installed = dict(
            documents=rendering
            and paths(
                "/usr/lib/libreoffice/program/soffice",
                "/usr/lib/python3/dist-packages/uno.py",
            ),
            ocr=bool(
                rendering
                and self.ocr
                and paths(
                    self.ocr / "usr/bin/tesseract",
                    "/usr/bin/pdftoppm",
                    *(
                        self.ocr
                        / (
                            "usr/share/tesseract-ocr/5/tessdata/"
                            + lang
                            + ".traineddata"
                        )
                        for lang in ("chi_sim", "eng")
                    ),
                )
            ),
            browser=bool(self.web.available()),
            tables=True,
            mail=True,
        )
        return {
            k: (
                "disabled"
                if k in self.disabled
                else "not_installed"
                if not installed[k]
                else "limited"
                if k == "mail" or (k == "browser" and not self.web.public)
                else "ready"
            )
            for k in TOOLS
        }

    def status(self, session, scope):
        with self.forms.a.cv:
            broker = self.forms.broker
            link = broker.links.status(session) if broker.links else None
        return dict(
            status="installed",
            simulation=True,
            company=scope.company,
            role=scope.role,
            actors="self",
            unavailable=sorted(self.disabled),
            serial=self.serial,
            link=link,
            web=dict(self.web.specification(), codexUnavailable=self.codex_error),
            capabilities=self.health(),
            write="private_copies_only",
            delivery=False,
            remoteMail=False,
        )

    def guard(self, session, scope, ticket):
        with self.forms.a.cv:
            version, item, pin = ticket
            if version != self.serial or scope != self.forms.scope(session):
                fail(409)
            if item:
                row = self.forms._get(scope, item, "draft")
                self.forms._current(session, scope, row)
                if row["blob"] != pin:
                    fail(409)

    def check(self, tool):
        flag = self.health()[tool]
        need(flag in ("ready", "limited"), flag)

    def handle(self, session, msg, scope):
        op = msg["op"].removeprefix("form.tool.")
        if op not in ACTIONS:
            fail(404)
        item = pin = None
        if op == "preview":
            exact(msg, "op", "item", "digest")
            item, pin = msg["item"], msg["digest"]
            need(type(item) is str and item and type(pin) is str, "revalidate")
        ticket = self.serial, item, pin

        def current():
            self.guard(session, scope, ticket)

        current()
        if op == "status":
            exact(msg, "op")
            return self.status(session, scope), ticket
        try:
            if op == "web":
                self.check("browser")
                result = self.web.run(current, scope, msg)
            elif op == "combine":
                self.check("tables")
                exact(msg, "op", "files", "measure", "unit", "unique")
                result = combine(
                    msg["files"], msg["measure"], msg["unit"], msg["unique"]
                )
            elif op == "mail":
                self.check("mail")
                exact(msg, "op", "subject", "content", "when")
                result = local_draft(
                    msg["subject"], msg["content"], msg["when"], self.forms.a.now()
                )
            elif op == "preview":
                with self.forms.a.cv:
                    row = self.forms._get(scope, item, "draft")
                    kind = row["name"].rsplit(".", 1)[-1].lower()
                    raw = self.forms.a.store.read(row["blob"])
                result = self.convert(kind, raw, current)
            else:
                exact(msg, "op", "file", "attachment")
                name, raw, kind = selection(msg["file"])
                ref = msg["attachment"]
                if kind == "eml":
                    self.check("mail")
                    if ref is None:
                        result = mail(raw)
                    else:
                        exact(ref, "ref", "digest")
                        name, raw, kind = attachment(raw, ref["ref"], ref["digest"])
                        result = self.convert(kind, raw, current)
                else:
                    if ref is not None:
                        fail(400)
                    result = self.convert(kind, raw, current)
                result["name"] = name
        except WebIssue as exc:
            result = dict(status=exc.code)
        except (OSError, TimeoutError, subprocess.SubprocessError):
            result = dict(status="unavailable")
        with self.forms.a.tx():
            current()
            # No user text, URL, original filename, content or addresses in the event.
            self.forms.a.event("form-tool-" + op, key(), scope.actor)
        return result, ticket

    def convert(self, kind, raw, current):
        if kind in ("png", "jpg", "jpeg"):
            self.check("ocr")
        else:
            self.check("documents")
        if not self.gate.acquire(blocking=False):
            raise Review("busy")
        try:
            return preview(
                None if "ocr" in self.disabled else self.ocr, kind, raw, current
            )
        finally:
            self.gate.release()


def install(forms, root, *, public=False, disabled=(), exercise_port=None):
    forms.plugins = Plugins(
        forms, root, public=public, disabled=disabled, exercise_port=exercise_port
    )
    return forms


def arguments(parser):
    parser.add_argument(
        "--exercise-glimmer-port",
        type=int,
        help="Use a local Glimmer profile for fixed synthetic web exercises only",
    )
    parser.add_argument(
        "--public-web",
        action="store_true",
        help="Permit explicit public HTTPS reads without login",
    )
    parser.add_argument(
        "--plugin-manifest", type=Path, help="Local trusted installer only"
    )
    parser.add_argument(
        "--disable-plugin", action="append", choices=sorted(FEATURES), default=[]
    )
