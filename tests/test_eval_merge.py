"""eval_merge joins an A/B's parts into the file one eval_visual run would have written."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
from eval_merge import merge  # noqa: E402

BASELINE = REPO / "docs/measurements/flow-eval/haiku-r3-baseline.json"


def _split(record: dict) -> list[dict]:
    """The baseline cut into one part per repeat, as --repeats 1 runs would write it."""
    parts = []
    for repeat in range(record["repeats"]):
        eps = [{**e, "repeat": 0} for e in record["episodes"] if e["repeat"] == repeat]
        parts.append({**record, "repeats": 1, "episodes": eps})
    return parts


def test_parts_join_back_into_the_whole():
    whole = json.loads(BASELINE.read_text())
    merged = merge(_split(whole))
    assert merged["repeats"] == whole["repeats"]
    assert len(merged["episodes"]) == len(whole["episodes"])
    assert sorted((e["task"], e["repeat"]) for e in merged["episodes"]) == sorted(
        (e["task"], e["repeat"]) for e in whole["episodes"]
    )
    for key in ("success_rate", "median_tool_calls", "median_seconds", "per_task"):
        assert merged[key] == whole[key], key
    assert len(merged["parts"]) == whole["repeats"]


def test_parts_of_different_measurements_are_refused():
    parts = _split(json.loads(BASELINE.read_text()))
    parts[1] = {**parts[1], "server_env": {"LYRA_BROWSER_STEPS_REPLY": "full"}}
    with pytest.raises(ValueError, match="server_env"):
        merge(parts)
