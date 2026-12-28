"""Interactive test harness. Commands are local stdin only, never HTTP handlers."""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from qa_team_lab import laboratory, inventory
from office_public import snapshot


def lose_receipt(f, *, tone=False, intake=False):
    # Other readers may wake as soon as the commit lands. Drop only the
    # committing response, never a simultaneous watch or an unrelated read.
    import threading

    target = threading.local()
    request = f.lab.team.request

    def track(session, desk, msg, **kw):
        target.commit = msg.get("op") == (
            "intake.put" if intake else "tone.set" if tone else "commit"
        )
        return request(session, desk, msg, **kw)

    def n():
        with f.a.cv:
            if intake:
                return f.a.one(
                    "SELECT count(*) FROM changes WHERE kind IN ('collection-part','collection-received')"
                )[0]
            if tone:
                return f.a.one("SELECT count(*) FROM personal_card_copy")[0]
            return f.a.one("SELECT count(*) FROM receipts WHERE op='shelf.command'")[0]

    base = n()

    def truncate(pos):
        if pos == 0 and getattr(target, "commit", False) and n() > base:
            f.lab.team.request = request
            f.lab.before_chunk = None
            raise ConnectionAbortedError("synthetic loss")

    f.lab.team.request = track
    f.lab.before_chunk = truncate


def large_file(f):
    from tempfile import TemporaryDirectory
    from office_intake import preview, apply_import

    with TemporaryDirectory() as tmp:
        file = Path(tmp) / "合成扫描件.pdf"
        file.write_bytes(b"%PDF-1.4\n" + b"A" * (3 << 20) + b"\n%%EOF\n")
        plan = preview(f.a, "qa", tmp, [file.name])
        apply_import(f.a, "qa", tmp, plan["plan"], plan["pin"], "large-inbox")


def main():
    tone = sys.argv[-1] == "--tone-preview"
    inputs = sys.argv[1:-1] if tone else sys.argv[1:]
    with laboratory(
        inputs[0], plugins=Path(inputs[1]) if len(inputs) == 2 else None, tone_preview=tone
    ) as f:
        previous_note = None
        supply = None
        print("ready", flush=True)
        for line in sys.stdin:
            event = line.strip()
            if event == "close":
                break
            if event == "ready":
                inventory(f, False)
            elif event == "short":
                inventory(f)
            elif event in ("sales-note", "warehouse-note", "earlier-note", "later-note"):
                from test_team_office import Client
                from test_office_workflow import day, publish

                client = Client(Path(sys.argv[1]))
                if event == "sales-note":
                    publish(client)
                else:
                    dt = day(2 if event == "earlier-note" else 5 if event == "later-note" else 4)
                    previous_note = publish(client, "仓库", previous_note, date=dt)
            elif event == "watch-supply":
                from qa_workflow_lab import Supply

                supply = Supply(f.a)
            elif event == "watch-arrival":
                supply.release("free","140")
            elif event == "watch-withdraw":
                supply.release("free",None,active=False)
            elif event == "lose-tone" and tone:
                lose_receipt(f, tone=True)
            elif event == "lose-intake":
                lose_receipt(f, intake=True)
            elif event == "disconnect":
                bridge = f.lab.team
                p = Path(sys.argv[1]) / "viewer.hestia"
                import json

                bridge.spaces.close(
                    bridge.authenticate(
                        json.loads(p.read_text())["session"], False, None
                    )
                )
            elif event in ("publish-wednesday", "publish-thursday"):
                # A second client uses independent synthetic accounts and the
                # same HTTPS submit/review/publish sequence as the desktop.
                from test_team_office import Client, action, collect, source

                client = Client(Path(sys.argv[1]))
                head = next(
                    row
                    for row in client.home("clerk")["library"]["entries"]
                    if row["title"] == "包装确认" and row["status"] == "official"
                )
                day = "周三" if event == "publish-wednesday" else "周四"
                payload = source("交货日：" + day + "\n包装：托盘", "包装确认.txt")
                edit = client.apply(
                    "clerk",
                    collect(
                        head["title"], payload, doc=head["doc"], parent=head["version"]
                    ),
                )
                client.apply("planner", action("review", edit))
                client.apply("planner", action("publish", edit))
            elif event in ("parallel", "answer-second"):
                from test_team_office import Client, collect

                client = Client(Path(sys.argv[1]))
                if event == "parallel":
                    title = "演练 · 放行说明"
                    base = client.publish("包装：10 kg\n交期：周二\n", title)
                    for who, text in (
                        ("qa", "包装：20 kg\n交期：周三\n"),
                        ("clerk", "包装：10 kg\n交期：周五\n"),
                    ):
                        client.apply(
                            who,
                            collect(
                                title, text, doc=base["doc"], parent=base["version"]
                            ),
                        )
                else:
                    question = client.home("clerk")["coordination"]["issues"][0]
                    client.apply(
                        "clerk",
                        dict(
                            kind="respond",
                            reason="我核过装运安排，周三可以。",
                            **{k: question[k] for k in ("key", "doc", "version")},
                        ),
                    )
            elif event == "large":
                large_file(f)
            elif event == "abort":

                def interrupt(pos):
                    if pos > 32000:
                        f.lab.before_chunk = None
                        raise ConnectionAbortedError("synthetic truncation")

                f.lab.before_chunk = interrupt
            elif event == "drop":
                lose_receipt(f)
            elif event == "catalogue":
                print(encode(snapshot(f.a)), flush=True)
                continue
            else:
                raise ValueError("Unknown fixture")
            print("ok", flush=True)


if __name__ == "__main__":
    main()
