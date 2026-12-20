"""Reproduce the Office shortlist from public metadata. No network, GPU or weight I/O."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent
SOURCES = ROOT / "hardware" / "office-models.json"
GIB = 1 << 30
GEMMA = "google/gemma-4-31B-it"
QWEN35 = "Qwen/Qwen3.5-27B"
QWEN36 = "Qwen/Qwen3.6-27B"
GEMMA_NVFP4 = "nvidia/Gemma-4-31B-IT-NVFP4"
QWEN36_NVFP4 = "nvidia/Qwen3.6-27B-NVFP4"
BASE_CHECKPOINT = {GEMMA_NVFP4: GEMMA, QWEN36_NVFP4: QWEN36}


def require(ok, step):
    if not ok:
        raise ValueError(step)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate field")
    return result


def parse(data):
    return json.loads(data, object_pairs_hook=unique)


TP2_SOURCES = ROOT / "hardware" / "office-tp2.json"


def checkpoint_revision(name):
    """Keep the historical shortlist reproducible, including its shared Gemma entry."""
    require(isinstance(name, str), "invalid checkpoint")
    matches = [
        source[name]["revision"]
        for source in (parse(SOURCES.read_bytes()), parse(TP2_SOURCES.read_bytes()))
        if name in source
    ]
    require(bool(matches), "unknown checkpoint")
    require(
        len(set(matches)) == 1 and re.fullmatch("[a-f0-9]{40}", matches[0]),
        "ambiguous revision",
    )
    return matches[0]


def positive(value):
    require(type(value) is int and value > 0, "expected positive integer")
    return value


def geometry(text):
    """Only layouts considered here. Hybrid layers are not ordinary KV heads."""
    counts = Counter(text["layer_types"])
    require(sum(counts.values()) == positive(text["num_hidden_layers"]), "layer count")
    require(not text.get("num_kv_shared_layers"), "check shared cache layout")
    if text["model_type"] == "gemma4_text":
        require(set(counts) == {"sliding_attention", "full_attention"}, "Gemma layers")
        keys = ["sliding_window", "num_global_key_value_heads", "global_head_dim"]
    else:
        require(
            text["model_type"] == "qwen3_5_text"
            and set(counts) == {"linear_attention", "full_attention"},
            "Qwen layers",
        )
        keys = [
            "linear_num_key_heads",
            "linear_num_value_heads",
            "linear_key_head_dim",
            "linear_value_head_dim",
            "linear_conv_kernel_dim",
        ]
    keys += ["num_key_value_heads", "head_dim", "max_position_embeddings"]
    return dict(
        model_type=text["model_type"],
        layers=dict(counts),
        **{k: positive(text[k]) for k in keys},
        **(
            {"attention_k_eq_v": text["attention_k_eq_v"]}
            if "attention_k_eq_v" in text
            else {}
        ),
    )


def inspect(root, repo, revision):
    """Cross-check Git blobs, index, and the list of LFS objects. No tensor downloads."""
    require(
        repo in (GEMMA, QWEN35, QWEN36, GEMMA_NVFP4, QWEN36_NVFP4)
        and re.fullmatch("[a-f0-9]{40}", revision),
        "unexpected checkpoint",
    )
    directory = root / repo
    meta = parse((directory / "metadata.json").read_bytes())
    require(meta["id"] == repo and meta["sha"] == revision, "revision")
    files = unique([(row["rfilename"], row) for row in meta["siblings"]])
    hashes = {}

    def document(name):
        raw = (directory / name).read_bytes()
        gid = hashlib.sha1(
            b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False
        ).hexdigest()
        require(
            gid == files[name]["blobId"] and len(raw) == files[name]["size"],
            "Git blob: " + name,
        )
        hashes[name] = hashlib.sha256(raw).hexdigest()
        return raw

    def read(name):
        return parse(document(name))

    # The template and vocabulary can have separate histories even for
    # checkpoints from the same family. Include them in the evidence.
    document("chat_template.jinja")
    document("tokenizer_config.json")
    tokenizer = files["tokenizer.json"]["lfs"]
    require(
        re.fullmatch("[a-f0-9]{64}", tokenizer["sha256"])
        and positive(tokenizer["size"]) == files["tokenizer.json"]["size"],
        "tokenizer pointer",
    )
    hashes["tokenizer.json"] = tokenizer["sha256"]
    config = read("config.json")
    index = read("model.safetensors.index.json")
    layout = geometry(config["text_config"])
    tensors = index["weight_map"]
    shards = sorted(set(tensors.values()))
    require(
        shards
        and set(shards) == {name for name in files if name.endswith(".safetensors")},
        "shard coverage",
    )
    manifest = []
    for name in shards:
        entry = files[name]
        digest = entry["lfs"]["sha256"]
        require(
            re.fullmatch("[a-f0-9]{64}", digest)
            and positive(entry["size"]) == entry["lfs"]["size"],
            "LFS pointer",
        )
        manifest.append([name, entry["size"], digest])
    listed = sum(row[1] for row in manifest)
    payload = index["metadata"]["total_size"]
    # Some official indexes represent the integral number of bytes as a float.
    require(
        type(payload) in (float, int)
        and 0 < payload <= listed
        and int(payload) == payload,
        "payload vs shard bytes",
    )
    payload = int(payload)
    if repo in BASE_CHECKPOINT:
        q = read("hf_quant_config.json")["quantization"]
        precision = dict(
            algorithm=q["quant_algo"],
            declared_kv=q["kv_cache_quant_algo"],
            excluded_patterns=len(q["exclude_modules"]),
            layer_entries=dict(
                Counter(
                    row["quant_algo"] for row in q.get("quantized_layers", {}).values()
                )
            ),
        )
    else:
        types = meta["safetensors"]["parameters"]
        computed = sum({"F32": 4, "BF16": 2}[k] * positive(n) for k, n in types.items())
        require(payload == computed, "unpacked tensor bytes")
        precision = dict(parameters=types)
    return dict(
        revision=revision,
        sha256=hashes,
        geometry=layout,
        precision=precision,
        indexed_tensors=len(tensors),
        payload_bytes=payload,
        shards=len(shards),
        listed_bytes=listed,
        lfs_list_sha256=hashlib.sha256(
            json.dumps(manifest, separators=(",", ":")).encode()
        ).hexdigest(),
    )


def attention_bytes(layout, tokens, *, element_bytes=2, evict=True):
    """Conventional K and V arrays. Excludes non-attention state and all runtime overhead."""
    require(positive(tokens) <= layout["max_position_embeddings"], "token count")
    require(positive(element_bytes) in (1, 2), "unsupported KV byte width")
    layers = layout["layers"]
    full = (
        layers["full_attention"]
        * tokens
        * layout.get("num_global_key_value_heads", layout["num_key_value_heads"])
        * layout.get("global_head_dim", layout["head_dim"])
    )
    window = min(tokens, layout.get("sliding_window", tokens)) if evict else tokens
    local = (
        layers.get("sliding_attention", 0)
        * window
        * layout["num_key_value_heads"]
        * layout["head_dim"]
    )
    return 2 * element_bytes * (full + local)


def linear_snapshot(layout):
    """Single non-speculative Gated DeltaNet state across all ranks, excluding padding."""
    layers = layout["layers"].get("linear_attention", 0)
    if not layers:
        return None
    nk, nv = layout["linear_num_key_heads"], layout["linear_num_value_heads"]
    dk, dv = layout["linear_key_head_dim"], layout["linear_value_head_dim"]
    history = layout["linear_conv_kernel_dim"] - 1
    require(history >= 0 and nv % nk == 0, "linear heads or filter")
    conv_bf16 = layers * (2 * nk * dk + nv * dv) * history * 2
    matrix = layers * nv * dv * dk
    return dict(
        layers=layers,
        conv_bf16_bytes=conv_bf16,
        matrix_bf16_bytes=2 * matrix,
        matrix_fp32_bytes=4 * matrix,
        snapshots_retained_by_runtime=None,
    )


def report(sources):
    require(
        set(sources) == {GEMMA, QWEN35, QWEN36, GEMMA_NVFP4, QWEN36_NVFP4}, "shortlist"
    )
    for child, base in BASE_CHECKPOINT.items():
        require(
            sources[child]["geometry"] == sources[base]["geometry"],
            "quantized geometry",
        )
    rows = {}
    for key, entry in sources.items():
        payload = positive(entry["payload_bytes"])
        rows[key] = dict(
            payload_gib=round(payload / GIB, 6),
            exceeds_aggregate_48_gib=payload > 48 * GIB,
            exceeds_single_24_gib=payload > 24 * GIB,
            weights_verified=False,
            inference="NOT_RUN",
        )
    estimates = {}
    for name in (GEMMA, QWEN35, QWEN36):
        shape = sources[name]["geometry"]
        points = []
        for tokens in (2048, 8192, 32768):
            size = attention_bytes(shape, tokens)
            points.append(
                dict(
                    tokens=tokens,
                    one_bf16_bytes=size,
                    one_bf16_no_eviction_bytes=attention_bytes(
                        shape, tokens, evict=False
                    ),
                    aggregate_bf16_gib={
                        str(n): round(n * size / GIB, 6) for n in (1, 4, 10)
                    },
                    one_8bit_bytes=attention_bytes(shape, tokens, element_bytes=1),
                )
            )
        estimates[name] = dict(
            omitted_linear_layers=shape["layers"].get("linear_attention", 0),
            points=points,
        )
    return {
        "kind": "static_inventory_only",
        "nominal_gib_per_card": [24, 24],
        "checkpoints": rows,
        "logical_kv_only": estimates,
        "separate_linear_state_per_snapshot": {
            name: linear_snapshot(sources[name]["geometry"]) for name in estimates
        },
        "measured_peak_per_card": None,
        "throughput": None,
        "quality": None,
        "selected": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--metadata-dir", type=Path, help="Recompute from <dir>/<publisher>/<model>/"
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sources = parse(SOURCES.read_bytes())
    measurements = report(sources)
    if args.metadata_dir:
        for name, entry in sources.items():
            require(
                inspect(args.metadata_dir, name, entry["revision"]) == entry,
                "metadata mismatch for " + name,
            )
    with args.out.open("x") as f:
        json.dump(measurements, f, sort_keys=True, indent=2, allow_nan=False)
        f.write("\n")


if __name__ == "__main__":
    main()
