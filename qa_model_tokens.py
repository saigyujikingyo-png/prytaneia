"""Compare the exact text-only Office prompts using local tokenizers. No model code."""

import argparse
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
from statistics import median

from central import encode
from qa_model_candidates import BASE_CHECKPOINT, QWEN35, QWEN36, SOURCES, parse, require
from qa_model_workload import panel


def checked(root, repo, pins, name):
    body = (root / repo / name).read_bytes()
    require(
        sha256(body).hexdigest() == pins["sha256"][name],
        "Unexpected file for " + repo + "/" + name,
    )
    return body


def prefix(a, b):
    for i, (left, right) in enumerate(zip(a, b)):
        if left != right:
            return i
    return min(len(a), len(b))


def stats(items):
    return dict(minimum=min(items), median=median(items), maximum=max(items))


def profile(root, repo, pins, prompts):
    from tokenizers import Tokenizer
    from transformers import PreTrainedTokenizerFast

    config = parse(checked(root, repo, pins, "tokenizer_config.json"))
    template = checked(root, repo, pins, "chat_template.jinja").decode()
    raw = Tokenizer.from_buffer(checked(root, repo, pins, "tokenizer.json"))
    added = {i for i, token in raw.get_added_tokens_decoder().items() if token.special}
    fast = PreTrainedTokenizerFast(
        tokenizer_object=raw,
        chat_template=template,
        **{
            k: config[k]
            for k in ("bos_token", "eos_token", "pad_token")
            if config.get(k)
        },
    )
    streams, shared = [], []
    profile_hash = sha256()
    policy = dict(add_generation_prompt=True, enable_thinking=False)
    roles = {}
    signature = None
    changed_from_default = 0
    for row, _, info in prompts:
        messages = row["messages"]
        text = messages[1]["content"]
        require(
            not added.intersection(raw.encode(text, add_special_tokens=False).ids),
            "special token inside data",
        )
        body = parse(text)
        require(
            body["desk"] == info["role"]
            and len(body["private_facts"]) == 1
            and body["private_facts"][0]["audience"] == body["desk"],
            "unexpected private desk",
        )
        rendered = fast.apply_chat_template(messages, tokenize=False, **policy)
        require(rendered.count(text) == 1, "changed office JSON")
        direct = raw.encode(rendered, add_special_tokens=False).ids
        ids = list(fast.apply_chat_template(messages, tokenize=True, **policy))
        require(direct == ids, "inconsistent template encoding")
        default = fast.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        changed_from_default += int(default != rendered)
        markers = [i for i in ids if i in added]
        if signature is None:
            signature = markers
        require(markers and signature == markers, "template boundary changed")
        streams.append(ids)
        profile_hash.update((encode([row["id"], ids]) + "\n").encode())
        pair = info["case"], info["lang"], info["noisy"]
        if pair not in roles:
            roles[pair] = body, ids
        else:
            other, prior = roles.pop(pair)
            require(
                other["desk"] != body["desk"]
                and other["team_facts"] == body["team_facts"]
                and other["private_facts"] != body["private_facts"]
                and prior != ids,
                "desk pair",
            )
            shared.append(prefix(prior, ids))
    require(not roles and 2 * len(shared) == len(streams), "missing pair")
    return dict(
        requests=len(streams),
        paired_roles=len(shared),
        input_tokens=stats(list(map(len, streams))),
        common_initial_tokens=stats(shared),
        different_render_from_default=changed_from_default,
        token_stream_sha256=profile_hash.hexdigest(),
        model="NOT_RUN",
    ), streams


def evaluate(root):
    prompts = list(panel())
    sources = parse(SOURCES.read_bytes())
    profiles, streams = {}, {}
    for repo, entry in sources.items():
        profiles[repo], streams[repo] = profile(root, repo, entry, prompts)
    return dict(
        format="prytaneia.synthetic-token-audit.v1",
        request_sha256=sha256(
            "".join(encode(p) + "\n" for p, _, _ in prompts).encode()
        ).hexdigest(),
        packages={k: version(k) for k in ("transformers", "tokenizers", "Jinja2")},
        policy=dict(enable_thinking=False, add_generation_prompt=True),
        profiles=profiles,
        comparisons=[
            dict(
                first=a,
                second=b,
                same_ids=sum(
                    x == y for x, y in zip(streams[a], streams[b], strict=True)
                ),
                denominator=len(prompts),
            )
            for a, b in [*BASE_CHECKPOINT.items(), (QWEN35, QWEN36)]
        ],
        physical_cache_reuse="NOT_RUN",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = evaluate(args.metadata_dir)
    with args.out.open("x") as f:
        json.dump(result, f, sort_keys=True, indent=2)
        f.write("\n")
