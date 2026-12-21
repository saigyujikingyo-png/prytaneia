"""Prepare only the six verified CPU OCR files. No network or tar extraction paths."""

import argparse
import hashlib
from io import BytesIO
import os
from pathlib import Path
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from office_documents import MODEL_PINS, _models

ARCHIVES = {
    "det": "50446e5d01ac2a73d5319c89513281f6578414c888c602f9af13f93feefffc58",
    "rec": "566b9512b34e34a9f0db54d87b51fa5a0b9ed2cf1ab7e49728cc0b8b5a64f414",
}


def contents(directory):
    result = {}
    for kind, expected in ARCHIVES.items():
        name = "PP-OCRv5_mobile_" + kind
        path = directory / (name + ".tar")
        with path.open("rb") as src:
            body = src.read((32 << 20) + 1)
        if len(body) > 32 << 20 or hashlib.sha256(body).hexdigest() != expected:
            raise ValueError("Unexpected " + name + " archive")
        with tarfile.open(fileobj=BytesIO(body), mode="r:") as archive:
            files = {}
            for ext, pin in zip(
                ("json", "pdiparams", "yml"), MODEL_PINS[kind], strict=True
            ):
                leaf = "inference." + ext
                entry = archive.getmember(name + "_infer/" + leaf)
                if not entry.isfile() or not 0 < entry.size <= 32 << 20:
                    raise ValueError("Unexpected member")
                with archive.extractfile(entry) as f:
                    data = f.read()
                if hashlib.sha256(data).hexdigest() != pin:
                    raise ValueError("Unexpected file digest")
                files[leaf] = data
            result[name] = files
    return result


def prepare(directory, target):
    # Both inputs must match before the first output is created. An interrupted
    # destination is unusable until all six pins pass the runtime check.
    verified = contents(directory)
    target.mkdir(mode=0o700)
    for name, files in verified.items():
        folder = target / name
        folder.mkdir(mode=0o700)
        for leaf, data in files.items():
            with (folder / leaf).open("xb") as f:
                f.write(data)
    if len(list(_models(target))) != 6:
        raise ValueError("Incomplete OCR models")


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--archives", required=True, type=Path)
    cli.add_argument("--out", required=True, type=Path)
    opts = cli.parse_args()
    prepare(opts.archives, opts.out)
    print("6 verified files")
