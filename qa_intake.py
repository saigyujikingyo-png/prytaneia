"""One synthetic office transfer, ten parallel employee decisions, review and recovery."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import threading

from office_authority import Office, Offline
from office_intake import apply_import, capacity, import_status, preview
from office_storage import MAX_INLINE, backup, release_restore, restore
from qa_backend import require
from qa_coordination import Client, loopback

PEOPLE = (
    "finance1",
    "finance2",
    "export",
    "owner",
    "admin",
    "warehouse",
    "buyer",
    "production",
    "sales",
    "quality",
)
NAMES = ("经办 清单.txt", "装箱单（附件）.bin", "共用规范.txt", "个人备忘.txt")
ATTACHMENT = b"S" * (MAX_INLINE + 1)


def packet(who):
    return [
        f"revision for {who}".encode(),
        ATTACHMENT,
        b"unchanged specification",
        f"private {who}".encode(),
    ]


def provision(client, directory):
    desks = {}
    for n, who in enumerate(PEOPLE):
        peer = PEOPLE[(n + 1) % len(PEOPLE)]
        folder = directory / who
        folder.mkdir(mode=0o700)
        for name, data in zip(NAMES, packet(who), strict=True):
            (folder / name).write_bytes(data)
        (folder / "未选中.txt").write_bytes(b"excluded")
        docs = []
        for j, name in enumerate(NAMES[:3]):
            d = client.call(who, "create", project="shared", title=who + " " + name)[
                "doc"
            ]
            rights = ["read", "publish", "download"]
            if who == "sales" and j == 0:
                rights.append("edit")  # Only this document has a second author.
            for action in rights:
                client.call(
                    who,
                    "grant",
                    doc=d,
                    whom="p:" + peer,
                    action=action,
                    active=True,
                    expires=None,
                )
            parent = None
            if j != 1:
                parent = client.issue(
                    who, d, "old" if j == 0 else packet(who)[2].decode()
                )
            docs.append({"doc": d, "parent": parent})
        desks[who] = dict(peer=peer, docs=docs)
    return desks


def receive(office, desks, directory):
    before = capacity(office)["object_bytes"]
    for who, desk in desks.items():
        folder = directory / who
        candidate = preview(office, who, folder, list(NAMES))
        require(not candidate["estimate"]["blockers"], "capacity")
        reply = apply_import(
            office, who, folder, candidate["plan"], candidate["pin"], "desk-intake"
        )
        desk["pin"] = candidate["pin"]
        desk["items"] = reply["items"]
        desk["charge"] = candidate["estimate"]["additional_object_bytes"]
        require(len(office.workspace(who)) == 4, "private count")
        for index, entry in enumerate(desk["docs"]):
            entry["item"] = reply["items"][index]
    added = capacity(office)["object_bytes"] - before
    require(
        added == len(ATTACHMENT) == sum(d["charge"] for d in desks.values()),
        "unique large storage",
    )
    return added


def negotiate(office, client, desks):
    for who, desk in desks.items():
        brief = client.call(who, "briefing")
        require(
            brief["intake"]["available"] == brief["intake"]["new"] == 4,
            "personal catch-up",
        )
        require(
            not any(name in json.dumps(brief, ensure_ascii=False) for name in NAMES),
            "filenames in summary",
        )
        client.call(who, "briefing.mark", revision=brief["revision"], nonce="seen")
        require(
            client.call(who, "briefing")["intake"]["new"] == 0,
            "mark repeated the arrival",
        )
        desk["seen"] = brief["intake"]["new"]
        # A colleague can review approved branches but cannot see private items.
        client.call(desk["peer"], "space.get", 404, item=desk["items"][3])
        view = client.call(who, "space.drafts.plan", entries=desk["docs"])
        require(
            [e["action"] for e in view["entries"]]
            == ["draft", "draft", "skip_identical"],
            "preview",
        )
        desk["confirmation"] = view["pin"]
    # A reviewer changes one document after preview. No sibling may slip through.
    sales = desks["sales"]
    target = sales["docs"][0]
    amended = client.issue(
        sales["peer"], target["doc"], "intervening", parent=target["parent"]
    )
    start = office.checkpoint()
    client.call(
        "sales",
        "space.drafts.create",
        409,
        entries=sales["docs"],
        pin=sales["confirmation"],
        nonce="stale",
    )
    require(start == office.checkpoint(), "stale submission partially committed")
    target["parent"] = amended
    reviewed = client.call("sales", "space.drafts.plan", entries=sales["docs"])
    require(sales["confirmation"] != reviewed["pin"], "stale confirmation")
    sales["confirmation"] = reviewed["pin"]

    barrier = threading.Barrier(len(PEOPLE))

    def commit(who):
        api = Client({who: client.tokens[who]})
        api.port = client.port
        desk = desks[who]
        args = dict(entries=desk["docs"], pin=desk["confirmation"], nonce="confirm")
        barrier.wait(10)
        receipt = api.call(who, "space.drafts.create", **args)
        require(
            receipt == api.call(who, "space.drafts.create", **args), "lost idempotence"
        )
        return receipt["entries"]

    start = office.checkpoint()
    with ThreadPoolExecutor(len(PEOPLE)) as workers:
        submitted = list(workers.map(commit, PEOPLE))
    require(office.checkpoint() - start == 20, "unexpected branch count")
    for who, rows in zip(PEOPLE, submitted, strict=True):
        desk = desks[who]
        for i, (entry, row) in enumerate(zip(desk["docs"], rows, strict=True)):
            doc = entry["doc"]
            require(
                entry["item"] == row["item"] and doc == row["doc"], "wrong material"
            )
            require(
                office.one("SELECT head FROM docs WHERE id=?", (doc,))[0]
                == entry["parent"],
                "unexpected publication",
            )
            if i == 2:
                require(
                    row["action"] == "skip_identical" and row["draft"] is None,
                    "unexpected review",
                )
                continue
            draft = row["draft"]
            peer = desk["peer"]
            require(office.read(peer, doc, draft) == packet(who)[i], "reviewed bytes")
            client.call(peer, "review", doc=doc, draft=draft)
            client.call(peer, "publish", doc=doc, v=draft, expected=entry["parent"])


def evidence(office, desks):
    rows = []
    for who, desk in desks.items():
        status = import_status(office, who, desk["pin"], "desk-intake")
        require(status["state"] == "committed", "missing intake receipt")
        for index, (item, payload) in enumerate(
            zip(status["progress"], packet(who), strict=True)
        ):
            require(item["item"] == desk["items"][index], "wrong receipt order")
            matches = item["visible_matches"]
            require(len(matches) == int(index == 2), "confirmed identical lineage")
            publications = item["visible_publications"]
            require(
                not item["visible_drafts"] and len(publications) == int(index < 2),
                "provenance",
            )
            reviewer = None
            if index < 3:
                doc = desk["docs"][index]["doc"]
                require(office.read(who, doc) == payload, "restored bytes differ")
                if index < 2:
                    require(
                        publications[0]["doc"] == doc and publications[0]["current"],
                        "wrong head",
                    )
                    review = office.one(
                        """SELECT r.actor,p.author,d.author,d.source
                           FROM versions p JOIN versions d ON p.source=d.id
                           JOIN reviews r ON r.draft=d.id WHERE p.id=?""",
                        (publications[0]["version"],),
                    )
                    require(
                        review is not None
                        and tuple(review)
                        == (
                            desk["peer"],
                            desk["peer"],
                            who,
                            "workspace:" + item["item"],
                        ),
                        "wrong review, publisher or submitted file",
                    )
                    reviewer = review["actor"]
                else:
                    require(
                        office.version(who, doc)["id"] == desk["docs"][index]["parent"]
                        and matches
                        == [
                            dict(
                                doc=doc,
                                version=desk["docs"][index]["parent"],
                                current=True,
                            )
                        ],
                        "unnecessary revision",
                    )
            else:
                require(
                    not office.one(
                        "SELECT 1 FROM versions WHERE source=?",
                        ("workspace:" + item["item"],),
                    ),
                    "private escape",
                )
            rows.append(
                dict(
                    owner=who,
                    file=NAMES[index],
                    size=len(payload),
                    sha256=sha256(payload).hexdigest(),
                    published=len(publications),
                    matched=len(matches),
                    reviewer=reviewer,
                    result="reviewed"
                    if publications
                    else "unchanged"
                    if matches
                    else "private",
                )
            )
    return rows


def run():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        now = [2_000_000_000.0]

        def enter(where):
            return Office(root / where, Offline(), workers=0, clock=lambda: now[0])

        office = enter("ledger")
        try:
            client = Client(office.seed(PEOPLE, {"shared": PEOPLE}))
            with loopback(office, client, None):
                desks = provision(client, root)
        finally:
            office.stop()
        office = enter("ledger")
        try:
            growth = receive(office, desks, root)
        finally:
            office.stop()
        office = enter("ledger")
        try:
            with loopback(office, client, None):
                negotiate(office, client, desks)
            original = evidence(office, desks)
            now[0] += 86401
            require(office.clean_workspace() == 40, "private expiry")
            trusted = backup(office, root / "snapshot")
        finally:
            office.stop()
        restore(root / "snapshot", root / "restored", trusted)
        release_restore(root / "restored", root / "snapshot", trusted)
        restored = enter("restored")
        try:
            require(
                not restored.one("SELECT 1 FROM workspaces"), "private item revived"
            )
            require(original == evidence(restored, desks), "recovered history")
            for who in PEOPLE:
                for name, data in zip(NAMES, packet(who), strict=True):
                    require((root / who / name).read_bytes() == data, "modified source")
        finally:
            restored.stop()
        return dict(
            synthetic=True,
            model="off",
            desks=len(desks),
            selected=len(original),
            noticed=sum(desk["seen"] for desk in desks.values()),
            submitted=sum(r["published"] for r in original),
            refreshed_after_conflict=1,
            large_logical_bytes=len(PEOPLE) * len(ATTACHMENT),
            large_added_bytes=growth,
            restored_checks=len(original),
            rows=original,
        )


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--out", required=True, type=Path)
    args = cli.parse_args()
    result = run()
    with args.out.open("x", encoding="utf-8") as out:
        json.dump(result, out, ensure_ascii=False, sort_keys=True, indent=2)
        out.write("\n")
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, sort_keys=True))
