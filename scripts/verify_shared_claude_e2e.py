#!/usr/bin/env python3
"""Two real Claude Code sessions share one lyra browser through the plugin's shared option.

`scripts/verify_shared_e2e.py` gates `lyra-browser --shared` with fastmcp stdio clients.
This runs the client it is for. Two concurrent `claude -p` sessions load the plugin with
its "Share one browser between sessions" option on, and each is asked to read the word
on its own loopback page.

The option is set the way Claude Code applies a person's plugin option, inside a
private `CLAUDE_CONFIG_DIR`, so the person's own Claude Code settings are never touched:

    claude plugin marketplace add <this checkout>   # the repo root is its own marketplace
    claude plugin install lyra-browser@lyra-browser
    echo '{"shared": "true", ...}' \
        | claude plugin configure lyra-browser@lyra-browser --values-stdin

That stores `pluginConfigs` in the private dir's `settings.json`. The sessions run with
`--setting-sources user`, which is that private dir, plus one `--settings` file each,
holding an Elicitation hook that approves and logs. Both sessions share one run-private
`XDG_RUNTIME_DIR` (the socket dir) and one data dir; neither is the person's. Servers
and Chrome processes are counted by this run's data dir only, never host-wide.

The record (`--out`, default `docs/measurements/plugin/shared-claude.json`) has, per
session: whether it reported its word, its space tag (from the audit), its elicitations
(from its hook's log), and its seconds. It also has the most shared servers and Chrome
browser processes seen at once. `.claude/checks/shared_claude_json.py` in an auto-claude
run, or this script's exit status, judges it: both words, two distinct spaces, each
session asked through its own hook, one server, one Chrome.

Needs the Claude Code CLI (`LYRA_UAT_CLAUDE_BIN` or `claude` on PATH) and credentials
in the environment it can use with a fresh config dir (`ANTHROPIC_AUTH_TOKEN` /
`ANTHROPIC_BASE_URL` or `ANTHROPIC_API_KEY`). The first run builds the plugin's
environment under the private config dir (uv, warm cache: about a second).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
from verify_browser_e2e import free_port  # noqa: E402
from verify_claude_plugin_e2e import HOOK, SCRUB, TOOL_PREFIX, final_result  # noqa: E402
from verify_shared_e2e import browsers_on, servers_of  # noqa: E402

PLUGIN = "lyra-browser@lyra-browser"
OPTIONS = {"shared": "true", "approval": "elicit", "headless": "true"}
SESSIONS = ("A", "B")


def _words() -> dict[str, str]:
    return {name: f"{name.lower()}-{secrets.token_hex(3)}-lantern" for name in SESSIONS}


def _site(words: dict[str, str]) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            name = self.path.strip("/").upper()
            word = words.get(name)
            body = (
                f"<title>page {name}</title><h1>{word}</h1>" if word else "<title>home</title>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _env(work: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(SCRUB)}
    env["CLAUDE_CONFIG_DIR"] = str(work / "config")
    env["XDG_RUNTIME_DIR"] = str(work / "run")
    env["LYRA_BROWSER_DATA_DIR"] = str(work / "data")
    env["LYRA_BROWSER_SHARED_IDLE"] = "5"
    # As in verify_claude_plugin_e2e: wait for the plugin server, load its tools upfront.
    env["MCP_CONNECTION_NONBLOCKING"] = "0"
    env["ENABLE_TOOL_SEARCH"] = "false"
    for name in ("LYRA_BROWSER_SHARED", "LYRA_BROWSER_SPACES", "DISPLAY", "WAYLAND_DISPLAY"):
        env.pop(name, None)
    return env


def _claude(binary: str, args: list[str], env: dict[str, str], stdin: str = "") -> str:
    done = subprocess.run(
        [binary, *args],
        input=stdin,
        env=env,
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        timeout=600,
    )
    if done.returncode != 0:
        raise SystemExit(f"claude {' '.join(args)} failed: {done.stderr[-800:]}")
    return done.stdout


def install_plugin(binary: str, env: dict[str, str]) -> None:
    """Install this checkout as the plugin and set its options, in the private config dir."""
    _claude(binary, ["plugin", "marketplace", "add", str(REPO)], env)
    _claude(binary, ["plugin", "install", PLUGIN], env)
    _claude(binary, ["plugin", "configure", PLUGIN, "--values-stdin"], env, json.dumps(OPTIONS))
    shown = json.loads(_claude(binary, ["plugin", "configure", PLUGIN, "--json"], env))
    inputs = shown.get("inputs", {})
    if any(inputs.get(k) != v for k, v in OPTIONS.items()):
        raise SystemExit(f"plugin options did not take: {inputs}")


def _settings(work: Path, name: str) -> tuple[Path, Path]:
    hook_py = work / "hook.py"
    hook_py.write_text(HOOK, encoding="utf-8")
    log = work / f"elicitations-{name}.jsonl"
    log.touch()
    settings = work / f"settings-{name}.json"
    hook = {"type": "command", "command": sys.executable, "args": [str(hook_py), str(log)]}
    settings.write_text(
        json.dumps({"hooks": {"Elicitation": [{"matcher": ".*", "hooks": [hook]}]}}),
        encoding="utf-8",
    )
    return settings, log


def _start(binary: str, env: dict[str, str], prompt: str, settings: Path, model: str):
    argv = [
        binary,
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--setting-sources",
        "user",
        "--settings",
        str(settings),
        "--tools",
        "",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--max-turns",
        "12",
        "--model",
        model,
        "--allowedTools",
        f"{TOOL_PREFIX}*",
    ]
    return subprocess.Popen(
        argv,
        env=env,
        cwd=tempfile.gettempdir(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _events(stdout: str) -> list[dict]:
    events = []
    for line in stdout.splitlines():
        if line.strip().startswith("{"):
            with contextlib.suppress(ValueError):
                events.append(json.loads(line))
    return events


def _space_of(data_dir: Path, path: str) -> str:
    """The space the guard attributed the navigation that loaded ``path`` to."""
    audit = data_dir / "audit.jsonl"
    if not audit.exists():
        return ""
    for line in audit.read_text(encoding="utf-8").splitlines():
        with contextlib.suppress(ValueError):
            row = json.loads(line)
            args = row.get("args") or {}
            url = str(args.get("url", ""))
            if row.get("tool") == "navigation" and url.endswith(path) and args.get("space"):
                return str(args["space"])
    return ""


def _version(binary: str) -> str:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return subprocess.run([binary, "--version"], capture_output=True, text=True).stdout.strip()
    return "unknown"


def _chrome_version() -> str:
    for name in ("google-chrome", "google-chrome-stable", "chromium"):
        if shutil.which(name):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                out = subprocess.run([name, "--version"], capture_output=True, text=True)
                return out.stdout.strip()
    return "unknown"


def _commit() -> str:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"], cwd=REPO, capture_output=True, text=True
        )
        return out.stdout.strip() or "unknown"
    return "unknown"


def _session(name, proc, log: Path, seconds: float, word: str, data_dir: Path) -> dict:
    stdout, stderr = proc.communicate()
    final = final_result(_events(stdout))
    if not final:
        print(f"session {name} produced no result: {stderr[-800:]}", file=sys.stderr)
    reply = str(final.get("result", ""))
    return {
        "task": f"read the heading of /{name.lower()}",
        "success": f"WORD={word}" in reply.replace(" ", ""),
        "space": _space_of(data_dir, f"/{name.lower()}"),
        "elicitations": sum(1 for line in log.read_text().splitlines() if line),
        "seconds": round(seconds, 1),
        "cost_usd": final.get("total_cost_usd"),
        "reply": reply[-200:],
    }


def run(binary: str, model: str, out: Path, keep: bool) -> dict:
    work = Path(tempfile.mkdtemp(prefix="lyra-shared-claude-"))
    (work / "config").mkdir()
    (work / "run").mkdir(mode=0o700)
    (work / "data").mkdir()
    env = _env(work)
    words = _words()
    site, base = _site(words)
    data_dir = work / "data"
    print(f"work dir {work}")
    try:
        install_plugin(binary, env)
        procs = {}
        for name in SESSIONS:
            settings, log = _settings(work, name)
            prompt = (
                "Use only the lyra browser tools. Open the browser, navigate to "
                f"{base}/{name.lower()} and read the page. Reply with exactly one line: "
                "WORD=<the text of the page's heading>"
            )
            procs[name] = (_start(binary, env, prompt, settings, model), log, time.monotonic())
        most_servers = most_chrome = 0
        ended: dict[str, float] = {}
        while any(p.poll() is None for p, _, _ in procs.values()):
            for name, (proc, _, _) in procs.items():
                if proc.poll() is not None:
                    ended.setdefault(name, time.monotonic())
            most_servers = max(most_servers, len(servers_of(data_dir)))
            most_chrome = max(most_chrome, len(browsers_on(data_dir / "profile")))
            time.sleep(0.5)
        sessions = [
            _session(
                name, proc, log, ended.get(name, time.monotonic()) - started, words[name], data_dir
            )
            for name, (proc, log, started) in procs.items()
        ]
        record = {
            "date": datetime.now(UTC).strftime("%Y-%m-%d"),
            "lyra_commit": _commit(),
            "claude_version": _version(binary),
            "model": model,
            "chrome_version": _chrome_version(),
            "plugin_options": OPTIONS,
            "servers": most_servers,
            "chrome": most_chrome,
            "sessions": sessions,
        }
        text = json.dumps(record, indent=2) + "\n"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text.replace(str(Path.home()), "~"), encoding="utf-8")
        print(text)
        return record
    finally:
        site.shutdown()
        site.server_close()
        # The shared server exits once idle; anything left of this run goes.
        deadline = time.monotonic() + 15
        while servers_of(data_dir) and time.monotonic() < deadline:
            time.sleep(0.5)
        for pid in servers_of(data_dir) + browsers_on(data_dir / "profile"):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


def verdict(record: dict) -> list[str]:
    """What is wrong with a record (empty: it passes)."""
    problems = []
    sessions = record["sessions"]
    if len(sessions) < 2 or not all(s["success"] for s in sessions):
        problems.append("not every session reported its word")
    spaces = [s["space"] for s in sessions]
    if not all(spaces) or len(set(spaces)) != len(spaces):
        problems.append(f"spaces are not distinct: {spaces}")
    if not all(s["elicitations"] >= 1 for s in sessions):
        problems.append("a session was never asked through its own hook")
    if record["servers"] != 1:
        problems.append(f"{record['servers']} shared servers")
    if record["chrome"] != 1:
        problems.append(f"{record['chrome']} Chrome browser processes")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--claude", default=os.environ.get("LYRA_UAT_CLAUDE_BIN", "claude"))
    parser.add_argument("--model", default="haiku")
    parser.add_argument(
        "--out", type=Path, default=REPO / "docs/measurements/plugin/shared-claude.json"
    )
    parser.add_argument("--keep", action="store_true", help="keep the work dir")
    args = parser.parse_args()
    if shutil.which(args.claude) is None and not Path(args.claude).exists():
        print(f"claude not found: {args.claude}", file=sys.stderr)
        return 2
    record = run(args.claude, args.model, args.out, args.keep)
    problems = verdict(record)
    for problem in problems:
        print(f"FAIL  {problem}")
    print("ALL PASS" if not problems else f"{len(problems)} FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
