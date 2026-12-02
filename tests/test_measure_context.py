"""scripts/measure_context.py: the size of what a client receives, measured without a browser."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import measure_context  # noqa: E402

from lyra_browser.uat.spec import DEFAULT_TOOLS, UAT_TOOLS  # noqa: E402


def test_prose_counts_every_description_and_nothing_else():
    wire = {
        "name": "t",
        "description": "abc",
        "inputSchema": {
            "properties": {"x": {"type": "string", "description": "de"}, "y": {"type": "int"}},
            "$defs": {"Z": {"description": "f"}},
        },
    }
    assert measure_context._prose(wire) == len('"abc"') + len('"de"') + len('"f"')


async def test_every_client_and_the_uat_set_are_measured(tmp_path, monkeypatch):
    monkeypatch.setenv("LYRA_BROWSER_DATA_DIR", str(tmp_path / "data"))
    record = await measure_context.measure(commit="abc123")

    assert record["lyra_commit"] == "abc123"
    assert set(record["clients"]) == set(measure_context.CLIENTS)
    for name, data in record["clients"].items():
        assert 0 < data["prose_chars"] < data["tools_chars"], name
        assert sum(data["tools"].values()) <= data["tools_chars"], name
        assert 0 < data["instructions_chars"] < 4096, name
    generic, claude = record["clients"]["generic"], record["clients"]["claude-code"]
    assert set(generic["tools"]) == set(claude["tools"])
    # claude-code's middleware adds consent_override to every tool: it is counted.
    assert claude["tools_chars"] > generic["tools_chars"]
    uat = record["uat"]
    assert set(uat["tools"]) == set(DEFAULT_TOOLS) | set(UAT_TOOLS)
    assert uat["system_prompt_chars"] > 0


def test_the_json_record_has_no_home_path(tmp_path, monkeypatch, capsys):
    out = tmp_path / "ctx.json"
    assert measure_context.main(["--json", str(out), "--commit", "abc123"]) == 0
    text = out.read_text()
    assert str(Path.home()) not in text
    assert json.loads(text)["clients"]["generic"]["tools_chars"] > 0
    assert "uat default set" in capsys.readouterr().out
