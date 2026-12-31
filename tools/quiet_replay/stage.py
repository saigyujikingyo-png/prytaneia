"""Copy a pinned rehearsal subset into a private temporary directory.

No imports from the checkout, service discovery or executable invocation.
Only explicit Python source files are copied. The directory contains no Git
metadata, account files, receipts, configuration or files from the working area.
"""
from hashlib import sha256
import os
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
import sys


ROOT = Path(__file__).resolve().parent
INDEX = "70a00eaa63850798377baa2a5e2bc0acff371fe7ef341fe74b7020f3b11bc880"
LOCAL = {"synthetic_supply.py", "hestia_supply_evidence.py"}
SCRIPTS = (
    "clock_runtime.py", "observe_midnight.py", "event_chain.py", "protocol.py",
    "receipt_audit.py", "replay.py", "replay_engine.py", "v2/office_inquiry.py",
    "test_midnight.py", "test_replay.py", "test_publication.py",
)


def read(path, pin=None):
    if not path.is_file() or path.resolve() != path:
        raise ValueError("Expected a regular source file")
    payload = path.read_bytes()
    if pin and sha256(payload).hexdigest() != pin:
        raise ValueError(f"Unexpected source revision in {path.name}")
    return payload


def stage():
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and __debug__ and sys.version_info >= (3, 11)):
        raise ValueError("Use Python 3.11+ with -ISB")
    os.umask(0o077)
    manifest = read(ROOT / "roster.sha256", INDEX)
    target = Path(mkdtemp(prefix="quiet-check-")).resolve()
    try:
        (target / "v2").mkdir()
        (target / "frozen").mkdir()
        (target / "roster.sha256").write_bytes(manifest)
        for name in SCRIPTS:
            payload = read(ROOT / name)
            (target / name).write_bytes(payload)
        for row in manifest.decode("ascii").splitlines():
            pin, name = row.split("  ")
            if not name.endswith(".py") or Path(name).name != name:
                raise ValueError("Invalid source record")
            folder = ROOT if name in LOCAL else ROOT.parents[1]
            (target / "frozen" / name).write_bytes(read(folder / name, pin))
        return target
    except BaseException:
        rmtree(target)
        raise


if __name__ == "__main__":
    print(stage())
