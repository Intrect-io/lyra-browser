"""Tool registration modules.

Each module exposes ``register(mcp, ctx)`` which attaches its tools to the
FastMCP server. ``register_all`` wires them in a fixed, reviewable order.
"""

from __future__ import annotations

from fastmcp import FastMCP

from ..activity import ActivityMiddleware
from ..context import ServerContext, _live_session_id
from . import (
    collaboration,
    devtools,
    dialogs,
    downloads,
    forms,
    interaction,
    layout,
    navigation,
    reading,
    steps,
    tabs,
    tasks,
    waiting,
)


def register_all(mcp: FastMCP, ctx: ServerContext) -> None:
    # Every tool call is counted in for its session while it runs: a session with a call
    # in flight is never let go as idle (see activity.py).
    mcp.add_middleware(ActivityMiddleware(ctx.activity, _live_session_id))
    navigation.register(mcp, ctx)
    interaction.register(mcp, ctx)
    dialogs.register(mcp, ctx)
    forms.register(mcp, ctx)
    reading.register(mcp, ctx)
    layout.register(mcp, ctx)
    tabs.register(mcp, ctx)
    waiting.register(mcp, ctx)
    downloads.register(mcp, ctx)
    collaboration.register(mcp, ctx)
    devtools.register(mcp, ctx)
    tasks.register(mcp, ctx)
    # Last: run_steps reaches the others through the server's own tool list.
    steps.register(mcp, ctx)
