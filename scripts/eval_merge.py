#!/usr/bin/env python3
"""Merge result files of ``eval_visual.py`` measured in parts into one.

An A/B that alternates its arms by repeat (full r1, compact r1, compact r2, full r2,
...) runs ``eval_visual.py --repeats 1`` once per arm and repeat, so time of day and API
load fall on both arms alike. This joins one arm's parts back into the file
``eval_visual.py --repeats N`` would have written: episodes renumbered by part, and the
summary (success rate, medians, per task, seeing options) recomputed from them. The
parts must agree on everything that defines the measurement (brain, model, suite,
tasks, step budget, policy, server settings); ``parts`` records each one's commit, date
and Chrome.

usage: eval_merge.py --out merged.json part1.json part2.json ...
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from eval_visual import tool_use_summary  # noqa: E402

# What a part must share with the others to be the same measurement.
SAME = ("brain", "model", "suite", "tasks", "step_budget", "policy", "server_env", "goals")


def merge(parts: list[dict]) -> dict:
    if not parts:
        raise ValueError("nothing to merge")
    first = parts[0]
    for i, part in enumerate(parts[1:], start=1):
        for key in SAME:
            if part.get(key) != first.get(key):
                raise ValueError(f"part {i} differs in {key}: {part.get(key)!r}")
    episodes = []
    for repeat, part in enumerate(parts):
        for episode in part["episodes"]:
            episodes.append({**episode, "repeat": repeat})
    tasks = first["tasks"]
    rate = sum(e["success"] for e in episodes) / len(episodes)
    record = {key: first[key] for key in first if key not in ("episodes",)}
    record.update(
        {
            "date": min(p["date"] for p in parts),
            "lyra_commit": first["lyra_commit"],
            "chrome_version": first["chrome_version"],
            "repeats": len(parts),
            "parts": [
                {
                    "date": p["date"],
                    "lyra_commit": p["lyra_commit"],
                    "chrome_version": p["chrome_version"],
                    "episodes": len(p["episodes"]),
                }
                for p in parts
            ],
            "episodes": episodes,
            "tool_use": tool_use_summary(episodes),
            "median_tool_calls": statistics.median(e["tool_calls"] for e in episodes),
            "median_seconds": statistics.median(e["seconds"] for e in episodes),
            "success_rate": round(rate, 4),
            "per_task": {
                t: sum(e["success"] for e in episodes if e["task"] == t)
                / max(1, sum(1 for e in episodes if e["task"] == t))
                for t in tasks
            },
        }
    )
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", required=True)
    parser.add_argument("parts", nargs="+")
    args = parser.parse_args()
    parts = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.parts]
    record = merge(parts)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(
        f"wrote {out}: {len(record['episodes'])} episodes from {len(parts)} parts, "
        f"success_rate {record['success_rate']:.3f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
