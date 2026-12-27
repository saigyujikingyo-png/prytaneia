"""Verify the operator-installed plugin tree, independently per component.

The release pin and the manifest itself travel with trusted host code. No API,
web page, model action or employee-selected directory can change this tree.
"""

import json
from hashlib import file_digest
from pathlib import Path
import re
import stat

PACKAGES = frozenset({"erp", "site", "sorter", "browser", "ocr", "codex"})
FEATURES = frozenset(
    {"browser", "documents", "ocr", "mail", "tables", "connections", "sorter", "codex"}
)


# Operator time only. Never take trust anchors, site names, versions or the path
# to the descriptor from a request, employee profile, guest or model response.
# The installer pins this local file in the host release manifest.
INSTALL = Path(__file__).resolve().parent / "office-models" / "installation.json"


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate field")
        result[name] = value
    return result


def _policy(path):
    try:
        if (
            path.resolve(strict=True) != path
            or not path.is_file()
            or path.stat().st_size > 8192
        ):
            return None
        policy = json.loads(path.read_text("ascii"), object_pairs_hook=_unique)
        if type(policy) is not dict or set(policy) != {
            "blocked_sites",
            "connector_release",
            "connector_pins",
        }:
            return None
        release = policy["connector_release"]
        if not (
            type(release) is str
            and re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,4}){2}", release)
        ):
            return None
        names = policy["blocked_sites"]
        if (
            type(names) is not list
            or not 1 <= len(names) <= 64
            or not all(
                type(domain) is str
                and 3 <= len(domain) <= 253
                and "." in domain
                and all(
                    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                    for part in domain.split(".")
                )
                for domain in names
            )
            or len(set(names)) != len(names)
        ):
            return None
        pins = policy["connector_pins"]
        if (
            type(pins) is not dict
            or set(pins)
            != {
                "catalog.py",
                "server.py",
                "discovery.py",
                "client.py",
                "http_server.py",
                "cli.py",
            }
            or not all(
                type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value)
                for value in pins.values()
            )
        ):
            return None
        return tuple(names), release, pins
    except (OSError, RuntimeError, ValueError):
        return None


# A missing or incomplete local descriptor must never broaden the public
# destination set or allow an unverified connector to be imported.
TRUST = _policy(INSTALL)
BLOCKED_SITES = TRUST[0] if TRUST else ()


def failures(root, manifest):
    root = Path(root)
    if not root.is_absolute() or root != root.resolve() or not root.is_dir():
        raise ValueError("Expected the installed plugin directory")
    expected = {group: {} for group in PACKAGES}
    for line in manifest.splitlines():
        digest, sep, relative = line.partition("  plugins/")
        group, slash, part = relative.partition("/")
        if (
            not sep
            or not slash
            or not part
            or group not in expected
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or Path(part).as_posix() != part
            or part.startswith("/")
            or ".." in Path(part).parts
            or part in expected[group]
        ):
            raise ValueError("Unexpected plugin catalogue")
        expected[group][part] = digest
    broken = set(PACKAGES)
    for group, pins in expected.items():
        directory = root / group
        if not pins or not directory.is_dir() or directory.is_symlink():
            continue
        have = {}
        try:
            for path in directory.rglob("*"):
                st = path.lstat()
                if stat.S_ISDIR(st.st_mode):
                    continue
                key = path.relative_to(directory).as_posix()
                if not stat.S_ISREG(st.st_mode) or key not in pins:
                    break
                with path.open("rb") as f:
                    have[key] = file_digest(f, "sha256").hexdigest()
            else:
                if have == pins:
                    broken.remove(group)
        except OSError:
            continue
    return sorted(broken)


def unavailable(root, manifest, disabled):
    denied = set(disabled)
    if not denied.issubset(FEATURES):
        raise ValueError("Unknown plugin")
    if manifest is not None:
        if not root:
            raise ValueError("Missing plugin directory")
        missing = failures(root, Path(manifest).read_text("utf-8"))
        denied.update(
            "connections" if key in {"site", "erp"} else key for key in missing
        )
    if root:
        # No connector is enough to start private work. Partial installations
        # never fall back to importing from the system or the user's path.
        if not TRUST or not all((Path(root) / k).is_dir() for k in ("erp", "site")):
            denied.add("connections")
    return frozenset(denied)
