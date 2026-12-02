#!/usr/bin/env python3
"""What a turn carries: the size of lyra's tool list and instructions, as a client gets them.

A client that sends every tool schema with every request (Hermes, a generic MCP client,
Claude Code with tool search off) pays for the whole tool list on every turn. This
measures it the way a client receives it: an in-memory MCP client connects to the
server, so whatever middleware adds (claude-code's ``consent_override`` on every tool)
is counted. For each client (generic, hermes, remote, claude-code) it reports:

- ``tools_chars``: the tool list as JSON (name, description, input and output schema);
- ``prose_chars``: the part of that which is description text (each tool's description
  and every ``description`` inside its schemas);
- ``tools``: characters per tool;
- ``instructions_chars``: the server instructions.

The same goes for lyra-uat's default tool set (``uat.spec.DEFAULT_TOOLS`` plus the UAT
tools) and the persona's system prompt (``uat.prompt.build_system_prompt``). Servers are
built on a temporary data dir and no browser starts, so nothing lands in the person's
home.

    python scripts/measure_context.py                 # a table
    python scripts/measure_context.py --json out.json # the record (docs/measurements/context)

Characters, not tokens: they are exact and model-independent. The table also shows a
rough token estimate (characters / 4).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
CLIENTS = ("generic", "hermes", "remote", "claude-code")


def _prose(node: Any) -> int:
    """Characters of every ``description`` string inside a JSON value."""
    if isinstance(node, dict):
        total = 0
        for key, value in node.items():
            if key == "description" and isinstance(value, str):
                total += len(json.dumps(value))
            else:
                total += _prose(value)
        return total
    if isinstance(node, list):
        return sum(_prose(item) for item in node)
    return 0


def measure_tools(tools: list[Any]) -> dict[str, Any]:
    """Sizes of a tool list as MCP sends it (``mcp.types.Tool`` objects)."""
    wires = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    return {
        "tools_chars": len(json.dumps(wires)),
        "prose_chars": sum(_prose(wire) for wire in wires),
        "tools": dict(sorted((w["name"], len(json.dumps(w))) for w in wires)),
        "tools_prose": dict(sorted((w["name"], _prose(w)) for w in wires)),
    }


async def _listed(mcp: Any) -> tuple[list[Any], str]:
    from fastmcp import Client

    async with Client(mcp) as client:
        tools = await client.list_tools()
        result = client.initialize_result
        return tools, (result.instructions if result is not None else "") or ""


async def measure_client(client: str) -> dict[str, Any]:
    from lyra_browser.config import Config
    from lyra_browser.server import build_server

    tools, instructions = await _listed(build_server(Config.from_env(client=client)))
    return {**measure_tools(tools), "instructions_chars": len(instructions)}


async def measure_uat(run_dir: Path) -> dict[str, Any]:
    from lyra_browser.uat.prompt import build_system_prompt
    from lyra_browser.uat.server import build_uat_server
    from lyra_browser.uat.spec import RunSpec

    spec = RunSpec.model_validate(
        {
            "persona": {
                "id": "measure",
                "name": "Visitor",
                "entry_url": "https://example.com/",
                "goal": "Find the price.",
            },
            "target": {"trusted_origins": ["example.com"]},
            "out_dir": str(run_dir),
        }
    )
    mcp, _ctx, _recorder = await build_uat_server(spec, run_dir)
    tools, instructions = await _listed(mcp)
    return {
        **measure_tools(tools),
        "instructions_chars": len(instructions),
        "system_prompt_chars": len(build_system_prompt(spec)),
    }


def _commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return out.stdout.strip() or "unknown"


async def measure(commit: str | None = None) -> dict[str, Any]:
    clients = {client: await measure_client(client) for client in CLIENTS}
    with tempfile.TemporaryDirectory(prefix="lyra-context-uat-") as run_dir:
        uat = await measure_uat(Path(run_dir))
    return {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "lyra_commit": commit or _commit(),
        "clients": clients,
        "uat": uat,
    }


def _table(record: dict[str, Any]) -> str:
    rows = [("", "tools chars", "~tokens", "prose chars", "prose %", "instructions")]
    for name, data in [*record["clients"].items(), ("uat default set", record["uat"])]:
        rows.append(
            (
                name,
                str(data["tools_chars"]),
                str(data["tools_chars"] // 4),
                str(data["prose_chars"]),
                f"{data['prose_chars'] / data['tools_chars']:.0%}",
                str(data["instructions_chars"]),
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(cell.rjust(w) for cell, w in zip(r, widths, strict=True)) for r in rows]
    lines.append(f"uat persona system prompt: {record['uat']['system_prompt_chars']} chars")
    biggest = sorted(record["clients"]["generic"]["tools"].items(), key=lambda kv: -kv[1])[:5]
    lines.append("largest tools (generic): " + ", ".join(f"{n} {c}" for n, c in biggest))
    return "\n".join(lines)


def _isolate() -> tempfile.TemporaryDirectory:
    """Point every data dir a client could pick at a throwaway directory."""
    home = tempfile.TemporaryDirectory(prefix="lyra-context-")
    os.environ["LYRA_BROWSER_DATA_DIR"] = str(Path(home.name) / "data")
    for name in ("LYRA_BROWSER_CLIENT", "VEGA_DATA_DIR", "HERMES_HOME"):
        os.environ.pop(name, None)
    return home


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--json", type=Path, default=None, help="write the record here")
    parser.add_argument("--commit", default=None, help="the commit to record (default: HEAD)")
    args = parser.parse_args(argv)
    home = _isolate()
    try:
        sys.path.insert(0, str(REPO / "src"))
        record = asyncio.run(measure(args.commit))
    finally:
        home.cleanup()
    print(_table(record))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(record, indent=2) + "\n"
        args.json.write_text(text.replace(str(Path.home()), "~"), encoding="utf-8")
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
