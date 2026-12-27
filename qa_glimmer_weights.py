"""Inspect packed storage and scales after verifying the complete pinned snapshots."""

from collections import Counter
import math
import struct

from qa_model_candidates import parse, require


def layer(shapes, name, config):
    method, group = config["quant_algo"], config["group_size"]
    require(method in ("W4A16_NVFP4", "NVFP4", "MXFP8"), "unregistered format")
    prefix = name + ".weight"
    dtype, (rows, width) = shapes[prefix]
    require(rows > 0 and width > 0, "empty projection")
    if method == "MXFP8":
        require(
            dtype == "F8_E4M3"
            and group == 32
            and width % group == 0
            and shapes[prefix + "_scale_inv"] == ("U8", [rows, width // group]),
            "wrong MXFP8 matrix",
        )
        return
    require(
        dtype == "U8"
        and group == 16
        and (2 * width) % group == 0
        and shapes[prefix + "_scale"] == ("F8_E4M3", [rows, 2 * width // group])
        and shapes[prefix + "_scale_2"] in (("F32", []), ("F32", [1])),
        "wrong packed NVFP4 matrix",
    )
    if method == "NVFP4":
        require(shapes[name + ".input_scale"] == ("F32", []), "input scale")
    else:
        require(name + ".input_scale" not in shapes, "spurious activation scale")


def inspect(root, draft=False):
    # Called only after verify_files checked every file hash, dtype, span and index.
    quant = parse((root / "config.json").read_bytes())["quantization_config"]
    require(quant["quant_method"] == "modelopt", "quantizer")
    shapes = {}
    scalars = 0
    for path in sorted(root.glob("*.safetensors")):
        with path.open("rb") as f:
            header_bytes = int.from_bytes(f.read(8), "little")
            require(0 < header_bytes <= 1_000_000, "bad header")
            meta = parse(f.read(header_bytes))
            meta.pop("__metadata__", None)
            for key, item in meta.items():
                require(key not in shapes, "duplicate tensor")
                shapes[key] = (item["dtype"], item["shape"])
                if item["dtype"] == "F32":
                    require(
                        key.endswith((".weight_scale_2", ".input_scale"))
                        and item["shape"] in ([], [1]),
                        "unexpected scalar",
                    )
                    f.seek(8 + header_bytes + item["data_offsets"][0])
                    (value,) = struct.unpack("<f", f.read(4))
                    require(math.isfinite(value) and value > 0, "invalid scale")
                    scalars += 1
    layers = {
        name.removesuffix(".weight")
        for name, (dtype, _) in shapes.items()
        if name.endswith(".weight") and dtype in ("U8", "F8_E4M3")
    }
    if draft:
        entries = dict.fromkeys(layers, quant)
        expected = {"W4A16_NVFP4": 36}
    else:
        entries = quant["quantized_layers"]
        require(
            set(entries) == layers
            and {"lm_head", "model.language_model.embed_tokens"} <= layers,
            "mixed quantization coverage",
        )
        expected = {"W4A16_NVFP4": 312, "NVFP4": 156, "MXFP8": 250}
    for name, recipe in entries.items():
        layer(shapes, name, recipe)
    counts = Counter(q["quant_algo"] for q in entries.values())
    require(
        counts == expected and scalars == (36 if draft else 624),
        "quantized layer count",
    )
    return dict(
        tensors=len(shapes),
        matrices=len(entries),
        formats=dict(counts),
        positive_scalars=scalars,
    )
