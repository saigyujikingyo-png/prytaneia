"""Launch constraints shared by the foreground rehearsal and receipt replay."""
from hashlib import sha256
import os
from pathlib import Path
import stat
import sys

ROOT = Path(__file__).resolve().parent
FROZEN = ROOT / "frozen"
INDEX = "70a00eaa63850798377baa2a5e2bc0acff371fe7ef341fe74b7020f3b11bc880"


def require(condition, message="invalid rehearsal state"):
    if not condition:
        raise ValueError(message)


def _deny(event, args):
    if (event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn", "os.posix_spawn"))
            or event in ("os.system", "os.fork", "os.forkpty", "os.kill")):
        raise PermissionError("Local, in-process rehearsal only")


def _checked(path, private=False):
    info = path.lstat()
    require(path.resolve() == path and not path.is_symlink() and
            info.st_uid == os.geteuid() and not info.st_mode & (0o077 if private else 0o022))
    return info


def init():
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode and __debug__,
            "Run with python3 -ISB")
    require(sys.version_info >= (3, 11))
    os.umask(0o077)
    sys.addaudithook(_deny)
    for folder in (ROOT, FROZEN):
        require(stat.S_ISDIR(_checked(folder, private=True).st_mode))
    require(stat.S_ISREG(_checked(ROOT / "roster.sha256").st_mode))
    roster = (ROOT / "roster.sha256").read_bytes()
    require(sha256(roster).hexdigest() == INDEX, "Unexpected source manifest")
    expected = {}
    for row in roster.decode("ascii").splitlines():
        pin, name = row.split("  ")
        require(name.endswith(".py") and "/" not in name and name not in expected)
        expected[name] = pin
    require(set(expected) == {p.name for p in FROZEN.glob("*.py")})
    for name, pin in expected.items():
        item = FROZEN / name
        require(stat.S_ISREG(_checked(item).st_mode) and sha256(item.read_bytes()).hexdigest() == pin,
                "Unexpected source file")
    # Keep standard-library imports ahead of the reviewed package snapshot.
    sys.path.append(str(FROZEN))


init()
