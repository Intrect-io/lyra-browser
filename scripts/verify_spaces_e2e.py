#!/usr/bin/env python3
"""Spaces against a real browser: two MCP sessions over streamable HTTP, one browser.

Companion to ``verify_browser_e2e.py`` (temporary profile, loopback sites, not part of the
unit suite). The server runs in this process and is reached by two real streamable-HTTP
MCP clients, so each has its own MCP session id — the key a space is made for. What the
*sites* recorded is asserted where it matters (which origin was visited by whom).

With ``LYRA_BROWSER_SPACES=1`` (spaces take the cdp guard on every driver):

- both sessions open the browser; neither gets ``session_conflict``;
- A's approval for site X does not let B there: B's ``navigate`` asks, and a link B clicks
  on its own page to X is refused by the guard (``blocked_by_policy``) while the same link
  clicked by A goes through — the guard judges the page's owner, not the latest caller;
- while A's navigation to a slow page is in flight, B is refused, and A still answers ok;
- ``tabs`` lists only the caller's tabs; another session's tab, and a tab no session
  opened (the user's), are ``not_your_tab`` to both;
- a popup opened by A's page is A's, and B never sees it;
- an idle space is let go on the next call of another, its tabs closed, the other untouched;
- ``close_browser`` from A closes A's tabs and leaves B working.

Headful (``--headful-only``, under xvfb), also: each space works in a window of its own; A
handing the browser to the user (``ask_user_to_do``) lets the user's navigation in A's
window through and nothing of B's; A's ``request_takeover`` stands A's tools down and not
B's, and ``resume_after_takeover`` gives A its tools back.

And with spaces off (headless run), the second session still gets ``session_conflict``.

    .venv/bin/python scripts/verify_spaces_e2e.py --headless-only
    LYRA_BROWSER_DRIVER=playwright .venv/bin/python scripts/verify_spaces_e2e.py --headless-only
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
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_browser_e2e import expect, free_port  # noqa: E402

VISITS: list[str] = []
IDLE_S = 6.0


def _page(host: str, x: str) -> str:
    return (
        f'<title>home</title><h1>HOME</h1><a id="go-x" href="{x}landing">to X</a> '
        f'<a id="pop" href="{host}child" target="_blank">pop</a> '
        f'<a id="slow" href="{host}slow">slow</a>'
    )


class Handler(BaseHTTPRequestHandler):
    host = ""
    x = ""

    def _send(self, body: str) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        port = self.server.server_address[1]
        VISITS.append(f"{port}{self.path}")
        if self.path == "/":
            self._send(_page(Handler.host, Handler.x))
        elif self.path == "/child":
            self._send("<title>child</title>")
        elif self.path == "/landing":
            self._send("<title>X</title><h1>X LANDING</h1>")
        elif self.path.startswith("/log/"):
            # Writes a console line and sends a request of its own: each space's log.
            who = self.path.rsplit("/", 1)[1]
            self._send(
                f"<title>log {who}</title><script>console.log('line-{who}');"
                f"fetch('/beacon-{who}')</script>"
            )
        elif self.path == "/confirm":
            self._send(
                "<title>confirm</title>"
                "<button id='ask' onclick=\"document.title = confirm('Delete?') ? 'yes' : 'no'\">"
                "ask</button>"
                "<button id='plain' onclick=\"document.title = 'plain'\">plain</button>"
            )
        elif self.path.startswith("/beacon-"):
            self._send("ok")
        elif self.path == "/slow":
            time.sleep(2.0)
            self._send("<title>slow</title>")
        else:
            self.send_error(404)

    def log_message(self, *_args: object) -> None:
        pass


def _serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/"


async def _start_server(data_dir: Path, *, spaces: bool, headless: bool = True):
    """The lyra server in this process, over streamable HTTP on a loopback port."""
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
    mcp = FastMCP("spaces-e2e")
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


async def _spaces_on(home: str, x: str, *, headless: bool = True) -> None:
    tmp = tempfile.TemporaryDirectory(prefix="lyra-spaces-", ignore_cleanup_errors=True)
    ctx, server, url = await _start_server(Path(tmp.name), spaces=True, headless=headless)
    expect(ctx.config.guard_backend == "cdp", "spaces take the cdp guard", ctx.config.guard_backend)
    a, b = _clients(url)
    try:
        async with a, b:
            await _both_open(a, b, home)
            await _devtools_per_space(a, b, home)
            await _dialogs_per_space(a, b, home)
            if not headless:
                await _windows_apart(ctx, a, b)
                await _handoff_per_space(ctx, a, b, home, x)
            await _grants_stay_apart(a, b, home, x)
            await _concurrent_calls(a, b, home, x)
            await _tabs_and_popups(ctx, a, b, home)
            await _close_leaves_the_other(ctx, a, b, home)
        await _idle_space_is_let_go(ctx, url, home)
    finally:
        await ctx.session.stop()
        server.cancel()
        with contextlib.suppress(BaseException):
            await server
        tmp.cleanup()


async def _both_open(a, b, home: str) -> None:
    opened_a = await _call(a, "open_browser")
    opened_b = await _call(b, "open_browser")
    expect(opened_a.get("status") == "ok", "A opens the browser", opened_a)
    expect(opened_b.get("status") == "ok", "B opens it too: no session_conflict", opened_b)
    for name, client in (("A", a), ("B", b)):
        went = await _call(client, "navigate", url=home, confirm=True)
        expect(went.get("status") == "ok", f"{name} reaches the home site", went)


async def _devtools_per_space(a, b, home: str) -> None:
    """Each space reads its own tabs' console and network log, by id too."""
    on_a = await _call(a, "console_messages", capture=True)
    expect(on_a.get("capture") is True, "A turns console capture on", on_a)
    off_b = await _call(b, "console_messages")
    expect(off_b.get("capture") is False, "B's capture stays off: the switch is A's", off_b)
    on_b = await _call(b, "console_messages", capture=True)
    expect(on_b.get("capture") is True, "B turns its own on", on_b)
    for name, client in (("A", a), ("B", b)):
        went = await _call(client, "navigate", url=f"{home}log/{name}")
        expect(went.get("status") == "ok", f"{name} loads a page that logs", went)
    await asyncio.sleep(1.0)  # the console line and the beacon, after load

    def texts(out: dict) -> list[str]:
        return [row.get("text", "") for row in out.get("entries", [])]

    lines_a = texts(await _call(a, "console_messages"))
    lines_b = texts(await _call(b, "console_messages"))
    expect("line-A" in lines_a and "line-B" not in lines_a, "A reads only its console", lines_a)
    expect("line-B" in lines_b and "line-A" not in lines_b, "B reads only its console", lines_b)

    def urls(out: dict) -> list[str]:
        return [row.get("url", "") for row in out.get("entries", [])]

    net_a = await _call(a, "network_requests", url_contains="beacon")
    net_b = await _call(b, "network_requests", url_contains="beacon")
    expect(
        any(u.endswith("/beacon-A") for u in urls(net_a))
        and not any(u.endswith("/beacon-B") for u in urls(net_a)),
        "A's network log holds A's request and not B's",
        urls(net_a),
    )
    expect(
        any(u.endswith("/beacon-B") for u in urls(net_b))
        and not any(u.endswith("/beacon-A") for u in urls(net_b)),
        "B's holds B's and not A's",
        urls(net_b),
    )
    all_a = await _call(a, "network_requests")
    all_b = await _call(b, "network_requests")
    ids_a = {row["id"] for row in all_a.get("entries", [])}
    ids_b = {row["id"] for row in all_b.get("entries", [])}
    expect(ids_a and ids_b and not ids_a & ids_b, "no request is in both logs", (ids_a, ids_b))
    a_beacon = next(r["id"] for r in net_a["entries"] if r["url"].endswith("/beacon-A"))
    mine = await _call(a, "network_request", id=a_beacon)
    expect(mine.get("id") == a_beacon, "A reads its request by id", mine)
    theirs = await _call(b, "network_request", id=a_beacon)
    expect(theirs.get("status") == "not_found", "B asking for A's id: not found", theirs)
    har = await _call(b, "export_har")
    text = Path(har.get("har_path", "")).read_text() if har.get("har_path") else ""
    expect(
        har.get("status") == "ok" and "beacon-B" in text and "beacon-A" not in text,
        "B's HAR holds B's traffic and none of A's",
        {k: v for k, v in har.items() if k != "har_path"},
    )
    for name, client in (("A", a), ("B", b)):
        back = await _call(client, "navigate", url=home)
        expect(back.get("status") == "ok", f"{name} goes home again", back)


async def _dialogs_per_space(a, b, home: str) -> None:
    """A's armed answer is A's: B's call in between neither spends nor expires it."""
    for name, client in (("A", a), ("B", b)):
        went = await _call(client, "navigate", url=f"{home}confirm")
        expect(went.get("status") == "ok", f"{name} opens a page that asks to confirm", went)
    armed = await _call(a, "handle_dialog", accept=True)
    expect(armed.get("status") == "ok", "A arms a yes for its next call", armed)

    b_click = await _call(b, "click", selector="#ask")
    b_dialogs = b_click.get("dialogs") or []
    expect(
        [(d.get("handled"), d.get("armed")) for d in b_dialogs] == [("dismissed", False)],
        "B's confirm, raised in B's call meanwhile, gets the default, not A's yes",
        b_click,
    )
    expect((await _call(b, "get_url")).get("title") == "no", "B's page heard no")

    a_click = await _call(a, "click", selector="#ask")
    a_dialogs = a_click.get("dialogs") or []
    expect(
        [(d.get("handled"), d.get("armed")) for d in a_dialogs] == [("accepted", True)],
        "A's next call: its confirm gets A's armed yes, which B's call left alone",
        a_click,
    )
    expect((await _call(a, "get_url")).get("title") == "yes", "A's page heard yes")
    b_again = await _call(b, "click", selector="#plain")
    expect(
        b_again.get("status") == "ok" and not b_again.get("dialogs"),
        "and B is never told of A's dialog",
        b_again,
    )
    for name, client in (("A", a), ("B", b)):
        back = await _call(client, "navigate", url=home)
        expect(back.get("status") == "ok", f"{name} goes home again", back)


async def _window_of(page) -> int:
    session = await page.context.new_cdp_session(page)
    try:
        info = await session.send("Target.getTargetInfo")
        found = await session.send(
            "Browser.getWindowForTarget", {"targetId": info["targetInfo"]["targetId"]}
        )
        return int(found["windowId"])
    finally:
        await session.detach()


def _space_of(ctx, client):
    """The space a client's calls land in, found by its MCP session id. Never by position:
    a space let go and made again moves to the end of the registry."""
    key = client.transport.get_session_id()
    space = ctx.spaces.get(key)
    expect(space is not None, "the client's session has a space", key)
    return space


async def _windows_apart(ctx, a, b) -> None:
    first, second = _space_of(ctx, a), _space_of(ctx, b)
    a_window, b_window = await _window_of(first.page), await _window_of(second.page)
    expect(
        a_window != b_window,
        "headful: each space works in a window of its own",
        (a_window, b_window),
    )


async def _handoff_per_space(ctx, a, b, home: str, x: str) -> None:
    a_page = _space_of(ctx, a).page
    asked = await _call(a, "ask_user_to_do", instruction="Sign in here, please.")
    expect(asked.get("status") == "awaiting_user", "A hands the browser to the user", asked)
    refused = await _call(b, "click", selector="#go-x")
    expect(
        refused.get("status") == "blocked_by_policy",
        "A's hand-off waves nothing of B's through: B's link to X is still refused",
        refused,
    )
    # The user, in A's window, goes where A has no approval for.
    await a_page.evaluate(f"location.href = {json.dumps(x + 'landing')}")
    for _ in range(100):
        if a_page.url.endswith("/landing"):
            break
        await asyncio.sleep(0.1)
    expect(
        a_page.url.endswith("/landing"),
        "the user's navigation in A's window goes through",
        a_page.url,
    )
    rows = [json.loads(line) for line in ctx.config.audit_path.read_text().splitlines()]
    expect(
        any(r.get("status") == "user_driven" for r in rows),
        "and the trail says the user drove it",
    )

    taken = await _call(a, "request_takeover", reason="captcha")
    expect(taken.get("status") == "takeover_active", "A hands over control", taken)
    stood_down = await _call(a, "click", selector="h1")
    expect(stood_down.get("status") == "takeover_active", "A's tools stand down", stood_down)
    working = await _call(b, "navigate", url=home, confirm=True)
    expect(working.get("status") == "ok", "B's do not", working)
    back = await _call(a, "resume_after_takeover", reason="the user is done")
    expect(back.get("status") == "ok", "A resumes", back)
    again = await _call(a, "navigate", url=home, confirm=True)
    expect(again.get("status") == "ok", "and drives its window again", again)


async def _grants_stay_apart(a, b, home: str, x: str) -> None:
    to_x = await _call(a, "navigate", url=x + "landing", confirm=True)
    expect(to_x.get("title") == "X", "A is approved for X and arrives", to_x)
    asked = await _call(b, "navigate", url=x + "landing")
    expect(asked.get("status") == "needs_approval", "A's approval does not carry B to X", asked)

    # The guard's layer: a link on B's own page, then the same link on A's.
    VISITS.clear()
    clicked = await _call(b, "click", selector="#go-x")
    expect(
        clicked.get("status") == "blocked_by_policy",
        "a link B clicks to X is refused by the guard: B's page is judged as B's",
        clicked,
    )
    xport = x.rstrip("/").rsplit(":", 1)[1]
    expect(
        not any(v.startswith(xport) for v in VISITS),
        "and X never heard from B",
        VISITS,
    )
    await _call(a, "navigate", url=home, confirm=True)
    went = await _call(a, "click", selector="#go-x")
    expect(went.get("status") == "ok", "the same link clicked by A goes through", went)
    expect((await _call(a, "get_url")).get("title") == "X", "A arrives at X")
    expect((await _call(b, "get_url")).get("title") == "home", "B is still home")


async def _concurrent_calls(a, b, home: str, x: str) -> None:
    await _call(a, "navigate", url=home, confirm=True)
    slow, refused = await asyncio.gather(
        _call(a, "click", selector="#slow"),
        _call(b, "click", selector="#go-x"),
    )
    expect(refused.get("status") == "blocked_by_policy", "B is refused meanwhile", refused)
    expect(
        slow.get("status") == "ok",
        "and A's slow navigation, in flight at the time, still answers ok",
        slow,
    )


async def _tabs_and_popups(ctx, a, b, home: str) -> None:
    from lyra_browser.origin import parse_origin
    from lyra_browser.permission import Capability

    # A popup's first request comes from a frame that does not exist yet, so it needs a
    # NAVIGATE grant with no initiator: the operator's (as in verify_tabs_e2e). Given to
    # A's space alone — the same popup from B's page must then be refused.
    a_space = _space_of(ctx, a)
    ctx.perms.grant(a_space.key, parse_origin(home), Capability.NAVIGATE)
    await _call(a, "navigate", url=home, confirm=True)
    refused = await _call(b, "click", selector="#pop")
    expect(
        refused.get("status") == "blocked_by_policy",
        "B's popup is refused: the operator's grant is A's",
        refused,
    )
    popped = await _call(a, "click", selector="#pop")
    expect(popped.get("new_tab") is True, "A's page opens the same popup", popped)
    a_tabs = await _call(a, "tabs")
    b_tabs = await _call(b, "tabs")
    a_urls = [t["url"] for t in a_tabs["tabs"]]
    expect(
        any(u.endswith("/child") for u in a_urls) and a_tabs["tab_count"] == 2,
        "the popup is A's: A lists its two tabs",
        a_tabs,
    )
    expect(
        b_tabs["tab_count"] == 1 and not any(t["url"].endswith("/child") for t in b_tabs["tabs"]),
        "B lists only its own tab",
        b_tabs,
    )
    a_index = a_tabs["tabs"][0]["index"]
    stolen = await _call(b, "tabs", action="switch", index=a_index, confirm=True)
    expect(stolen.get("status") == "not_your_tab", "B cannot switch to A's tab", stolen)

    # A tab no session opened: the user's.
    user = await ctx.session.new_tab()
    every = ctx.session.open_pages()
    user_index = next(i for i, p in enumerate(every) if p is user)
    for name, client in (("A", a), ("B", b)):
        refused = await _call(client, "tabs", action="close", index=user_index, confirm=True)
        expect(refused.get("status") == "not_your_tab", f"the user's tab is not {name}'s", refused)
    expect(not user.is_closed(), "and it is still open")
    await user.close()
    closed = await _call(a, "tabs", action="close", index=a_tabs["tabs"][-1]["index"], confirm=True)
    expect(closed.get("status") == "ok", "A closes its popup", closed)


async def _close_leaves_the_other(ctx, a, b, home: str) -> None:
    before = len(ctx.session.open_pages())
    closed = await _call(a, "close_browser")
    expect(closed.get("status") == "ok", "A closes its share of the browser", closed)
    expect(
        len(ctx.session.open_pages()) == before - 1 and ctx.session.live,
        "A's tab closed; the browser stays up for B",
        (before, len(ctx.session.open_pages())),
    )
    read = await _call(b, "read_page")
    expect("HOME" in read.get("text", ""), "B still reads its page", read)
    again = await _call(b, "navigate", url=home, confirm=True)
    expect(again.get("status") == "ok", "and still drives it", again)


async def _idle_space_is_let_go(ctx, url: str, home: str) -> None:
    a, b = _clients(url)
    async with a, b:
        for client in (a, b):
            await _call(client, "navigate", url=home, confirm=True)
        count = len(ctx.session.open_pages())
        await asyncio.sleep(IDLE_S + 1)
        kept = await _call(b, "get_url")
        expect(kept.get("title") == "home", "B, back after a pause, works", kept)
        b_tabs = (await _call(b, "tabs"))["tab_count"]
        # Every other space sat idle past the timeout (A's, and the earlier B's).
        expect(
            len(ctx.session.open_pages()) == b_tabs == 1 and count == 3,
            "and every space idle past the timeout was let go, its tabs closed",
            (count, len(ctx.session.open_pages()), b_tabs),
        )
        audit = ctx.config.audit_path.read_text()
        expect('"owner_timed_out"' in audit, "the audit trail says so")


async def _spaces_off(home: str) -> None:
    tmp = tempfile.TemporaryDirectory(prefix="lyra-nospaces-", ignore_cleanup_errors=True)
    ctx, server, url = await _start_server(Path(tmp.name), spaces=False)
    a, b = _clients(url)
    try:
        async with a, b:
            first = await _call(a, "open_browser")
            second = await _call(b, "open_browser")
            expect(first.get("status") == "ok", "spaces off: the first session opens", first)
            expect(
                second.get("status") == "session_conflict",
                "spaces off: the second still gets session_conflict",
                second,
            )
    finally:
        await ctx.session.stop()
        server.cancel()
        with contextlib.suppress(BaseException):
            await server
        tmp.cleanup()


async def async_main(headless_only: bool, headful_only: bool) -> None:
    home_srv, home = _serve()
    x_srv, x = _serve()
    Handler.host, Handler.x = home, x
    try:
        driver = os.environ.get("LYRA_BROWSER_DRIVER", "auto")
        if not headful_only:
            print(f"\n[spaces headless] driver={driver}")
            await _spaces_on(home, x)
            await _spaces_off(home)
        if not headless_only:
            print(f"\n[spaces headful] driver={driver}")
            await _spaces_on(home, x, headless=False)
    finally:
        for srv in (home_srv, x_srv):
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
