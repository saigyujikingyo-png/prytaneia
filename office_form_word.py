"""Fill tagged Word plain-text content controls, including table cells and headers."""

import re
from xml.sax.saxutils import escape

from office_form_grid import KEYS
from office_form_parts import WORD, REL, local, need, node, open_tag, patch, spans


def w(name):
    return node(name, WORD)


def controls(pkg):
    result = {}
    doc = pkg.xml["word/document.xml"]
    need(doc.tag == w("document") and len(doc.findall(w("body"))) == 1)
    referenced = set()
    for kind in ("header", "footer"):
        for ref in doc.iter(w(kind + "Reference")):
            target = pkg.rels["word/_rels/document.xml.rels"][
                ref.attrib[node("id", REL)]
            ]
            need(target[0] == kind and target[1] in pkg.parts)
            referenced.add(target[1])
    for name, tree in pkg.xml.items():
        if not name.startswith("word/"):
            continue
        if not re.fullmatch(r"word/(document|header\d+|footer\d+)\.xml", name):
            need(tree.find(".//" + w("sdt")) is None)
            continue
        indices = {x: i for i, x in enumerate(tree.iter(w("t")))}
        for item in tree.iter(w("sdt")):
            need(name == "word/document.xml" or name in referenced)
            need(
                len(item.findall(w("sdtPr"))) == len(item.findall(w("sdtContent"))) == 1
            )
            props = item.find(w("sdtPr"))
            body = item.find(w("sdtContent"))
            need(
                props is not None
                and body is not None
                and len(list(props.iter(w("tag")))) == 1
            )
            tag = props.find(w("tag")).attrib[w("val")]
            need(
                re.fullmatch(
                    r"hestia\.(?:customer|date|quantity|unit_price|amount)", tag
                )
            )
            need(
                props.find(w("text")) is not None
                and all(
                    local(x.tag) in ("alias", "tag", "id", "text", "rPr") for x in props
                )
            )
            need(not list(body.iter(w("sdt"))) and not list(body.iter(w("vanish"))))
            need(not list(body.iter(w("tab"))) and not list(body.iter(w("br"))))
            need(len(list(body.iter(w("p")))) <= 1)
            need(len(list(body.iter(w("drawing")))) == 0)
            key = tag[7:]
            fragments = list(body.iter(w("t")))
            need(key not in result and 1 <= len(fragments) <= 10)
            old = "".join(x.text or "" for x in fragments)
            need(len(old) <= 260 and (not old or old.isprintable()))
            result[key] = dict(
                path=name, indices=[indices[x] for x in fragments], old=old
            )
    need(set(result) == set(KEYS))
    return result


def discover(pkg):
    info = controls(pkg)
    cells = [
        dict(
            at="hestia." + k,
            value=info[k]["old"],
            formula=False,
            anchor=info[k]["path"].split("/")[-1],
        )
        for k in KEYS
    ]
    return dict(
        sheets=[
            dict(
                sheet="Word",
                suggested={k: "hestia." + k for k in KEYS},
                locations=cells,
                more=False,
            )
        ],
        hidden=0,
        flags=sorted(set(pkg.warnings) | {"document"}),
    )


def profile(pkg, choice):
    view = discover(pkg)
    fields = view["sheets"][0]["suggested"]
    need(choice == dict(sheet="Word", cells=fields), "remap_required")
    slots = controls(pkg)
    old = {k: slots[k]["old"] for k in KEYS}
    return dict(
        sheet="Word",
        cells=fields,
        labels={k: [fields[k], slots[k]["path"]] for k in fields},
        old=old,
        flags=view["flags"],
        hidden=0,
        capacity=1,
        slots=slots,
        formula=None,
    )


def render(pkg, metadata, values):
    parts = {}
    for name in {row["path"] for row in metadata["slots"].values()}:
        raw = pkg.parts[name]
        ranges = spans(raw, WORD, "t")
        changes = {}
        for key, row in metadata["slots"].items():
            if row["path"] != name or values[key] == row["old"]:
                continue
            pending = values[key]
            for index in row["indices"]:
                start, end = ranges[index]
                original = raw[start:end]
                head, tag = open_tag(original)
                if head.endswith(b"/>"):
                    head = head[:-2] + b">"
                # Keep each run's formatting. Reserve the last run for any overhang.
                prior = list(pkg.xml[name].iter(w("t")))[index].text or ""
                width = len(prior) if index != row["indices"][-1] else len(pending)
                chunk, pending = pending[:width], pending[width:]
                if chunk != chunk.strip() and b"xml:space" not in head:
                    head = head[:-1] + b' xml:space="preserve">'
                need(
                    not chunk
                    or chunk == chunk.strip()
                    or b'xml:space="preserve"' in head
                )
                changes[(start, end)] = (
                    head + escape(chunk).encode() + b"</" + tag + b">"
                )
        parts[name] = patch(raw, changes)
    return pkg.rebuild(parts)
