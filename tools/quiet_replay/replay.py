"""Finite offline receipt replay. Read bounded bytes from stdin only."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import protocol


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("v1", "v2"), required=True)
    parser.add_argument("--sha256", required=True, help="Previously verified receipt digest")
    parser.add_argument("--partial", action="store_true", help="List absent cases without filling them in")
    args = parser.parse_args()
    try:
        protocol.activate(args.profile)
        from replay_engine import replay
        result = replay(args.profile, sys.stdin.buffer.read(65537), args.sha256, partial=args.partial)
        print(json.dumps(result, allow_nan=False, sort_keys=True))
    except Exception:
        print("Rejected receipt or replay. No business action or retry.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
