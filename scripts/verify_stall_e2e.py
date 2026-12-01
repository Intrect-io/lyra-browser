#!/usr/bin/env python3
"""A navigation that never commits must not take the tab with it — against a real browser.

Companion to ``verify_browser_e2e.py`` (same contract: temporary profile, loopback site,
not part of the unit suite, explicit gates). The fixture's ``/hang`` accepts the
connection and answers nothing until the gate releases it, which is what a server that
went away mid-request looks like to a browser.

While a main-frame navigation is pending, the page's own context does not answer
(measured, see ``enforcement.NavigationGuard._stop``): a tool that merely gave up waiting
would leave a tab nobody can read. So the gate asserts more than the reply:

- ``navigate`` with ``timeout_ms`` answers ``timeout`` within that budget plus 5 s, names
  the URL it was going to (``pending_url``), and the load is stopped: ``read_page`` reads
  the previous document within 5 s, and when the server finally answers the tab stays.
- ``click`` on a link to ``/hang`` does the same within its ``timeout_ms`` plus 5 s.
- After either, the next action on that tab works.

The click case runs on the default guard backend and again on ``cdp``.

    .venv/bin/python scripts/verify_stall_e2e.py --headless-only
    LYRA_BROWSER_DRIVER=playwright .venv/bin/python scripts/verify_stall_e2e.py --headless-only
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_browser_e2e import build_tools, expect, free_port  # noqa: E402

# Released by the gate; a held /hang request answers once this is set.
RELEASE = threading.Event()
HUNG: list[str] = []

BUDGET_MS = 3000
SLACK_S = 5.0


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: str) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/home":
            self._send(
                "<title>home</title><h1>HOME-MARKER</h1>"
                '<a id="go" href="/hang">Go somewhere slow</a> '
                '<a id="ok" href="/other">Go somewhere fine</a>'
            )
        elif path == "/other":
            self._send("<title>other</title><p>OTHER-MARKER</p>")
        elif path == "/hang":
            HUNG.append(path)
            RELEASE.wait(60)
            try:
                self._send("<title>late</title><p>LATE-MARKER</p>")
            except OSError:
                pass  # the browser gave up on it: that is the point
        else:
            self.send_error(404)

    def log_message(self, *_args: object) -> None:
        pass


async def _released_then_stays(page, home: str) -> None:
    """Let the held response through; a stopped load must not take the tab after all."""
    RELEASE.set()
    await asyncio.sleep(1.5)
    expect(page.url == home, "the server answering later does not move the tab", page.url)
    RELEASE.clear()


async def _reads_home(tools, home: str, what: str) -> None:
    started = time.monotonic()
    read = await asyncio.wait_for(tools["read_page"](), SLACK_S + 5)
    took = time.monotonic() - started
    expect(
        "HOME-MARKER" in read.get("text", "") and took < SLACK_S,
        f"{what}: read_page reads the previous document within {SLACK_S:.0f}s",
        (round(took, 1), read.get("url"), read.get("text", "")[:80]),
    )
    got = await tools["get_url"]()
    expect(got.get("url") == home, f"{what}: the tab is still on the page it was on", got)


async def _navigate_case(tools, page, base: str) -> None:
    home = base + "home"
    await tools["navigate"](url=home, confirm=True)
    HUNG.clear()
    started = time.monotonic()
    reply = await asyncio.wait_for(
        tools["navigate"](url=base + "hang", confirm=True, timeout_ms=BUDGET_MS),
        BUDGET_MS / 1000 + SLACK_S + 30,
    )
    took = time.monotonic() - started
    expect(HUNG, "the browser did ask the server for /hang")
    expect(
        reply.get("status") == "timeout" and took < BUDGET_MS / 1000 + SLACK_S,
        "navigate answers timeout within timeout_ms + 5s",
        (round(took, 1), reply),
    )
    expect(
        str(reply.get("pending_url", "")).endswith("/hang") and reply.get("url") == home,
        "and names the URL it was going to and where the tab stands",
        reply,
    )
    expect(bool(reply.get("hint")), "with a hint saying how to go on", reply)
    await _reads_home(tools, home, "after navigate")
    await _released_then_stays(page, home)
    again = await tools["navigate"](url=base + "other", confirm=True)
    expect(
        again.get("status") == "ok" and again.get("title") == "other",
        "the next navigate on that tab works",
        again,
    )


async def _click_case(tools, page, base: str, label: str) -> None:
    home = base + "home"
    await tools["navigate"](url=home, confirm=True)
    HUNG.clear()
    started = time.monotonic()
    reply = await asyncio.wait_for(
        tools["click"](selector="#go", timeout_ms=BUDGET_MS), BUDGET_MS / 1000 + SLACK_S + 30
    )
    took = time.monotonic() - started
    expect(HUNG, f"[{label}] the click did send the browser to /hang")
    expect(
        reply.get("status") not in ("ok", None) and took < BUDGET_MS / 1000 + SLACK_S,
        f"[{label}] click answers a non-ok envelope within timeout_ms + 5s",
        (round(took, 1), reply),
    )
    expect(
        str(reply.get("pending_url", "")).endswith("/hang") and reply.get("url") == home,
        f"[{label}] and names the URL the click was taking the tab to",
        reply,
    )
    await _reads_home(tools, home, f"[{label}] after click")
    await _released_then_stays(page, home)
    went = await tools["click"](selector="#ok")
    expect(went.get("status") == "ok", f"[{label}] the next click on that tab works", went)
    for _ in range(50):
        if page.url.endswith("/other"):
            break
        await asyncio.sleep(0.1)
    expect(page.url == base + "other", f"[{label}] and it arrives", page.url)


async def run_mode(base: str, *, headless: bool) -> None:
    mode = "headless" if headless else "headful"
    for backend in ("default", "cdp"):
        tmp = tempfile.TemporaryDirectory(prefix=f"lyra-stall-{mode}-", ignore_cleanup_errors=True)
        saved = os.environ.get("LYRA_BROWSER_GUARD")
        if backend == "cdp":
            os.environ["LYRA_BROWSER_GUARD"] = "cdp"
        try:
            ctx, tools = await build_tools(Path(tmp.name), headless=headless)
        finally:
            if saved is None:
                os.environ.pop("LYRA_BROWSER_GUARD", None)
            else:
                os.environ["LYRA_BROWSER_GUARD"] = saved
        label = f"{mode}/{ctx.config.guard_backend}"
        print(f"\n[{label}] driver={os.environ.get('LYRA_BROWSER_DRIVER', 'auto')}")
        try:
            opened = await tools["open_browser"]()
            expect(opened.get("status") == "ok", f"[{label}] browser launches", opened)
            page = await ctx.session.page()
            if backend == "default":
                await _navigate_case(tools, page, base)
            await _click_case(tools, page, base, label)
            audit = ctx.config.audit_path.read_text()
            expect('"timeout"' in audit, f"[{label}] the timeout is in the audit trail")
        finally:
            RELEASE.set()
            await ctx.session.stop()
            RELEASE.clear()
            tmp.cleanup()


async def async_main(headless_only: bool, headful_only: bool) -> None:
    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}/"
    try:
        if not headful_only:
            await run_mode(base, headless=True)
        if not headless_only:
            await run_mode(base, headless=False)
    finally:
        RELEASE.set()
        server.shutdown()
        server.server_close()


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
