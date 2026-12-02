#!/usr/bin/env python3
"""Gate: ``lyra-browser --shared``: several stdio sessions, one browser (see shared.py).

Each "session" is a real stdio MCP client starting ``python -m lyra_browser --shared``,
the way Claude Code starts the plugin's server. They meet in one per-user server over
an owner-only unix socket. Everything is private to the run: its own XDG_RUNTIME_DIR,
its own data dir, a loopback site. Checks:

- the first launcher starts the server within Claude Code's 30 s; the socket dir is
  0700 and both sockets 0600; one server, one Chrome, the shared profile for both
  (no ``instance``);
- separate spaces: B cannot list or switch to A's tab;
- consent reaches the session that asked: A's elicitation approves A's navigation,
  B's declines B's, and a client with no elicitation gets the non-elicit path
  (``legacy``), each by the audit's ``consent_channel``;
- Claude Code's bypass field rides the proxy per call (``bypass`` for the call that
  carries it, a prompt for the one that does not);
- a screenshot's image block survives the proxy;
- after every session has gone, the server exits within its idle time + 5 s and its
  sockets are gone;
- a server killed with -9 is replaced: a connected session's next call works in a new
  browser, and a new session starting on its stale socket works too.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
from verify_browser_e2e import expect, free_port  # noqa: E402

IDLE_S = 3.0


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = f"<title>{self.path.strip('/') or 'home'}</title><h1>{self.path}</h1>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


def _serve() -> tuple[ThreadingHTTPServer, str, str]:
    server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    # Two origins on one server: the second needs its own approval.
    return server, f"http://127.0.0.1:{port}/", f"http://localhost:{port}/"


def _approve(answer: str):
    from fastmcp.client.elicitation import ElicitResult

    asked: list[str] = []

    async def handler(message, _response_type, _params, _context):
        asked.append(message)
        if answer == "approve":
            return ElicitResult(action="accept", content={"value": "approve"})
        return ElicitResult(action="decline")

    handler.asked = asked  # type: ignore[attr-defined]
    return handler


def _client(env: dict[str, str], headless: bool, elicitation=None):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    args = ["-m", "lyra_browser", "--shared", "--client", "claude-code"]
    args.append("--headless" if headless else "--no-headless")
    transport = StdioTransport(sys.executable, args, env=env, keep_alive=False)
    return Client(transport, elicitation_handler=elicitation, timeout=120)


async def _call(client, name: str, **args) -> dict:
    result = await client.call_tool(name, args, raise_on_error=False)
    if result.structured_content:
        return result.structured_content
    text = "".join(getattr(c, "text", "") for c in result.content)
    try:
        return json.loads(text)
    except ValueError:
        return {"status": "raw", "text": text}


def _procs() -> dict[int, tuple[list[bytes], bytes]]:
    out = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with contextlib.suppress(OSError):
                out[int(entry.name)] = (
                    (entry / "cmdline").read_bytes().split(b"\0"),
                    (entry / "environ").read_bytes(),
                )
    return out


def servers_of(data_dir: Path) -> list[int]:
    """Shared servers of this run's data dir."""
    mark = f"LYRA_BROWSER_DATA_DIR={data_dir}".encode()
    return [
        pid
        for pid, (cmd, env) in _procs().items()
        if b"--shared-server" in cmd and mark in env.split(b"\0")
    ]


def browsers_on(profile: Path) -> list[int]:
    """Chrome browser processes (not renderers, helpers) on ``profile``."""
    needle = f"--user-data-dir={profile}".encode()
    return [
        pid
        for pid, (cmd, _) in _procs().items()
        if needle in cmd and not any(arg.startswith(b"--type=") for arg in cmd)
    ]


def _audit(data_dir: Path) -> list[dict]:
    path = data_dir / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _consents(data_dir: Path, origin: str) -> list[tuple[str, str, str]]:
    """(space, consent_channel, detail) of every consent answer for ``origin``."""
    origin = origin.rstrip("/")
    return [
        (str(row.get("space")), str(row["args"]["consent_channel"]), str(row.get("detail")))
        for row in _audit(data_dir)
        if row.get("origin") == origin and "consent_channel" in (row.get("args") or {})
    ]


def _gone_within(alive, seconds: float):
    deadline = time.monotonic() + seconds
    while (left := alive()) and time.monotonic() < deadline:
        time.sleep(0.2)
    return left


@dataclass
class Run:
    env: dict[str, str]
    data_dir: Path
    run_dir: Path
    home: str
    other: str
    headless: bool

    def client(self, elicitation=None):
        return _client(self.env, self.headless, elicitation)

    @property
    def sockdir(self) -> Path:
        return self.run_dir / "lyra-browser"

    def sockets(self) -> list[Path]:
        return sorted(self.sockdir.glob("shared-*.sock")) + sorted(
            self.sockdir.glob("shared-*.life")
        )


async def run(headless: bool) -> None:
    site, home, other = _serve()
    root = Path(tempfile.mkdtemp(prefix="lyra-sh-"))
    run_dir, data_dir = root / "run", root / "data"
    run_dir.mkdir(mode=0o700)
    data_dir.mkdir()
    env = {
        **os.environ,
        "XDG_RUNTIME_DIR": str(run_dir),
        "LYRA_BROWSER_DATA_DIR": str(data_dir),
        "LYRA_BROWSER_SHARED_IDLE": str(IDLE_S),
        "LYRA_BROWSER_CONSENT_TIMEOUT": "30",
        "PYTHONPATH": str(REPO / "src"),
    }
    env.pop("LYRA_BROWSER_SPACES", None)
    r = Run(env, data_dir, run_dir, home, other, headless)
    mode = "headless" if headless else "headful"
    print(f"\n[{mode}] driver={os.environ.get('LYRA_BROWSER_DRIVER', 'auto')} root={root}")
    try:
        await _sessions(r)
        await _killed_server(r)
    finally:
        for pid in servers_of(data_dir) + browsers_on(data_dir / "profile"):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        site.shutdown()
        site.server_close()
        shutil.rmtree(root, ignore_errors=True)


async def _sessions(r: Run) -> None:
    yes, no = _approve("approve"), _approve("deny")
    a = r.client(yes)
    started = time.monotonic()
    async with a:
        await a.list_tools()
        took = time.monotonic() - started
        expect(took < 30, f"the first session starts the server in {took:.1f} s (< 30)", took)
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in r.sockets()}
        dir_mode = stat.S_IMODE(r.sockdir.stat().st_mode)
        expect(
            dir_mode == 0o700 and len(modes) == 2 and set(modes.values()) == {0o600},
            "the socket dir is 0700 and both sockets 0600",
            (oct(dir_mode), {k: oct(v) for k, v in modes.items()}),
        )
        b, c = r.client(no), r.client(None)
        async with b, c:
            servers = servers_of(r.data_dir)
            expect(len(servers) == 1, "three sessions, one server", servers)
            await _one_browser(r, {"A": a, "B": b, "C": c})
            await _consent_per_session(r, a, b, c, yes, no)
            await _spaces_apart(a, b)
            await _bypass_per_call(r, a, b, yes, no)
            shot = await a.call_tool("screenshot", {}, raise_on_error=False)
            kinds = [getattr(block, "type", "") for block in shot.content]
            expect("image" in kinds, "a screenshot's image block survives the proxy", kinds)
    left = _gone_within(lambda: servers_of(r.data_dir), IDLE_S + 5)
    expect(not left, f"every session gone: the server exits within {IDLE_S + 5:.0f} s", left)
    expect(not r.sockets(), "and its sockets are gone", r.sockets())
    stray = _gone_within(lambda: browsers_on(r.data_dir / "profile"), 10)
    expect(not stray, "and its Chrome with it", stray)


async def _one_browser(r: Run, sessions: dict) -> None:
    opened = {name: await _call(s, "open_browser") for name, s in sessions.items()}
    expect(
        all(o.get("status") == "ok" for o in opened.values()),
        "every session opens the browser",
        opened,
    )
    expect(
        all(o.get("profile") == "shared" for o in opened.values()),
        "all on the shared profile (none on an instance profile)",
        {n: o.get("profile") for n, o in opened.items()},
    )
    chrome = browsers_on(r.data_dir / "profile")
    expect(len(chrome) == 1, "one Chrome for all of them", chrome)


async def _consent_per_session(r: Run, a, b, c, yes, no) -> None:
    went = await _call(a, "navigate", url=r.home)
    expect(went.get("status") == "ok", "A's own dialog approves A's navigation", went)
    expect(yes.asked and not no.asked, "and only A was asked", (yes.asked, no.asked))
    refused = await _call(b, "navigate", url=r.home)
    expect(refused.get("status") == "needs_approval", "B's dialog declines B's", refused)
    expect(bool(no.asked), "B was asked, in B's own session", no.asked)
    unasked = await _call(c, "navigate", url=r.home)
    expect(
        unasked.get("status") == "needs_approval",
        "C, with no elicitation, is not shown a dialog it cannot answer",
        unasked,
    )
    rows = _consents(r.data_dir, r.home)
    spaces = {space for space, _, _ in rows}
    expect(
        len(rows) == 3
        and len(spaces) == 3
        and rows[0][1] == "elicit"
        and rows[1][1:] == ("denied", "user decline")
        and rows[2][1] == "denied"
        and "declares no elicitation" in rows[2][2],
        "the audit: A elicited and approved, B elicited and declined, C never elicited "
        "(its client declares no elicitation), each in its own space",
        rows,
    )


async def _spaces_apart(a, b) -> None:
    tabs_a, tabs_b = await _call(a, "tabs"), await _call(b, "tabs")
    a_index = next(t["index"] for t in tabs_a.get("tabs", []) if t.get("title") == "home")
    expect(
        all(t["index"] != a_index for t in tabs_b.get("tabs", [])),
        "B does not list A's tab",
        (tabs_a, tabs_b),
    )
    stolen = await _call(b, "tabs", action="switch", index=a_index)
    expect(stolen.get("status") == "not_your_tab", "nor can it switch to it", stolen)


async def _bypass_per_call(r: Run, a, b, yes, no) -> None:
    asked = len(yes.asked)
    bypassed = await _call(a, "navigate", url=r.other, consent_override="bypassPermissions")
    expect(bypassed.get("status") == "ok", "Claude Code's bypass field rides the proxy", bypassed)
    expect(len(yes.asked) == asked, "A was not asked for that call", yes.asked)
    channels = [channel for _, channel, _ in _consents(r.data_dir, r.other)]
    expect(channels[:1] == ["bypass"], "the audit says bypass", channels)
    asked_b = len(no.asked)
    plain = await _call(b, "navigate", url=r.other)
    expect(
        plain.get("status") == "needs_approval" and len(no.asked) > asked_b,
        "B's call without the field is still asked: bypass is per call",
        plain,
    )


async def _killed_server(r: Run) -> None:
    env, data_dir = r.env, r.data_dir
    a = r.client(_approve("approve"))
    async with a:
        first = await _call(a, "open_browser")
        expect(first.get("status") == "ok", "a new session starts a new server", first)
        (old,) = servers_of(data_dir)
        os.kill(old, signal.SIGKILL)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            now = [p for p in servers_of(data_dir) if p != old]
            if now:
                break
            await asyncio.sleep(0.2)
        expect(bool(now), "killed with -9, the server is replaced for the session", now)
        again = await _call(a, "open_browser")
        expect(again.get("status") == "ok", "and the session's next call works", again)
        d = r.client(_approve("approve"))
        async with d:
            joined = await _call(d, "open_browser")
            expect(joined.get("status") == "ok", "a new session joins the new server", joined)
            expect(len(servers_of(data_dir)) == 1, "still one server", servers_of(data_dir))
        (current,) = servers_of(data_dir)
        os.kill(current, signal.SIGKILL)
        stale = list((Path(env["XDG_RUNTIME_DIR"]) / "lyra-browser").glob("shared-*.sock"))
        expect(bool(stale), "killed again, it leaves a stale socket behind", stale)
    e = r.client(_approve("approve"))
    async with e:
        fresh = await _call(e, "open_browser")
        expect(fresh.get("status") == "ok", "a session starting on a stale socket works", fresh)


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--headless-only", action="store_true")
    group.add_argument("--headful-only", action="store_true")
    args = parser.parse_args()
    if not Path("/proc").exists():
        print("SKIP  verify_shared_e2e reads /proc (Linux only)")
        return 0
    if not args.headful_only:
        asyncio.run(run(headless=True))
    if not args.headless_only:
        asyncio.run(run(headless=False))
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
