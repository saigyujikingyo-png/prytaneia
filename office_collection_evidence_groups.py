"""Deterministic, review-only comparisons of private extracted material."""

from collections import defaultdict
from datetime import date
import re

from central import encode
from office_files import fail, sha

PARSER_VERSION = "collection-static-1"
POLICY_VERSION = "collection-scope-1"
_SCOPE = ("product", "customer", "region", "purpose")
_COMPARE = ("shelf_life", "storage", "specification", "packaging", "unit")
_LABELS = {
    "product": (
        "产品编号",
        "产品型号",
        "产品",
        "型号",
        "product",
        "product code",
        "sku",
    ),
    "customer": ("客户", "客户名称", "客户编号", "customer", "customer id"),
    "region": ("地区", "适用地区", "区域", "region"),
    "purpose": ("用途", "适用用途", "purpose", "use"),
    "effective": ("生效", "生效日", "生效日期", "effective", "effective date"),
    "expires": ("截止日期", "失效日期", "有效期至", "expires", "expiry date"),
    "approval": (
        "批准依据",
        "批准编号",
        "批准人",
        "approval",
        "approval id",
        "approved by",
    ),
    "status": ("状态", "批准状态", "版本状态", "status", "approval status"),
    "revision": ("版本", "版本号", "修订号", "revision", "version"),
    "replaces": ("替代", "替代版本", "取代", "supersedes", "replaces"),
    "usage": ("使用依据", "使用记录", "usage"),
    "language": ("语言", "语种", "language"),
    "translation_of": ("翻译自", "译自", "translation of"),
    "document": ("文档编号", "文件编号", "document id", "document number"),
    "title": ("标题", "文件标题", "title"),
    "shelf_life": ("保质期", "shelf life", "shelf-life"),
    "storage": ("储存条件", "存储条件", "storage", "storage conditions"),
    "specification": ("规格", "规格值", "specification"),
    "packaging": ("包装", "packaging"),
    "unit": ("单位", "unit"),
}
_KEYS = {label: key for key, labels in _LABELS.items() for label in labels}
_VOID = {
    "作废",
    "已作废",
    "历史版",
    "失效",
    "已失效",
    "已替代",
    "obsolete",
    "expired",
    "revoked",
    "superseded",
}
_DRAFT = {
    "草稿",
    "未批",
    "未批准",
    "待审批",
    "待批准",
    "draft",
    "unapproved",
    "pending",
}
_APPROVED = {"已批准", "已审批", "approved"}
_UNKNOWN = {"?", "待定", "未知", "不详", "不清楚", "unknown", "n/a", "none", "待确认"}
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _label(value):
    return _KEYS.get(" ".join(value.rstrip(":：").split()).casefold())


def _fields(report):
    locations, formulas = report["locations"], report.get("formulas", {})
    result = defaultdict(list)
    seen = set()

    def add(key, location, value, label):
        v = value.strip()
        item = dict(location=location, value=v, label=label)
        if (
            key
            and location not in formulas
            and 0 < len(v) <= 256
            and v.isprintable()
            and (key, location, v, label) not in seen
        ):
            seen.add((key, location, v, label))
            result[key].append(item)

    # Unstructured prose, file names, submission counts and hints are never votes.
    for loc, value in locations.items():
        if loc in formulas:
            continue
        for line in value.splitlines():
            match = re.fullmatch(r"([^:：]{1,40})[:：](.{1,256})", line.strip())
            if match:
                add(_label(match[1]), loc, match[2], loc)

    headers = {}
    for table, cells in report.pop("rows", []):
        labels = {
            c: _label(locations[loc]) for c, loc in cells.items() if loc not in formulas
        }
        known = {c: (k, cells[c]) for c, k in labels.items() if k}
        if len(known) >= 2:
            headers[table] = known
        elif table in headers:
            for c, (key, label) in headers[table].items():
                if c in cells:
                    add(key, cells[c], locations[cells[c]], label)
        elif len(cells) == 2:
            left, right = cells.values()
            if left not in formulas:
                add(_label(locations[left]), right, locations[right], left)
    return dict(result)


def _one(report, key):
    values = {v["value"] for v in report["fields"].get(key, ())}
    return values.pop() if len(values) == 1 else ""


def _iso(value):
    if _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return ""


def describe(report):
    report["fields"] = fields = _fields(report)
    flags = set(report["flags"])
    scope = {k: _one(report, k) for k in _SCOPE}
    if any(not _one(report, key) for key in fields):
        flags.add("ambiguous_fields")
    if not all(v and v.casefold() not in _UNKNOWN for v in scope.values()):
        flags.add("incomplete_scope")
    effective = _iso(_one(report, "effective"))
    expires = _iso(_one(report, "expires"))
    if (
        (not effective and "effective" in fields)
        or ("expires" in fields and not expires)
        or (expires and expires < effective)
    ):
        flags.add("invalid_dates")
    states = {v["value"].casefold() for v in fields.get("status", ())}
    approval = _one(report, "approval").casefold()
    if states & _VOID:
        status = "historical"
    elif states & _DRAFT:
        status = "draft"
    elif (
        not flags
        and effective
        and approval
        and approval not in _UNKNOWN | _DRAFT | _VOID
        and states <= _APPROVED
        and states
    ):
        status = "current_candidate"
    else:
        status = "uncertain"
    if status != "current_candidate":
        flags.add(status)
    if "translation_of" in fields:
        flags.add("translation")
    if "replaces" in fields:
        flags.add("replacement_claim")
    return dict(
        report,
        flags=sorted(flags),
        scope=scope,
        status=status,
        effective=effective,
        expires=expires,
    )


def _basis(report):
    return tuple(report["scope"][k] for k in _SCOPE) + (_one(report, "document"),)


def _period(report):
    return report["effective"], report["expires"]


def _usable(report):
    return not (
        report["quarantined"]
        or {
            "ambiguous_fields",
            "invalid_dates",
            "incomplete_scope",
            "hidden_cells",
            "merged_cells",
            "formatted_number",
            "ocr_only",
        }
        & set(report["flags"])
    )


def _norm(field, value):
    # Literal months only. No guessed day/year equivalence.
    if field == "shelf_life":
        match = re.fullmatch(r"([0-9]{1,4})\s*(?:个月|月|months?)", value, re.I)
        if match:
            return str(int(match[1])) + " months"
    return value


def _translation(reports):
    languages = {_one(r, "language").casefold() for r in reports} - {""}
    return len(languages) > 1 or any("translation_of" in r["fields"] for r in reports)


def _conflicts(reports):
    results = []
    for key in _COMPARE:
        choices = defaultdict(list)
        seen = set()
        for r in reports:
            for item in r["fields"].get(key, ()):
                seen.add(r["digest"])
                choices[_norm(key, item["value"])].append(
                    dict(item, digest=r["digest"])
                )
        if len(choices) > 1 and len(seen) > 1:
            results.append(
                dict(field=key, alternatives=[choices[v] for v in sorted(choices)])
            )
    return results


def _shared(left, right):
    for key in ("project", "parser", "policy"):
        if not left.get(key) or left[key] != right.get(key):
            fail(409, "Evidence requires one current authorization domain and parser")
    if left["policy"] != POLICY_VERSION or left["parser"] not in {
        PARSER_VERSION + "-no-ocr",
        PARSER_VERSION + "-paddleocr-v5",
    }:
        fail(409, "Evidence policy changed")


def _similar(left, right):
    # Only a pairwise curator hint. Avoid an unbounded all-pairs comparison.
    def tokens(r):
        text = " ".join(r["locations"].values())[:16000]
        return set(re.findall(r"[a-z0-9._-]+|[\u3400-\u9fff]", text.casefold()))

    a, b = tokens(left), tokens(right)
    return len(a & b) >= 5 and 5 * len(a & b) >= 4 * len(a | b)


def compare(left, right):
    """Describe differences. Never synthesize an authority, a winner or a merge."""
    _shared(left, right)
    flags, conflicts = set(), []
    if left["quarantined"] or right["quarantined"]:
        flags.add("quarantined")
    elif left["digest"] == right["digest"]:
        flags.add("same_content")
    elif _basis(left) != _basis(right):
        flags.add("different_scope")
    elif _period(left) != _period(right):
        flags.add("different_period")
    else:
        confirmed_scope = _usable(left) and _usable(right)
        flags.add("same_scope" if confirmed_scope else "uncertain_scope")
        title = _one(left, "title")
        if title and title == _one(right, "title"):
            flags.add("same_title")
        if len(left["fields"].keys() & right["fields"].keys()) >= 3:
            flags.add("similar_fields")
        # A pairwise display can show a difference even if the scope
        # still needs verification. group() never auto-groups these rows.
        if left["scope"]["product"] or "same_title" in flags:
            conflicts = _conflicts([left, right])
        translated = _translation([left, right])
        if translated:
            flags.add("translation_mismatch" if conflicts else "translation_candidate")
        if conflicts:
            flags.add("field_conflict")
        elif (
            confirmed_scope
            and not translated
            and left["format"] != right["format"]
            and _similar(left, right)
        ):
            flags.add("format_copy_candidate")
        elif _similar(left, right):
            flags.add("similar_text")
    return dict(
        flags=sorted(flags),
        conflicts=conflicts,
        statuses=[left["status"], right["status"]],
    )


def _pin(*items):
    return sha(encode([POLICY_VERSION, *items]).encode())


def _as_of(r, today):
    if today and _usable(r) and r["status"] == "current_candidate":
        if r["effective"] > today:
            return "scheduled"
        if r["expires"] and r["expires"] < today:
            return "historical"
    return r["status"]


def _replacements(entries, today):
    # No relation inferred from filenames, time stamps or revision numbering.
    revisions, claims = defaultdict(list), defaultdict(list)
    for cid, row in entries.items():
        if not today or not _usable(row):
            continue
        revision = _one(row, "revision")
        if revision:
            revisions[_basis(row), revision].append(cid)
        target = _one(row, "replaces")
        if (
            target
            and revision
            and _as_of(row, today) == "current_candidate"
            and "translation_of" not in row["fields"]
        ):
            claims[_basis(row), target].append(cid)
    links = {}
    for key, ids in claims.items():
        previous = revisions[key]
        if len(previous) == len(ids) == 1:
            new, old = entries[ids[0]], entries[previous[0]]
            if (
                old["status"] == "current_candidate"
                and old["effective"] < new["effective"]
                and _one(old, "replaces") != _one(new, "revision")
                and not _translation([old, new])
                and len(revisions[_basis(new), _one(new, "revision")]) == 1
            ):
                links[previous[0]] = ids[0]
    return links


def group(records, *, as_of=None):
    """Build a replayable private report from one authorized frozen selection.

    Each record is (authority-checked source ID, inspect result). No withdrawn
    item or mixed grants may be supplied by the caller. No rights are conferred.
    """
    today = as_of.isoformat() if type(as_of) is date else as_of
    if today is not None and (type(today) is not str or not today or not _iso(today)):
        fail(400, "Invalid evidence date")
    sources, entries, ids, digests = defaultdict(list), {}, set(), set()
    first = None
    for source, report in records:
        if (
            type(source) is not str
            or not 1 <= len(source) <= 160
            or not source.isprintable()
            or source in ids
        ):
            fail(409, "Ambiguous source identity")
        first = first or report
        _shared(first, report)
        ids.add(source)
        digests.add(report["digest"])
        ext = report["format"]
        family = {".md": ".txt", ".jpeg": ".jpg"}.get(ext, ext)
        cid = _pin(report["project"], report["parser"], family, report["digest"])
        sources[cid].append(source)
        if cid in entries and any(
            report.get(k) != entries[cid].get(k)
            for k in (
                "locations",
                "formulas",
                "sheets",
                "ocr",
                "size",
                "flags",
                "fields",
                "scope",
                "status",
                "quarantined",
                "effective",
                "expires",
            )
        ):
            fail(409, "Inconsistent evidence for duplicate content")
        entries[cid] = report
    links = _replacements(entries, today)
    candidates, quarantined, groups, questions = [], [], defaultdict(list), []
    for cid, r in sorted(entries.items()):
        item = dict(
            candidate_id=cid,
            digest=r["digest"],
            source_ids=sorted(sources[cid]),
            flags=r["flags"],
        )
        if r["quarantined"]:
            quarantined.append(item)
            continue
        status = "historical" if cid in links else _as_of(r, today)
        candidates.append(
            dict(
                item,
                scope=r["scope"],
                effective=r["effective"],
                expires=r["expires"],
                status=status,
                fields=r["fields"],
                sheets=r.get("sheets", {}),
                replacement_candidate=links.get(cid),
            )
        )
        # Keep uncertain scopes separate. No accidental "all unknowns" bucket.
        gid = _pin(r["project"], _basis(r), _period(r)) if _usable(r) else cid
        groups[gid].append(cid)

    by_id = {c["candidate_id"]: c for c in candidates}
    for gid, members in sorted(groups.items()):
        active = [
            entries[cid]
            for cid in members
            if by_id[cid]["status"] in ("current_candidate", "uncertain")
        ]
        if len(active) < 2:
            continue
        for conflict in _conflicts(active):
            relevant = {
                c["digest"] for choice in conflict["alternatives"] for c in choice
            }
            translated = _translation([r for r in active if r["digest"] in relevant])
            questions.append(
                dict(
                    question_id=_pin(gid, conflict),
                    group_id=gid,
                    scope=active[0]["scope"],
                    effective=active[0]["effective"],
                    expires=active[0]["expires"],
                    reason="translation_mismatch" if translated else "field_conflict",
                    **conflict,
                )
            )
    return dict(
        as_of=today,
        candidates=candidates,
        quarantined=quarantined,
        questions=questions,
        groups=[
            dict(group_id=gid, candidate_ids=cids)
            for gid, cids in sorted(groups.items())
        ],
        counts=dict(
            paths=len(ids),
            unique_content=len(digests),
            candidates=len(candidates),
            groups=len(groups),
            quarantined=len(quarantined),
            questions=len(questions),
        ),
    )
