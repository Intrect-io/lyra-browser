#!/usr/bin/env python3
"""Idle means quiet: a session with a call in flight is never let go, against a real browser.

A holder (spaces off) or a space (spaces on) quiet for ``owner_idle_timeout_s`` is let go
on another session's next call, its tabs closed. Quiet is counted from the end of its last
call: a session part-way through a long call is working. This gate gives the server a short
timeout and has session A make a call that outlasts it (``wait_for`` a text the page writes
only later), while session B calls in the middle:

- spaces on: B's call does not let A's space go. A keeps its space and its tab, A's call
  answers ok, and the audit has no ``owner_timed_out``. Once A's call has ended and A has
  been quiet past the timeout, B's next call lets A go, as before.
- spaces off: B is refused with ``session_conflict`` while A's call runs, and A keeps the
  browser. Once A has been quiet past the timeout, B is admitted.

Two real streamable-HTTP MCP clients on one in-process server, loopback sites only,
a temporary profile; not part of the unit suite.

    .venv/bin/python scripts/verify_idle_e2e.py --headless-only
    LYRA_BROWSER_DRIVER=playwright .venv/bin/python scripts/verify_idle_e2e.py --headless-only
    xvfb-run -a .venv/bin/python scripts/verify_idle_e2e.py --headful-only
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_browser_e2e import expect, free_port  # noqa: E402

IDLE_S = 3.0
# The page writes READY this long after it loads: A's wait_for outlasts the timeout.
LATE_S = IDLE_S + 3.0
# When B calls, measured from the start of A's long call: past the timeout, before READY.
B_AFTER_S = IDLE_S + 1.5


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: str) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            self._send("<title>home</title><h1>HOME</h1>")
        elif self.path == "/late":
            self._send(
                "<title>late</title><p id='p'>waiting</p><script>setTimeout(() => "
                f"document.getElementById('p').textContent = 'READY', {int(LATE_S * 1000)})"
                "</script>"
            )
        else:
            self.send_error(404)

    def log_message(self, *_args: object) -> None:
        pass


def _serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/"


async def _start_server(data_dir: Path, *, spaces: bool, headless: bool):
    """The lyra server in this process, over streamable HTTP, with a short idle timeout."""
    from fastmcp import FastMCP

    from lyra_browser.approval import CollaborationState
    from lyra_browser.audit import AuditLog
    from lyra_browser.config import Config
    from lyra_browser.context import ServerContext
    from lyra_browser.session import BrowserSession
    from lyra_browser.tools import register_all

    extra = {}
    if "LYRA_BROWSER_DRIVER" in os.environ:
        extra["driver"] = os.environ["LYRA_BROWSER_DRIVER"]
    cfg = Config(
        data_dir=data_dir,
        headless=headless,
        spaces=spaces,
        consent_channel="legacy",
        owner_idle_timeout_s=IDLE_S,
        **extra,
    )
    cfg.capture_dir = data_dir / "captures"
    ctx = ServerContext(
        config=cfg,
        session=BrowserSession(cfg),
        audit=AuditLog(cfg.audit_path),
        collab=CollaborationState(require_approval=cfg.require_approval),
    )
    mcp = FastMCP("idle-e2e")
    register_all(mcp, ctx)
    port = free_port()
    task = asyncio.create_task(
        mcp.run_http_async(show_banner=False, host="127.0.0.1", port=port, log_level="error")
    )
    for _ in range(200):
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.2):
            break
        await asyncio.sleep(0.05)
    return ctx, task, f"http://127.0.0.1:{port}/mcp"


async def _call(client, name: str, **args) -> dict:
    result = await client.call_tool(name, args, raise_on_error=False)
    if result.structured_content:
        return result.structured_content
    text = "".join(getattr(c, "text", "") for c in result.content)
    try:
        return json.loads(text)
    except ValueError:
        return {"status": "raw", "text": text}


def _clients(url: str):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    return Client(StreamableHttpTransport(url), timeout=60), Client(
        StreamableHttpTransport(url), timeout=60
    )


def _timed_out(ctx) -> list[dict]:
    """The audit's ``owner_timed_out`` rows: who was let go for idleness."""
    path = Path(ctx.config.audit_path)
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in rows if r.get("status") == "owner_timed_out"]


async def _stop(ctx, server, tmp) -> None:
    await ctx.session.stop()
    server.cancel()
    with contextlib.suppress(BaseException):
        await server
    tmp.cleanup()


async def _long_call(a, home: str) -> asyncio.Task:
    """A loads the late page, then waits for READY: a call longer than the timeout."""
    went = await _call(a, "navigate", url=f"{home}late", confirm=True)
    expect(went.get("status") == "ok", "A loads the page that writes READY late", went)
    task = asyncio.create_task(_call(a, "wait_for", text="READY", timeout_ms=30000))
    await asyncio.sleep(0.2)  # let the call reach the server before the clock starts
    return task


async def _spaces_on(home: str, *, headless: bool) -> None:
    tmp = tempfile.TemporaryDirectory(prefix="lyra-idle-on-", ignore_cleanup_errors=True)
    ctx, server, url = await _start_server(Path(tmp.name), spaces=True, headless=headless)
    a, b = _clients(url)
    try:
        async with a, b:
            for name, client in (("A", a), ("B", b)):
                opened = await _call(client, "open_browser")
                expect(opened.get("status") == "ok", f"spaces on: {name} opens the browser")
                went = await _call(client, "navigate", url=home, confirm=True)
                expect(went.get("status") == "ok", f"{name} reaches the home site", went)
            a_key = a.transport.get_session_id()
            b_key = b.transport.get_session_id()
            expect(a_key != b_key and ctx.spaces.get(a_key), "A and B are two spaces")

            waiting = await _long_call(a, home)
            await asyncio.sleep(B_AFTER_S)
            expect(not waiting.done(), "A's wait is still running past the timeout")
            seen = await _call(b, "get_url")
            expect(seen.get("title") == "home", "B calls meanwhile and is served", seen)
            a_space = ctx.spaces.get(a_key)
            expect(a_space is not None, "B's call did not let A's busy space go")
            expect(bool(a_space.live_pages()), "A's tab is still open")
            expect(not _timed_out(ctx), "and nobody was audited as timed out", _timed_out(ctx))
            done = await waiting
            expect(done.get("status") == "ok", "A's long call answers ok", done)
            expect(ctx.spaces.get(a_key) is a_space, "in the same space it started in")

            # Quiet now: counted from the end of that call.
            await asyncio.sleep(IDLE_S + 1.5)
            await _call(b, "get_url")
            expect(ctx.spaces.get(a_key) is None, "quiet past the timeout, A is let go")
            expect(ctx.spaces.get(b_key) is not None, "and B is untouched")
            gone = _timed_out(ctx)
            expect(len(gone) == 1, "the audit says A timed out, once", gone)
    finally:
        await _stop(ctx, server, tmp)


async def _spaces_off(home: str, *, headless: bool) -> None:
    tmp = tempfile.TemporaryDirectory(prefix="lyra-idle-off-", ignore_cleanup_errors=True)
    ctx, server, url = await _start_server(Path(tmp.name), spaces=False, headless=headless)
    a, b = _clients(url)
    try:
        async with a, b:
            opened = await _call(a, "open_browser")
            expect(opened.get("status") == "ok", "spaces off: A opens the browser", opened)
            a_key = a.transport.get_session_id()
            b_key = b.transport.get_session_id()
            expect(ctx.owner_session == a_key, "A holds it")

            waiting = await _long_call(a, home)
            await asyncio.sleep(B_AFTER_S)
            expect(not waiting.done(), "A's wait is still running past the timeout")
            refused = await _call(b, "navigate", url=home, confirm=True)
            expect(
                refused.get("status") == "session_conflict",
                "B is refused while A's call runs: a working holder is not idle",
                refused,
            )
            expect(ctx.owner_session == a_key, "A still holds the browser")
            expect(not _timed_out(ctx), "and nobody was audited as timed out", _timed_out(ctx))
            done = await waiting
            expect(done.get("status") == "ok", "A's long call answers ok", done)

            await asyncio.sleep(IDLE_S + 1.5)
            admitted = await _call(b, "navigate", url=home, confirm=True)
            expect(
                admitted.get("status") == "ok", "quiet past the timeout, B is admitted", admitted
            )
            expect(ctx.owner_session == b_key, "and B holds the browser now")
            gone = _timed_out(ctx)
            expect(len(gone) == 1, "the audit says A timed out, once", gone)
    finally:
        await _stop(ctx, server, tmp)


async def async_main(headless_only: bool, headful_only: bool) -> None:
    srv, home = _serve()
    try:
        driver = os.environ.get("LYRA_BROWSER_DRIVER", "auto")
        for headless in (True, False):
            if (headless and headful_only) or (not headless and headless_only):
                continue
            mode = "headless" if headless else "headful"
            print(f"\n[idle {mode}] driver={driver} timeout={IDLE_S}s")
            await _spaces_on(home, headless=headless)
            await _spaces_off(home, headless=headless)
    finally:
        srv.shutdown()
        srv.server_close()


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--headless-only", action="store_true")
    group.add_argument("--headful-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(async_main(args.headless_only, args.headful_only))
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
