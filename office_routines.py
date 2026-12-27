"""A personal, one-shot condition over current authorized Office evidence.

The language stage can only suggest a family. The employee selects a concrete
source, exact predicate and expiry. Neither the sentence nor model tokens enter
the durable program. Live evidence is required again at acknowledgment.
"""

from datetime import datetime, timedelta
import json
import re
import unicodedata

from central import encode
from office_delivery_notes import end_of
from office_files import fail
from office_library import digest, exact
from office_resume import ZONE
from office_storage import DIGEST
from office_watch_sources import CHOICES, choices, met

NEXT = {
    "availability": "choose_stock",
    "dispatch": "choose_delivery",
    "publication": "choose_document",
    "answers": "choose_question",
    "uncertain": "ask_human",
}
# A small explicit offline grammar. Partial matches and compound requests must
# not silently lose a qualifier. Templates double as accessible starter chips.
PHRASES = {
    "availability": r"(?:仓库)?(?:有货了?|库存(?:够了?|不足|有变化|补齐)|可用量(?:充足|不足|达到需求)|能配齐了?|货到齐了?)",
    "dispatch": r"(?:交期(?:有变(?:化)?|变了|有风险)|最早可发日(?:期)?(?:有变(?:化)?|变化|变了)|(?:无法|不能)按期发货|发货日期(?:有变化|变了)|有延期风险|可以按期发货)",
    "publication": r"(?:正式版(?:更新了?|发布了?|有变化)|(?:文件|资料)?(?:有|发布)新(?:的)?正式版|新正式版(?:生效|发布))",
    "answers": r"(?:核对(?:意见)?有新?回复|有新回复|(?:答复|回复)(?:都)?(?:到齐|收齐)了?|收齐(?:全部)?(?:答复|回复))",
}
LABELS = dict(start="开始跟进", stop="停止跟进", ack="确认已核实")
MAX_RUNNING = 12
MAX_DAYS = 30


def classify(resolve, *, runtime=None, complete=None):
    """Optional private model route for explicit lab tests, never an executor."""
    if (runtime is None) != (complete is None):
        raise ValueError
    card = resolve()
    if card.task != "followup" or card.clarification:
        return "uncertain", "clarify"
    (text,) = card.observations
    compact = re.sub(r"[ ,。!]+", "", unicodedata.normalize("NFKC", text))
    matches = [
        k
        for k, phrase in PHRASES.items()
        if re.fullmatch(
            rf"(?:请|如果|等|当)?{phrase}(?:后|时|的时候)?(?:请|再|就|记得|请记得)?(?:提醒我|通知我|告诉我一声|跟我说一声|叫我一声)",
            compact,
        )
    ]
    found = matches[0] if len(matches) == 1 else "uncertain"
    via = "rules"
    if runtime is not None:
        from office_fixed_codex import recommend

        suggested = recommend(resolve, runtime, complete)
        if (
            not suggested.review_only
            or suggested.revision != card.revision
            or suggested.result != found
        ):
            return "uncertain", "clarify"
        via = "model+rules"
    card.accept(
        encode(dict(task="followup", result=found, evidence=1, next=NEXT[found]))
    )
    card.recheck(resolve)
    return found, via


def _narrow(topic, text):
    """An explicit direction must never become its opposite in the picker."""
    phrase = unicodedata.normalize("NFKC", text)
    if topic == "availability":
        if "有变化" in phrase:
            return None
        return "short" if "不足" in phrase else "covered"
    if topic == "dispatch":
        if "变" in phrase:
            return "date"
        return "aligned" if "可以按期" in phrase else "late"
    if topic == "answers":
        return "all" if "齐" in phrase else "more"
    return "new" if topic == "publication" else None


def suggest(spaces, session, message):
    from office_fixed_sources import LiveDesk

    exact(message, "op", "text")
    text = message["text"]
    if type(text) is not str or len(text) > 240:
        fail(400)
    app = spaces.app
    actor = spaces.require(session)
    try:
        topic, via = classify(
            LiveDesk(spaces, session).requested_followup(text.strip())
        )
    except ValueError:
        topic, via = "uncertain", "clarify"
    rows, limited = {}, False
    if topic != "uncertain":
        rows, limited = choices(app, actor, topic)
    preferred = _narrow(topic, text)
    if preferred:
        for reading in rows.values():
            modes = reading.view["modes"]
            reading.view["modes"] = (
                {preferred: modes[preferred]} if preferred in modes else {}
            )
    today = datetime.fromtimestamp(app.now(), ZONE).date()
    return dict(
        topic=topic,
        via=via,
        sources=[v.view for v in rows.values()],
        limited=limited,
        today=today.isoformat(),
        default=(today + timedelta(days=6)).isoformat(),
        last=(today + timedelta(days=MAX_DAYS - 1)).isoformat(),
    )


def _open(a, actor):
    """The same command receipts provide an append-only program and terminal."""
    rows = a.db.execute(
        """SELECT c.target, c.at, r.reply FROM changes c
            JOIN receipts r ON r.actor=c.actor AND r.op='routine.start' AND r.nonce=c.target
            WHERE c.kind='routine.start' AND c.actor=?
            AND NOT EXISTS (SELECT 1 FROM receipts done WHERE done.actor=c.actor
                            AND done.op='routine.end' AND done.nonce=c.target)
            ORDER BY c.id DESC""",
        (actor,),
    )
    return {r["target"]: (r["at"], json.loads(r["reply"])) for r in rows}


def _view(key, started, row, current, now):
    expired = now >= row["until"]
    shown = None
    if expired:
        state = "expired"
    elif not current or current.scope != row["scope"]:
        state = "unknown"
    else:
        shown = current.view
        state = "ready" if met(row["mode"], row["value"], current.value) else "waiting"
    return dict(
        id=key,
        started=started,
        state=state,
        source=shown,
        initial=row["detail"] if shown else None,
        through=row["through"],
        mode=row["mode"],
        condition=CHOICES[row["topic"]][row["mode"]],
        revision=digest(["routine.state/1", key, state, shown]),
        actions=["ack", "stop"] if state == "ready" else ["stop"],
    )


def personal(a, actor):
    opened = _open(a, actor)
    values = {}
    for topic in CHOICES:
        keys = {
            row["target"]
            for _, row in opened.values()
            if row["topic"] == topic and row["until"] > a.now()
        }
        if keys:
            values.update(choices(a, actor, topic, keys)[0])
    return [
        _view(k, started, row, values.get(row["target"]), a.now())
        for k, (started, row) in opened.items()
    ]


def _date(a, day):
    try:
        deadline = end_of(day)
    except (ValueError, TypeError, OSError, OverflowError):
        fail(400)
    if not a.now() < deadline <= a.now() + MAX_DAYS * 86400:
        fail(400, "Select a date within 30 office days")
    return deadline


def _start(a, actor, intent, opened):
    exact(intent, "kind", "action", "target", "revision", "topic", "mode", "through")
    target, topic, mode = intent["target"], intent["topic"], intent["mode"]
    if len(opened) >= MAX_RUNNING or any(
        r["target"] == target and r["until"] > a.now() for _, r in opened.values()
    ):
        fail(409, "Already following or at limit")
    current = choices(a, actor, topic, {target})[0].get(target)
    if not current or current.view["revision"] != intent["revision"]:
        fail(409, "Refresh the selected source")
    if type(mode) is not str or mode not in current.view["modes"]:
        fail(409)
    through = intent["through"]
    deadline = _date(a, through)
    record = dict(
        target=target,
        topic=topic,
        mode=mode,
        scope=current.scope,
        value=current.value,
        revision=current.view["revision"],
        detail=current.view["detail"],
        through=through,
        until=deadline,
    )
    a._valid_until(min(deadline, current.view.get("expires", deadline)))
    view = _view(None, None, record, current, a.now())
    return view, record


def proposal(a, actor, intent):
    target, action = intent.get("target"), intent.get("action")
    if (
        type(target) is not str
        or not DIGEST.fullmatch(target)
        or type(action) is not str
        or action not in LABELS
    ):
        fail(400)
    opened = _open(a, actor)
    if action == "start":
        view, record = _start(a, actor, intent, opened)
    else:
        exact(intent, "kind", "action", "target", "revision")
        if target not in opened:
            fail(409, "Refresh your personal work")
        view = next(v for v in personal(a, actor) if v["id"] == target)
        if view["revision"] != intent["revision"] or action not in view["actions"]:
            fail(409, "Refresh the condition")
        record = dict(target=target, action=action, revision=view["revision"])
        if view["source"]:
            record["evidence"] = view["source"]["revision"]
            a._valid_until(opened[target][1]["until"])
    boundary = a._next_boundary()
    if boundary is not None:
        a._valid_until(boundary)
    fields = dict(
        company=(view["source"] or {}).get("company", ""),
        category="",
        entries=[],
        routine=view,
        action=action,
        decision=LABELS[action],
    )
    return fields, record, []


def save(a, actor, plan, intent, key):
    fields, record, _ = proposal(a, actor, intent)
    if any(plan[k] != v for k, v in fields.items()):
        fail(409, "Refresh the personal condition")
    if fields["action"] == "start":
        target, op = key, "routine.start"
    else:
        target, op = intent["target"], "routine.end"
    a.remember(actor, op, target, record, lambda: record)
    a.event(op, target, actor)
    return dict(target=target)
