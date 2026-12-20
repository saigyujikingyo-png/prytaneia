"""Reconcile timing with the frozen synthetic Office prompt set and offline scores."""

from argparse import ArgumentParser
from hashlib import sha256
from itertools import islice
from pathlib import Path
from statistics import median

from central import encode
from qa_model_candidates import TP2_SOURCES, parse, require
from qa_model_loopback import (
    SCHEMA_SHA256,
    COMPARISON_SHA256,
    OPTIONS_SHA256,
    WIDTHS,
    completed_prefix,
    wave_stats,
)
from qa_model_workload import grade, panel, score


def digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def distribution(numbers):
    values = sorted(numbers)
    if not values:
        return {"count": 0}
    return {
        "count": len(values),
        "min": values[0],
        "p50": median(values),
        "p95": values[(95 * len(values) - 1) // 100],
        "max": values[-1],
    }


def openai_parts(chat):
    """Render the observed vLLM 'openai' message format, including system text."""
    require([m["role"] for m in chat] == ["system", "user"], "two text messages")
    require(all(type(m["content"]) is str for m in chat), "text panel only")
    return [
        dict(role=m["role"], content=[dict(type="text", text=m["content"])])
        for m in chat
    ]


def tokens_for(snapshot, checkpoint, cases):
    """Render using the pinned fast tokenizer files, without model-repository Python."""
    from tokenizers import Tokenizer
    from transformers import PreTrainedTokenizerFast

    spec = parse(TP2_SOURCES.read_bytes())[checkpoint]
    prefix = (
        "tokenizer-compat/"
        if "tokenizer-compat/chat_template.jinja" in spec["files"]
        else ""
    )

    def read(filename):
        rel = prefix + filename
        raw = (snapshot / rel).read_bytes()
        require(
            sha256(raw).hexdigest() == spec["files"][rel]["sha256"], "tokenizer hash"
        )
        return raw

    tokenizer = Tokenizer.from_buffer(read("tokenizer.json"))
    config = parse(read("tokenizer_config.json"))
    template = read("chat_template.jinja").decode()
    wrapper = PreTrainedTokenizerFast(
        tokenizer_object=tokenizer,
        chat_template=template,
        **{
            key: config[key]
            for key in ("bos_token", "eos_token", "pad_token")
            if config.get(key)
        },
    )
    special = {i for i, v in tokenizer.get_added_tokens_decoder().items() if v.special}
    patterns = set()
    result = {}
    for row, _, _ in cases:
        rendered = wrapper.apply_chat_template(
            openai_parts(row["messages"]),
            add_generation_prompt=True,
            tokenize=False,
            enable_thinking=False,
        )
        data = row["messages"][1]["content"]
        require(rendered.count(data) == 1, "data rewritten")
        require(
            not special.intersection(
                tokenizer.encode(data, add_special_tokens=False).ids
            ),
            "special input token",
        )
        ids = tokenizer.encode(rendered, add_special_tokens=False).ids
        patterns.add(tuple(t for t in ids if t in special))
        result[row["id"]] = dict(
            prompt_tokens=len(ids), prompt_ids_sha256=digest(encode(ids))
        )
    require(len(patterns) == 1 and next(iter(patterns)), "role markers changed")
    return result


def check_wave(events, answers, keys, wave, tokens, ids):
    # The whole batch has durable intents before dispatch. Receipt order within a wave is free.
    intents = list(islice(events, len(keys)))
    expected = [dict(state="intent", id=k, wave=wave) for k in keys]
    require(intents == expected, "intent order")
    batch = list(islice(events, len(keys)))
    return check_responses(batch, answers, keys, wave, tokens, ids)


def check_responses(batch, answers, keys, wave, tokens, ids):
    require(
        len(batch) == len(keys) and {r["id"] for r in batch} == set(keys),
        "response coverage",
    )
    for event in batch:
        key = event["id"]
        require(event["wave"] == wave, "receipt wave")
        require(
            all(
                type(event[f]) is int and event[f] >= 0
                for f in ("elapsed_ns", "client_wait_ns")
            )
            and event["elapsed_ns"] > 0,
            "invalid duration",
        )
        first = event["first_content_ns"]
        if first is not None:
            require(
                type(first) is int and 0 < first <= event["elapsed_ns"],
                "first content timing",
            )
        if event["state"] == "returned":
            require(
                type(answers[key]) is str
                and answers[key]
                and first is not None
                and digest(answers[key]) == event["text_sha256"],
                "response bytes",
            )
        else:
            require(
                answers[key] is None and "text_sha256" not in event,
                "incomplete answer published",
            )
            if event["state"] == "unknown":
                require(
                    "usage" not in event and bool(event["error"]), "unverified usage"
                )
                continue
            require(
                event["state"] == "no_answer"
                and (
                    event["reason"] == "length"
                    or (event["reason"] == "stop" and first is None)
                ),
                "bad terminal",
            )
        usage = event["usage"]
        require(
            usage["prompt_ids_sha256"] == tokens[key]["prompt_ids_sha256"]
            and type(usage["prompt_tokens"]) is int
            and usage["prompt_tokens"] == tokens[key]["prompt_tokens"]
            and type(usage["completion_tokens"]) is int
            and 0 < usage["completion_tokens"] <= 384,
            "token counts or IDs",
        )
        request_id = usage["response_id_sha256"]
        require(
            isinstance(request_id, str)
            and len(request_id) == 64
            and all(c in "0123456789abcdef" for c in request_id)
            and request_id not in ids,
            "duplicate or invalid response ID",
        )
        ids.add(request_id)
    return batch


def read_part(
    folder,
    declaration_target,
    keys,
    width,
    offset,
    rows_expected,
    tokens,
    ids,
    prior=None,
    schema_sha256=None,
):
    manifest = parse((folder / "returns.json").read_bytes())
    report = parse((folder / "waves.json").read_bytes())
    events = iter(map(parse, (folder / "attempts.jsonl").read_bytes().splitlines()))
    declaration = next(events)
    require(
        declaration["state"] == "declared"
        and declaration.get("schema_sha256") == schema_sha256
        and declaration["enable_thinking"] is False
        and declaration.get("measure_tokens") is True,
        "declaration",
    )
    for item in (declaration, report):
        require(
            item.get("prior_sha256") == prior
            and item.get("offset", 0) == offset
            and type(item.get("offset", 0)) is int
            and type(item["concurrency"]) is int
            and item["concurrency"] == width,
            "wrong prefix or width",
        )
    for first in (declaration, manifest):
        require(
            all(first[k] == v for k, v in declaration_target.items()),
            "wrong panel, checkpoint, or revision",
        )
    require(
        report["requests_sha256"] == declaration_target["requests_sha256"],
        "wrong wave panel",
    )
    expected = keys[offset : offset + rows_expected]
    require(
        [x["id"] for x in manifest["rows"]] == expected
        and all(set(x) == {"id", "text"} for x in manifest["rows"]),
        "panel order",
    )
    answers = {row["id"]: row["text"] for row in manifest["rows"]}
    checked = []
    waves = []
    for at in range(0, len(expected), width):
        wave = (offset + at) // width + 1
        batch = check_wave(
            events, answers, expected[at : at + width], wave, tokens, ids
        )
        checked.extend(batch)
        waves.append(dict(wave=wave, **wave_stats(batch)))
    remaining = len(keys) - offset - rows_expected
    require(
        next(events, None) is None and waves == report["waves"],
        "unmatched wave or extra event",
    )
    require(
        report["not_started"] == remaining
        and report["complete"]
        is (not remaining and all(v is not None for v in answers.values())),
        "inconsistent completion",
    )
    return checked, waves, answers


def without_json_fence(text):
    """Diagnostic only. One exact JSON Markdown wrapper, no other repairs."""
    if (
        type(text) is str
        and text.startswith("```json\n")
        and text.endswith("\n```")
        and text.count("```") == 2
    ):
        return text[8:-4]
    return text


def evaluate_group(
    folder,
    checkpoint,
    cases,
    tokens,
    ids,
    width,
    prefix=None,
    grader=score,
    schema_sha256=None,
):
    keys = [x["id"] for x, _, _ in cases]
    h = digest("".join(encode(x) + "\n" for x, _, _ in cases))
    target = dict(
        requests_sha256=h,
        checkpoint=checkpoint,
        revision=parse(TP2_SOURCES.read_bytes())[checkpoint]["revision"],
    )
    checked = []
    waves = []
    answers = {}
    offset = 0
    prior = None
    if prefix is not None:
        path = prefix / "attempts.jsonl"
        prior = sha256(path.read_bytes()).hexdigest()
        offset = completed_prefix(path, prior, keys, checkpoint, width, h)
        checked, waves, answers = read_part(
            prefix, target, keys, width, 0, offset, tokens, ids
        )
    done, more, suffix = read_part(
        folder,
        target,
        keys,
        width,
        offset,
        len(keys) - offset,
        tokens,
        ids,
        prior,
        schema_sha256,
    )
    checked.extend(done)
    waves.extend(more)
    answers.update(suffix)
    rows = [dict(id=k, text=v) for k, v in answers.items()]
    summary = grader(rows, cases)
    adjusted = [dict(id=k, text=without_json_fence(v)) for k, v in answers.items()]
    if rows != adjusted:
        diagnostic = grader(adjusted, cases)
        summary["fence_diagnostic"] = dict(
            wrappers=sum(a != b for a, b in zip(rows, adjusted, strict=True)),
            breakdown=diagnostic["breakdown"],
            all_variants_correct=diagnostic["all_variants_correct"],
        )
    ok = [r for r in checked if r["state"] == "returned"]
    measured = [r["usage"] for r in checked if "usage" in r]
    summary.update(
        concurrency=width,
        segments=[offset, len(keys) - offset] if offset else [len(keys)],
        unknown=sum(r["state"] == "unknown" for r in checked),
        terminal_no_answer=sum(r["state"] == "no_answer" for r in checked),
        first_content_ns=distribution(x["first_content_ns"] for x in ok),
        complete_ns=distribution(x["elapsed_ns"] for x in ok),
        queued_to_complete_ns=distribution(
            x["elapsed_ns"] + x["client_wait_ns"] for x in ok
        ),
        active_calls_max=max(w["peak_calls"] for w in waves),
        full_waves=sum(w["requests"] == width for w in waves),
        waves_reaching_width=sum(w["peak_calls"] == width for w in waves),
        measured_token_pairs=len(measured),
        prompt_tokens=sum(x["prompt_tokens"] for x in measured),
        completion_tokens=sum(x["completion_tokens"] for x in measured),
        sum_of_wave_spans_ns=sum(w["last_call_ns"] for w in waves),
    )
    return summary, answers


def compared_to_serial(cases, serial, current):
    pairs = 0
    deltas = dict(action=0, evidence=0, gap=0)
    byte_matches = 0
    same_semantics = 0
    gains = losses = 0
    for row, target, _ in cases:
        a, b = serial[row["id"]], current[row["id"]]
        if a is not None and a == b:
            byte_matches += 1
        x, y = grade(a, target), grade(b, target)
        gains += int(y.get("exact", False) and not x.get("exact", False))
        losses += int(x.get("exact", False) and not y.get("exact", False))
        if not (x["format"] and y["format"]):
            continue
        left, right = parse(a), parse(b)
        pairs += 1
        same_semantics += int(left == right)
        for field in deltas:
            deltas[field] += int(left[field] != right[field])
    return dict(
        same_generated_text=byte_matches,
        valid_pairs=pairs,
        excluded_pairs=len(cases) - pairs,
        all_fields_equal=same_semantics,
        different_fields=deltas,
        exact_gains=gains,
        exact_losses=losses,
    )


def capacity_cases():
    from inference import messages
    from qa_tp2_capacity import sheets

    return [
        (dict(id=key, messages=messages(run)), want, asked)
        for batch in sheets()
        for key, run, asked, want in batch
    ]


def read_capacity(folder, checkpoint, cases, tokens, slots=10, *, ids=None):
    """Validate the independent long-document panel against the source rows."""
    rows = iter(
        parse(raw) for raw in (folder / "attempts.jsonl").read_bytes().splitlines()
    )
    revision = parse(TP2_SOURCES.read_bytes())[checkpoint]["revision"]
    require(type(slots) is int and slots in (2, 10), "capacity slots")
    declaration = dict(state="declared", checkpoint=checkpoint, revision=revision)
    if slots != 10:
        declaration["slots"] = slots
    require(next(rows, None) == declaration, "capacity target")
    require(
        len(cases) == 30 and len({c["id"] for c, _, _ in cases}) == 30, "document count"
    )
    if ids is None:
        ids = set()
    previous = len(ids)
    results = []
    spans = []
    for index in range(3):
        group = cases[index * 10 : (index + 1) * 10]
        keys = [c["id"] for c, _, _ in group]
        wave = index + 1
        require(
            next(rows, None) == dict(state="intent", wave=wave, ids=keys),
            "capacity intent",
        )
        batch = list(islice(rows, len(keys)))
        require([r["id"] for r in batch] == keys, "capacity order")
        texts = {r["id"]: r["text"] for r in batch}
        check_responses(batch, texts, keys, wave, tokens, ids)
        for r, (_, target, asked) in zip(batch, group, strict=True):
            answer = r["text"]
            exact = answer is not None and answer.strip() == target
            require(r["asked"] == asked and r["exact"] is exact, "capacity result")
        summary = wave_stats(batch)
        require(0 < summary["peak_calls"] <= slots, "capacity concurrency")
        require(
            next(rows, None) == dict(state="wave", wave=wave, **summary),
            "capacity timing",
        )
        results.extend(batch)
        spans.append(summary)
    require(not list(islice(rows, 1)), "extra wave")
    ok = [r for r in results if r["state"] == "returned"]
    return dict(
        checkpoint=checkpoint,
        revision=revision,
        requests=len(results),
        exact=sum(r["exact"] for r in results),
        unknown=sum(r["state"] == "unknown" for r in results),
        no_answer=sum(r["state"] == "no_answer" for r in results),
        by_index={
            str(i): sum(r["exact"] for r in results if r["asked"] == i)
            for i in (9, 163, 311)
        },
        unique_server_ids=len(ids) - previous,
        waves=spans,
        slots=slots,
        queued_to_first_ns=distribution(
            r["client_wait_ns"] + r["first_content_ns"] for r in ok
        ),
        queued_to_complete_ns=distribution(
            r["client_wait_ns"] + r["elapsed_ns"] for r in ok
        ),
        first_content_ns=distribution(r["first_content_ns"] for r in ok),
        complete_ns=distribution(r["elapsed_ns"] for r in ok),
        prompt_tokens=distribution(
            r["usage"]["prompt_tokens"] for r in results if "usage" in r
        ),
        completion_tokens=distribution(
            r["usage"]["completion_tokens"] for r in results if "usage" in r
        ),
    )


def evaluate(folder, checkpoint, snapshot, earlier=None):
    cases = list(panel())
    tokens = tokens_for(snapshot, checkpoint, cases)
    ids = set()
    runs = {}
    for width in WIDTHS:
        earlier_part = earlier / f"c{width}" if earlier is not None else None
        if earlier_part is not None and not earlier_part.exists():
            earlier_part = None
        last = folder / f"c{width}"
        if not last.exists() and earlier_part:
            last, earlier_part = earlier_part, None
        result, answers = evaluate_group(
            last, checkpoint, cases, tokens, ids, width, earlier_part
        )
        if width == 1:
            serial = answers
        else:
            result["vs_serial"] = compared_to_serial(cases, serial, answers)
        runs[str(width)] = result
    return dict(
        checkpoint=checkpoint,
        revision=parse(TP2_SOURCES.read_bytes())[checkpoint]["revision"],
        unique_server_ids=len(ids),
        runs=runs,
    )


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--run", type=Path, required=True)
    cli.add_argument("--earlier", type=Path)
    cli.add_argument("--checkpoint", required=True)
    cli.add_argument("--snapshot", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument(
        "--notes", action="store_true", help="Evaluate one fresh width-10 notes panel"
    )
    mode.add_argument("--notes-schema", action="store_true")
    mode.add_argument("--comparison-schema", action="store_true")
    mode.add_argument("--capacity", action="store_true")
    mode.add_argument("--capacity-two", action="store_true")
    mode.add_argument("--options", action="store_true")
    mode.add_argument("--options-schema", action="store_true")
    mode.add_argument("--views", action="store_true")
    mode.add_argument("--clarified", action="store_true")
    args = cli.parse_args()
    paired = args.views or args.clarified
    options = args.options or args.options_schema
    if args.notes_schema or options or paired:
        require(not args.earlier, "separate notes arm")
    if args.capacity or args.capacity_two:
        require(not args.earlier, "separate capacity report")
        cases = capacity_cases()
        report = read_capacity(
            args.run,
            args.checkpoint,
            cases,
            tokens_for(args.snapshot, args.checkpoint, cases),
            slots=2 if args.capacity_two else 10,
        )
    elif args.comparison_schema:
        require(not args.earlier, "separate comparison arm")
        cases = list(panel())
        ids = set()
        result, _ = evaluate_group(
            args.run,
            args.checkpoint,
            cases,
            tokens_for(args.snapshot, args.checkpoint, cases),
            ids,
            10,
            schema_sha256=COMPARISON_SHA256,
        )
        report = dict(
            checkpoint=args.checkpoint,
            revision=parse(TP2_SOURCES.read_bytes())[args.checkpoint]["revision"],
            unique_server_ids=len(ids),
            schema_sha256=COMPARISON_SHA256,
            comparison=result,
        )
    elif args.notes or args.notes_schema or options or paired:
        schema = SCHEMA_SHA256 if args.notes_schema or paired else None
        if args.options_schema:
            schema = OPTIONS_SHA256
        if paired:
            from qa_tp2_views import views, grade_views as grade_notes

            key = "clarified" if args.clarified else "views"
            cases = list(views(args.clarified))
        elif options:
            from qa_tp2_options import panel as notes, score as grade_notes
        else:
            from qa_tp2_notes import notes, grade_notes
        if not paired:
            key = "options" if options else "notes"
            cases = list(notes())
        ids = set()
        result, _ = evaluate_group(
            args.run,
            args.checkpoint,
            cases,
            tokens_for(args.snapshot, args.checkpoint, cases),
            ids,
            10,
            args.earlier,
            grade_notes,
            schema,
        )
        report = dict(
            checkpoint=args.checkpoint,
            revision=parse(TP2_SOURCES.read_bytes())[args.checkpoint]["revision"],
            unique_server_ids=len(ids),
            **{key: result},
            schema_sha256=schema,
        )
    else:
        report = evaluate(args.run, args.checkpoint, args.snapshot, args.earlier)
    with args.out.open("x", encoding="utf-8") as f:
        print(encode(report), file=f)
