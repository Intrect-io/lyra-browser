#!/usr/bin/env python3
"""run_steps against a real browser: a batch is its steps, each judged as its own call.

Companion to ``verify_browser_e2e.py`` (same contract: temporary profile, loopback site,
not part of the unit suite, explicit gates). What the *site* recorded is asserted, not
what the tool said: form bodies it received and the marks (``/hit?i=N``) each button
sends, so a step that ran when it should not have shows up here.

- A five-step form fill whose last step declares ``submits=true`` (with ``confirm``, the
  one approval) sends exactly that form.
- An undeclared form submission in step 3 is stopped by the guard: ``blocked_by_policy``,
  ``stopped.index == 2``, and the site never hears from steps 4 and 5.
- A step that needs an approval nobody gave stops the batch with ``needs_approval`` and
  its index.
- A disallowed tool in the list refuses the batch before step 1 runs.
- The audit trail has one row per step, marked with the batch and the step's index.

The blocked case runs on the default guard backend and again on ``cdp``.

    .venv/bin/python scripts/verify_steps_e2e.py --headless-only
    LYRA_BROWSER_DRIVER=playwright .venv/bin/python scripts/verify_steps_e2e.py --headless-only
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_browser_e2e import build_tools, expect, free_port  # noqa: E402

HITS: list[str] = []
POSTS: list[dict] = []

_MARKS = "".join(
    f'<button id="m{i}" type="button" onclick="fetch(\'/hit?i={i}\')">Mark {i}</button>'
    for i in range(1, 6)
)

FORM = (
    """<title>form</title><h1>Sign up</h1>
<form action="/done" method="post">
 <label>Name <input id="name" name="name"></label>
 <label>Email <input id="email" name="email"></label>
 <label>Plan <select id="plan" name="plan"><option>Free</option><option>Pro</option>
 </select></label>
 <label><input type="checkbox" id="agree" name="agree"> I agree</label>
 <button id="send">Send</button>
 <button id="sneak" type="button" onclick="document.querySelector('form').submit()">Sneak</button>
</form>"""
    + _MARKS
)


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: str) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/hit":
            HITS.append(parse_qs(url.query).get("i", [""])[0])
            self._send("ok")
        elif url.path in ("/", "/form"):
            self._send(FORM)
        elif url.path == "/elsewhere":
            self._send("<title>elsewhere</title>")
        else:
            self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = parse_qs(self.rfile.read(length).decode())
        POSTS.append({k: v[0] for k, v in body.items()})
        self._send("<title>done</title><h1>Thanks for signing up</h1>")

    def log_message(self, *_args: object) -> None:
        pass


async def _settle() -> None:
    # A mark is a fetch the page sends after the click returns.
    await asyncio.sleep(0.6)


def _audit(ctx) -> list[dict]:
    lines = ctx.config.audit_path.read_text().splitlines()
    return [json.loads(line) for line in lines if line]


async def _fill_and_send(tools, ctx, base: str, label: str) -> None:
    await tools["navigate"](url=base + "form", confirm=True)
    POSTS.clear()
    result = await tools["run_steps"](
        steps=[
            {"tool": "type_text", "args": {"selector": "#name", "value": "Ada"}},
            {"tool": "type_text", "args": {"selector": "#email", "value": "ada@example.com"}},
            {"tool": "select_option", "args": {"selector": "#plan", "label": "Pro"}},
            {"tool": "click", "args": {"selector": "#agree"}},
            {
                "tool": "click",
                "args": {
                    "selector": "#send",
                    "submits": True,
                    "confirm": True,
                    "reason": "send the sign-up form",
                },
            },
        ],
        observe="text",
    )
    expect(
        result.get("status") == "ok" and result.get("completed") == 5,
        f"[{label}] five steps ran, the last one a declared, approved submission",
        {k: v for k, v in result.items() if k != "observation"},
    )
    expect(
        POSTS == [{"name": "Ada", "email": "ada@example.com", "plan": "Pro", "agree": "on"}],
        f"[{label}] the site received exactly that form",
        POSTS,
    )
    expect(
        "Thanks for signing up" in result.get("observation", {}).get("text", ""),
        f"[{label}] and observe read the page it landed on",
        result.get("observation"),
    )
    rows = [r for r in _audit(ctx) if (r.get("batch") or {}).get("id") == result["batch"]]
    indexed = sorted({(r["tool"], r["batch"]["index"]) for r in rows if r["tool"] != "read_page"})
    expect(
        indexed
        == [("click", 3), ("click", 4), ("select_option", 2), ("type_text", 0), ("type_text", 1)],
        f"[{label}] every step's audit row carries the batch and its index",
        indexed,
    )
    expect(
        "ada@example.com" not in ctx.config.audit_path.read_text(),
        f"[{label}] and no typed value reached the audit trail",
    )


async def _undeclared_send_stops_the_batch(tools, page, base: str, label: str) -> None:
    await tools["navigate"](url=base + "form", confirm=True)
    HITS.clear()
    POSTS.clear()
    result = await tools["run_steps"](
        steps=[
            {"tool": "click", "args": {"selector": "#m1"}},
            {"tool": "click", "args": {"selector": "#m2"}},
            {"tool": "click", "args": {"selector": "#sneak"}},
            {"tool": "click", "args": {"selector": "#m4"}},
            {"tool": "click", "args": {"selector": "#m5"}},
        ]
    )
    await _settle()
    expect(
        result.get("status") == "blocked_by_policy"
        and result.get("completed") == 2
        and (result.get("stopped") or {}).get("index") == 2,
        f"[{label}] an undeclared submission in step 3 stops the batch there",
        result,
    )
    expect(POSTS == [], f"[{label}] the form never reached the site", POSTS)
    expect(sorted(HITS) == ["1", "2"], f"[{label}] steps 4 and 5 never ran", HITS)
    expect(page.url.endswith("/form"), f"[{label}] and the tab stayed", page.url)


async def _unapproved_step_stops_the_batch(tools, base: str, alt: str, label: str) -> None:
    await tools["navigate"](url=base + "form", confirm=True)
    HITS.clear()
    result = await tools["run_steps"](
        steps=[
            {"tool": "click", "args": {"selector": "#m1"}},
            {"tool": "navigate", "args": {"url": alt + "elsewhere"}},
            {"tool": "click", "args": {"selector": "#m3"}},
        ]
    )
    await _settle()
    expect(
        result.get("status") == "needs_approval"
        and (result.get("stopped") or {}).get("index") == 1
        and result.get("completed") == 1,
        f"[{label}] a step that needs an approval nobody gave stops the batch with its index",
        result,
    )
    expect(HITS == ["1"], f"[{label}] and the step after it never ran", HITS)


async def _disallowed_tool_runs_nothing(tools, base: str, label: str) -> None:
    await tools["navigate"](url=base + "form", confirm=True)
    HITS.clear()
    result = await tools["run_steps"](
        steps=[
            {"tool": "click", "args": {"selector": "#m1"}},
            {"tool": "publish", "args": {}},
        ]
    )
    await _settle()
    expect(
        result.get("status") == "error" and result.get("index") == 1,
        f"[{label}] a disallowed tool refuses the batch and names its step",
        result,
    )
    expect(HITS == [], f"[{label}] before step 1 ran", HITS)


_PLAIN_BATCH = [
    {"tool": "click", "args": {"selector": "#m1"}},
    {"tool": "type_text", "args": {"selector": "#name", "value": "Ada"}},
    {"tool": "type_text", "args": {"selector": "#email", "value": "ada@example.com"}},
    {"tool": "select_option", "args": {"selector": "#plan", "label": "Pro"}},
    {"tool": "click", "args": {"selector": "#agree"}},
]
_STOPPING_BATCH = [
    {"tool": "click", "args": {"selector": "#m1"}},
    {"tool": "click", "args": {"selector": "#m2"}},
    {"tool": "click", "args": {"selector": "#sneak"}},
    {"tool": "click", "args": {"selector": "#m4"}},
]


async def _both_ways(tools, ctx, base: str, steps: list, observe: str) -> dict[str, dict]:
    """The same batch on a fresh form, once per ``LYRA_BROWSER_STEPS_REPLY`` value."""
    out = {}
    saved = ctx.config.steps_reply
    try:
        for way in ("compact", "full"):
            ctx.config.steps_reply = way
            await tools["navigate"](url=base + "form", confirm=True)
            out[way] = await tools["run_steps"](steps=steps, observe=observe)
            await _settle()
    finally:
        ctx.config.steps_reply = saved
    return out


def _without_batch_id(reply: dict) -> dict:
    return {k: v for k, v in reply.items() if k != "batch"}


async def _compact_against_full(tools, ctx, base: str, label: str) -> None:
    """Compact drops only what repeats: the stop and the observation are the same."""
    sized = await _both_ways(tools, ctx, base, _PLAIN_BATCH, "none")
    compact, full = (len(json.dumps(sized[w], ensure_ascii=False)) for w in ("compact", "full"))
    expect(
        all(r.get("status") == "ok" and r.get("completed") == 5 for r in sized.values()),
        f"[{label}] compact and full: the same five steps ran",
        sized,
    )
    expect(
        compact * 2 <= full,
        f"[{label}] the compact reply is at most half the full one ({compact} vs {full} chars)",
        sized,
    )
    read = await _both_ways(tools, ctx, base, _PLAIN_BATCH, "text")
    expect(
        read["compact"].get("observation") == read["full"].get("observation")
        and "Sign up" in read["compact"]["observation"].get("text", ""),
        f"[{label}] and the same final observation",
        read,
    )
    stopped = await _both_ways(tools, ctx, base, _STOPPING_BATCH, "tree")
    one, other = stopped["compact"], stopped["full"]
    expect(
        one.get("status") == "blocked_by_policy" and one.get("stopped") == other.get("stopped"),
        f"[{label}] and the same stopping step, its reply whole",
        stopped,
    )
    expect(
        [s.get("status") for s in one["steps"]] == ["ok", "ok"]
        and all("reply" not in s for s in one["steps"]),
        f"[{label}] the steps before it are listed briefly",
        one["steps"],
    )
    expect(
        _without_batch_id(one)["hint"] == _without_batch_id(other)["hint"],
        f"[{label}] with the same hint",
        (one.get("hint"), other.get("hint")),
    )


async def run_mode(base: str, alt: str, *, headless: bool) -> None:
    mode = "headless" if headless else "headful"
    for backend in ("default", "cdp"):
        tmp = tempfile.TemporaryDirectory(prefix=f"lyra-steps-{mode}-", ignore_cleanup_errors=True)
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
                await _fill_and_send(tools, ctx, base, label)
                await _unapproved_step_stops_the_batch(tools, base, alt, label)
                await _disallowed_tool_runs_nothing(tools, base, label)
                await _compact_against_full(tools, ctx, base, label)
            await _undeclared_send_stops_the_batch(tools, page, base, label)
        finally:
            await ctx.session.stop()
            tmp.cleanup()


async def async_main(headless_only: bool, headful_only: bool) -> None:
    servers = []
    for _ in range(2):
        server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
    base, alt = (f"http://127.0.0.1:{s.server_address[1]}/" for s in servers)
    try:
        if not headful_only:
            await run_mode(base, alt, headless=True)
        if not headless_only:
            await run_mode(base, alt, headless=False)
    finally:
        for server in servers:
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
