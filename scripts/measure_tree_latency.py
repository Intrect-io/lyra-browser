#!/usr/bin/env python3
"""How long a tree read takes: ``read_page(mode="tree")`` on both drivers, same pages.

    python scripts/measure_tree_latency.py                  # a table
    python scripts/measure_tree_latency.py --json out.json  # the record

The record lives in ``docs/measurements/tree-latency``.

A model sees a page mostly as its tree, so the time a tree read takes is paid on almost
every turn. This serves loopback pages of repeated cards (a heading, a line of text, a
link, a button and a labelled field each, under a bar of 50 links) at three sizes, opens
one headless browser per driver (``native`` and ``playwright``) through lyra's own tools,
and reads each page's whole tree (``max_chars`` large enough for all of it):

- one untimed warm-up read per page and driver, then ``--reads`` timed ones;
- the drivers take turns within each repeat, the one that goes first alternating, so a
  busy host slows both alike and the ratio between them stays meaningful;
- every read of a page must return the same text: its sha256 is recorded, so a later
  measurement can show that the tree a model reads did not change.

It records, per page and driver, the elements and characters of the tree, the median and
minimum seconds, and the text's sha256. Nothing outside a temporary data dir is touched,
no model runs and nothing leaves loopback. It is always headless; ``--headless-only`` is
accepted so the gate runner can pass it.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
DRIVERS = ("native", "playwright")
NAV_LINKS = 50
DEFAULT_CARDS = (100, 500, 1500)
# Every byte of the tree: a read is timed whole, never a window of it.
ALL = 10**8


def card_page(cards: int) -> str:
    """A page of ``cards`` cards under a bar of ``NAV_LINKS`` links.

    Each card gives the tree four lines (heading, link, button, field), so the tree has
    ``NAV_LINKS + 4 * cards`` elements. The link texts repeat on purpose: real listings
    are full of identical "Read more" links, which only a ref tells apart.
    """
    nav = "".join(f'<a href="/n/{j}">Section {j}</a> ' for j in range(NAV_LINKS))
    body = "".join(
        f'<div class="card"><h3>Item {i}</h3><p>Some text about item {i}.</p>'
        f'<a href="/go/{i}">Read more</a> <button type="button">Add {i}</button> '
        f'<input aria-label="Quantity {i}" value="1"></div>'
        for i in range(cards)
    )
    return (
        "<!doctype html><html><head><meta charset=utf-8><title>cards</title>"
        "<style>.card{border:1px solid #ccc;margin:4px;padding:4px}</style></head>"
        f"<body><nav>{nav}</nav><main>{body}</main></body></html>"
    )


def expected_elements(cards: int) -> int:
    return NAV_LINKS + 4 * cards


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        path = self.path.split("?", 1)[0].strip("/")
        if not path.isdigit():
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = card_page(int(path)).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


def serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/"


def summarize(seconds: list[float], texts: list[str]) -> dict[str, Any]:
    """One driver's result on one page; refuses reads that disagree on the text."""
    if not seconds or len(seconds) != len(texts):
        raise ValueError("one text per timed read")
    if len(set(texts)) != 1:
        raise AssertionError(f"the tree text changed between reads ({len(set(texts))} versions)")
    text = texts[0]
    return {
        "elements": text.count("\n"),
        "chars": len(text),
        "median_s": round(statistics.median(seconds), 4),
        "min_s": round(min(seconds), 4),
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def record(
    pages: list[dict[str, Any]],
    *,
    reads: int,
    commit: str,
    chrome_version: str,
    browsers: dict[str, str],
    date: str | None = None,
) -> dict[str, Any]:
    return {
        "date": date or datetime.now(UTC).strftime("%Y-%m-%d"),
        "lyra_commit": commit,
        "chrome_version": chrome_version,
        "browsers": browsers,
        "reads": reads,
        "headless": True,
        "pages": pages,
    }


def to_json(data: dict[str, Any]) -> str:
    return (json.dumps(data, indent=2) + "\n").replace(str(Path.home()), "~")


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


def _chrome_version() -> str:
    for name in ("google-chrome", "google-chrome-stable", "chromium"):
        path = shutil.which(name)
        if path:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
            return out.stdout.strip() or "unknown"
    return "unknown"


async def _tools(data_dir: Path, driver: str) -> tuple[Any, dict[str, Any]]:
    sys.path.insert(0, str(REPO / "scripts"))
    from verify_browser_e2e import build_tools

    return await build_tools(data_dir, headless=True, driver=driver)


async def _read(tools: dict[str, Any]) -> tuple[float, str]:
    started = time.perf_counter()
    reply = await tools["read_page"](mode="tree", max_chars=ALL)
    took = time.perf_counter() - started
    if reply.get("status", "ok") != "ok" or reply.get("mode") != "tree":
        raise AssertionError(f"read_page did not answer a tree: {reply}")
    if reply.get("truncated"):
        raise AssertionError("the tree was cut: raise ALL")
    return took, reply["text"]


async def measure(
    cards_list: tuple[int, ...], reads: int
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    server, base = serve()
    homes = {d: tempfile.TemporaryDirectory(prefix=f"lyra-tree-{d}-") for d in DRIVERS}
    opened: dict[str, dict[str, Any]] = {}
    try:
        for driver in DRIVERS:
            _ctx, tools = await _tools(Path(homes[driver].name), driver)
            reply = await tools["open_browser"]()
            if reply.get("status") != "ok" or reply.get("driver") != driver:
                raise AssertionError(f"{driver}: the browser did not open on it: {reply}")
            opened[driver] = {"tools": tools, "browser": reply.get("browser", "")}
        pages = []
        for cards in cards_list:
            url = f"{base}{cards}"
            seconds: dict[str, list[float]] = {d: [] for d in DRIVERS}
            texts: dict[str, list[str]] = {d: [] for d in DRIVERS}
            for driver in DRIVERS:
                tools = opened[driver]["tools"]
                went = await tools["navigate"](url=url, reason="tree latency", confirm=True)
                if went.get("status") != "ok":
                    raise AssertionError(f"{driver}: navigate {url}: {went}")
                _took, warm = await _read(tools)  # warm-up, untimed
                texts[driver].append(warm)
            for repeat in range(reads):
                order = DRIVERS if repeat % 2 == 0 else tuple(reversed(DRIVERS))
                for driver in order:
                    took, text = await _read(opened[driver]["tools"])
                    seconds[driver].append(took)
                    texts[driver].append(text)
            result = {d: summarize(seconds[d], texts[d][1:]) for d in DRIVERS}
            for driver in DRIVERS:
                if texts[driver][0] != texts[driver][1]:
                    raise AssertionError(f"{driver}: the warm-up read differs from the timed ones")
            pages.append({"cards": cards, "drivers": result})
            native, pw = result["native"], result["playwright"]
            print(
                f"cards={cards:>5} elements={native['elements']:>5} "
                f"native {native['median_s']:.3f}s (min {native['min_s']:.3f}) "
                f"playwright {pw['median_s']:.3f}s (min {pw['min_s']:.3f}) "
                f"ratio {native['median_s'] / pw['median_s']:.2f}",
                flush=True,
            )
        return pages, {d: opened[d]["browser"] for d in DRIVERS}
    finally:
        for driver in opened:
            try:
                await opened[driver]["tools"]["close_browser"]()
            except Exception as err:  # noqa: BLE001 (closing is best effort)
                print(f"{driver}: close_browser: {err}", file=sys.stderr)
        server.shutdown()
        for home in homes.values():
            home.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--json", type=Path, default=None, help="write the record here")
    parser.add_argument("--reads", type=int, default=7, help="timed reads per page and driver")
    parser.add_argument(
        "--cards",
        default=",".join(str(c) for c in DEFAULT_CARDS),
        help="page sizes in cards, comma-separated (each card is four tree elements)",
    )
    parser.add_argument("--commit", default=None, help="the commit to record (default: HEAD)")
    parser.add_argument("--headless-only", action="store_true", help="accepted; always headless")
    args = parser.parse_args(argv)
    if args.reads < 1:
        parser.error("--reads must be at least 1")
    cards_list = tuple(int(c) for c in args.cards.split(",") if c.strip())
    sys.path.insert(0, str(REPO / "src"))
    pages, browsers = asyncio.run(measure(cards_list, args.reads))
    data = record(
        pages,
        reads=args.reads,
        commit=args.commit or _commit(),
        chrome_version=_chrome_version(),
        browsers=browsers,
    )
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(to_json(data), encoding="utf-8")
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
