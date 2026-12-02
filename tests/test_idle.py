"""Idle means quiet: a session with a call in flight is never let go (activity.py).

The real-browser proof is ``scripts/verify_idle_e2e.py``; these pin the count, the end
stamp, the middleware that feeds them, and both claim paths reading them.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from fastmcp import Client, FastMCP

from conftest import FakeSession
from lyra_browser import context as context_module
from lyra_browser.activity import ActivityMiddleware, CallActivity
from lyra_browser.approval import CollaborationState
from lyra_browser.audit import AuditLog
from lyra_browser.config import Config
from lyra_browser.context import ServerContext


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_a_call_counts_in_and_out_and_stamps_its_end():
    clock = Clock()
    activity = CallActivity(clock)
    assert not activity.busy("a")
    with activity.call("a"):
        assert activity.busy("a") and not activity.busy("b")
        with activity.call("a"):  # two calls of one session at once
            assert activity.busy("a")
        assert activity.busy("a"), "one call is still running"
        clock.now = 130.0
        assert activity.quiet_for("a", seen_at=0.0) == 0.0, "never quiet while busy"
    assert not activity.busy("a")
    clock.now = 140.0
    # Seen starting at 50, ended at 130: quiet for 10, not 90.
    assert activity.quiet_for("a", seen_at=50.0) == 10.0
    assert activity.quiet_for("b", seen_at=50.0) == 90.0, "no call ever ended: seen_at"


def test_a_call_that_fails_or_is_cancelled_still_ends():
    activity = CallActivity()
    with pytest.raises(RuntimeError), activity.call("a"):
        raise RuntimeError("tool blew up")
    assert not activity.busy("a")

    async def cancelled() -> None:
        with activity.call("b"):
            await asyncio.sleep(10)

    async def run() -> None:
        task = asyncio.create_task(cancelled())
        await asyncio.sleep(0)
        assert activity.busy("b")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert not activity.busy("b")


def test_forget_keeps_a_busy_sessions_record():
    clock = Clock()
    activity = CallActivity(clock)
    with activity.call("a"):
        pass
    activity.forget("a")
    clock.now = 200.0
    assert activity.quiet_for("a", seen_at=150.0) == 50.0, "forgotten: back to seen_at"
    assert activity.quiet_for(None, seen_at=150.0) == 50.0


async def test_the_middleware_counts_every_tool_call_while_it_runs():
    activity = CallActivity()
    mcp = FastMCP("t")
    mcp.add_middleware(ActivityMiddleware(activity, lambda: "s1"))
    release = asyncio.Event()
    seen: list[bool] = []

    @mcp.tool
    async def slow() -> str:
        seen.append(activity.busy("s1"))
        await release.wait()
        return "done"

    @mcp.tool
    async def boom() -> str:
        raise ValueError("no")

    async with Client(mcp) as client:
        task = asyncio.create_task(client.call_tool("slow", {}))
        for _ in range(100):
            if seen:
                break
            await asyncio.sleep(0.01)
        assert seen == [True] and activity.busy("s1"), "counted in while it runs"
        release.set()
        await task
        assert not activity.busy("s1"), "and out when it returns"
        await client.call_tool("boom", {}, raise_on_error=False)
        assert not activity.busy("s1"), "and out when it raises"


def test_register_all_adds_the_middleware(tmp_path, page):
    from lyra_browser.tools import register_all

    ctx = _ctx(tmp_path, page, spaces=False)
    mcp = FastMCP("t")
    register_all(mcp, ctx)
    assert any(isinstance(m, ActivityMiddleware) for m in mcp.middleware)


def _ctx(tmp_path, page, *, spaces: bool) -> ServerContext:
    cfg = Config(spaces=spaces, headless=False, owner_idle_timeout_s=60.0)
    cfg.data_dir = tmp_path
    cfg.__post_init__()
    return ServerContext(
        config=cfg,
        session=FakeSession(page),
        audit=AuditLog(cfg.audit_path),
        collab=CollaborationState(require_approval=True),
    )


def _as(monkeypatch, key: str) -> None:
    monkeypatch.setattr(context_module, "_live_session_id", lambda: key)


async def test_spaces_on_a_busy_space_is_not_let_go(tmp_path, page, monkeypatch):
    ctx = _ctx(tmp_path, page, spaces=True)
    a = ctx.spaces.get_or_create("a")
    a.seen_at = time.monotonic() - 1000  # its last call began long ago...
    _as(monkeypatch, "b")
    with ctx.activity.call("a"):  # ...and is still running
        await context_module.claim_session(ctx)
        assert ctx.spaces.get("a") is a, "a call in flight is not idle"
    await context_module.claim_session(ctx)
    assert ctx.spaces.get("a") is a, "quiet counts from the end of that call"

    ctx.activity._ended["a"] = time.monotonic() - 1000  # ended long ago
    await context_module.claim_session(ctx)
    assert ctx.spaces.get("a") is None, "quiet past the timeout: let go"
    assert ctx.spaces.get("b") is not None
    assert "a" not in ctx.activity._ended, "and what was known of it is dropped"


async def test_spaces_off_a_busy_holder_is_not_displaced(tmp_path, page, monkeypatch):
    ctx = _ctx(tmp_path, page, spaces=False)
    ctx.owner_session = "a"
    ctx.owner_seen_at = time.monotonic() - 1000
    _as(monkeypatch, "b")
    with ctx.activity.call("a"):
        refused = await context_module.claim_session(ctx)
        assert refused["status"] == "session_conflict", "a working holder is not idle"
        assert ctx.owner_session == "a"
    refused = await context_module.claim_session(ctx)
    assert refused["status"] == "session_conflict", "quiet counts from the end of the call"

    ctx.activity._ended["a"] = time.monotonic() - 1000
    assert await context_module.claim_session(ctx) is None, "quiet past the timeout: b is in"
    assert ctx.owner_session == "b"


@pytest.mark.parametrize("handed", ["takeover", "user_turn"])
async def test_spaces_on_a_window_with_the_person_is_not_let_go(
    tmp_path, page, monkeypatch, handed
):
    ctx = _ctx(tmp_path, page, spaces=True)
    a = ctx.spaces.get_or_create("a")
    a.seen_at = time.monotonic() - 1000
    setattr(a.collab, handed, True)  # the person works in A's window; A waits, quiet
    _as(monkeypatch, "b")
    await context_module.claim_session(ctx)
    assert ctx.spaces.get("a") is a, "a window with the person is not idle"
    assert getattr(a.collab, handed), "and stays theirs"

    setattr(a.collab, handed, False)  # A took it back...
    with ctx.activity.call("a"):
        pass  # ...in a call that just ended
    await context_module.claim_session(ctx)
    assert ctx.spaces.get("a") is a, "quiet counts from the end of the call that took it back"
    ctx.activity._ended["a"] = time.monotonic() - 1000
    await context_module.claim_session(ctx)
    assert ctx.spaces.get("a") is None, "then, quiet past the timeout, it is let go"


@pytest.mark.parametrize("handed", ["takeover", "user_turn"])
async def test_spaces_off_a_holder_whose_window_is_with_the_person_is_not_displaced(
    tmp_path, page, monkeypatch, handed
):
    ctx = _ctx(tmp_path, page, spaces=False)
    ctx.owner_session = "a"
    ctx.owner_seen_at = time.monotonic() - 1000
    setattr(ctx.spaces.holder.collab, handed, True)
    _as(monkeypatch, "b")
    refused = await context_module.claim_session(ctx)
    assert refused["status"] == "session_conflict", "the person is working: not idle"
    assert ctx.owner_session == "a"

    setattr(ctx.spaces.holder.collab, handed, False)
    assert await context_module.claim_session(ctx) is None, "handed back and quiet: b is in"
    assert ctx.owner_session == "b"
