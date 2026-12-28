"""Emit the offline Glimmer TP2 experiment plan. Never launch or reconfigure a service."""

import json
from itertools import product


def plan():
    """Yield requested treatments, not observed engine settings or benchmark results."""
    modes = {
        "G0": "NONE",
        "G1": "NONE",
        "G2": "FULL_DECODE_ONLY",
        "G3": "FULL_AND_PIECEWISE",
    }
    for stage, mode in modes.items():
        for apc, custom in product((False, True), repeat=2):
            if stage == "G3" and (apc or custom):
                continue
            for clients in (1, 4, 8, 10):
                suffix = f"p{int(apc)}r{int(custom)}-c{clients}"
                yield {
                    "id": f"{stage}-{suffix}",
                    "group": {"G1": "compile_control", "G3": "optional"}.get(stage, "main"),
                    "clients": clients,
                    "enforce_eager": stage == "G0",
                    "graph_mode": mode,
                    "prefix_caching": apc,
                    "cache_scope": "principal_task" if apc else "off",
                    "allow_custom_all_reduce": custom,
                    "reference": {
                        "G0": None,
                        "G1": f"G0-{suffix}",
                        "G2": f"G1-{suffix}",
                        "G3": f"G2-{suffix}",
                    }[stage],
                }


if __name__ == "__main__":
    print(json.dumps({"kind": "plan_only", "cases": list(plan())}, indent=2))
