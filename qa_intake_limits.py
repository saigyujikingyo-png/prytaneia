"""Synthetic 250 MiB selection through actual local object and ledger boundaries."""

import argparse
import hashlib
import json
from pathlib import Path
import tempfile

from central import Rejected
from office_authority import Office, Offline
from office_drafts import create, preview as plan_drafts
from office_intake import apply_import, capacity, import_status, preview
from office_storage import MAX_FILE, backup, restore, release_restore
from qa_backend import require

ACTOR = "purchasing"


def reject(code, fn, *args):
    try:
        fn(*args)
    except Rejected as exc:
        require(exc.status == code, "unexpected refusal")
        return exc.status
    raise AssertionError("Expected refusal")


def run(directory):
    folder = directory / "inbox"
    folder.mkdir(mode=0o700)
    names = ["装箱单 甲.bin", "装箱单 乙.bin"]
    block = bytes(range(256)) * 4096
    size = 250 << 20
    require(MAX_FILE == size, "single-file limit")
    hasher = hashlib.sha256()
    for i, name in enumerate(names):
        with (folder / name).open("xb") as f:
            for _ in range(250):
                f.write(block)
                if i == 0:
                    hasher.update(block)
    digest = hasher.hexdigest()
    with (folder / names[1]).open("ab") as f:
        f.write(b"+")
    (folder / "extra").write_bytes(b"+")
    app = Office(directory / "runtime", Offline(), workers=0)
    try:
        app.seed([ACTOR], {"order": [ACTOR]})
        denied_file = reject(413, preview, app, ACTOR, folder, [names[1]])
        with (folder / names[1]).open("rb+") as f:
            f.truncate(size)
        over = preview(app, ACTOR, folder, names + ["extra"])
        require("workspace" in over["estimate"]["blockers"], "missed owner quota")
        denied_owner = reject(
            429, apply_import, app, ACTOR, folder, over["plan"], over["pin"], "over"
        )
        require(not app.workspace(ACTOR) and not app.store.used(), "partial write")
        reviewed = preview(app, ACTOR, folder, names)
        plan = reviewed["plan"]
        require(all(r["sha256"] == digest for r in plan["files"]), "inventory bytes")
        receipt = apply_import(app, ACTOR, folder, plan, reviewed["pin"], "exact")
        repeat = apply_import(app, ACTOR, folder, plan, reviewed["pin"], "exact")
        require(repeat == receipt and len(set(receipt["items"])) == 2, "replay")
        logical = sum(row["size"] for row in app.workspace(ACTOR))
        require(
            logical == size * 2 and app._workspace_available(ACTOR) == 0,
            "logical charge",
        )
        doc = app.create(ACTOR, "order", "Packing", "create")["doc"]
        entries = [dict(item=receipt["items"][0], doc=doc, parent=None)]
        offer = plan_drafts(app, ACTOR, entries)
        proposal = create(app, ACTOR, entries, offer["pin"], "propose")
        draft = proposal["entries"][0]["draft"]
        app.review(ACTOR, doc, draft, "review")
        published = app.publish(ACTOR, doc, draft, None, "publish")["version"]
        totals = capacity(app)
        require(
            totals["object_bytes"] == size and totals["staging_bytes"] == 0,
            "resident bytes",
        )
        trusted = backup(app, directory / "backup")
    finally:
        app.stop()
    restore(directory / "backup", directory / "restore", trusted)
    release_restore(directory / "restore", directory / "backup", trusted)
    app = Office(directory / "restore", Offline(), workers=0)
    try:
        status = import_status(app, ACTOR, reviewed["pin"], "exact")["progress"]
        require(
            [len(x["visible_publications"]) for x in status] == [1, 0],
            "false publication",
        )
        require(
            status[0]["visible_publications"][0]["version"] == published,
            "version identity",
        )
        formal = app.attachment(ACTOR, doc)
        private = app.workspace_attachment(ACTOR, receipt["items"][1])
        require(
            (private.digest, private.size)
            == (formal.digest, formal.size)
            == (digest, size),
            "restore links",
        )
        check = hashlib.sha256()
        read = 0
        with app.store.verified(formal.digest, formal.size) as chunks:
            for chunk in chunks:
                read += len(chunk)
                check.update(chunk)
        require(read == size and check.hexdigest() == digest, "restored contents")
        return dict(
            synthetic=True,
            file_over_one=denied_file,
            owner_over_one=denied_owner,
            selected_bytes=logical,
            object_bytes=totals["object_bytes"],
            restored_read_bytes=read,
            sha256=digest,
            individual_publications=[len(r["visible_publications"]) for r in status],
        )
    finally:
        app.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = run(Path(tmp))
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(result, output, sort_keys=True, indent=2)
        output.write("\n")
    print(json.dumps(result, sort_keys=True))
