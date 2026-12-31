"""Load only one of two reviewed, pinned synthetic tool protocols."""
from hashlib import sha256
from pathlib import Path
import stat
import sys
from clock_runtime import ROOT, FROZEN, _checked, require


PINS = {
    "v1": (FROZEN, "2a31b1f5dc9826c7d9f993de7fabcf17b0453343973d6ddd9b7d73805b22b0ac"),
    "v2": (ROOT / "v2", "93af8ed2596ea4c0e5fb990059df343a8d613357284bfec256965884f87bbb29"),
}


def activate(profile):
    directory, pin = PINS[profile]
    target = directory / "office_inquiry.py"
    require(stat.S_ISDIR(_checked(directory, private=True).st_mode))
    require(stat.S_ISREG(_checked(target).st_mode) and sha256(target.read_bytes()).hexdigest() == pin)
    if profile != "v1":
        require(set(directory.iterdir()) == {target})
        sys.path.insert(sys.path.index(str(FROZEN)), str(directory))
    import office_inquiry
    require(Path(office_inquiry.__file__).resolve() == target, "Use one protocol per process")
    return office_inquiry
