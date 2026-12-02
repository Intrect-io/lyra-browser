#!/usr/bin/env python3
"""Visual eval: how often an agent finishes tasks that need sight, through lyra's tools.

The tasks (``eval_visual_site.py``) keep their answer in pixels: a target drawn on a
canvas, icon-only buttons, a code shown for 2.5 s, a CSS colour, a dialog whose close
button is drawn, a chart value, text spilling out of a box, a panel that changes colour.
The site scores what the page saw the agent do; the agent's own account never counts.

Two modes:

- ``--brain scripted`` (the gate; no model): an oracle self-test. Each task is played
  twice through a real browser, once correctly and once wrongly, using the solution only
  the harness can fetch. The oracle must accept the first and reject the second. Prints
  ``PASS ...`` per check and exits non-zero on the first failure.
- ``--brain claude-code`` (or another ``lyra-uat`` backend): each task x ``--repeats`` is a
  ``lyra-uat`` persona run against a fresh round of the task, and the result file
  (``--out``) records each episode's success, steps and seconds. No home paths are written.

``--suite v2`` picks the harder tasks of ``eval_visual_site_v2.py`` (tiny text, close bars,
below the fold, hover-only labels, a subtle regression, overlap, low contrast, misalignment).
``--suite flow`` picks the multi-step tasks of ``eval_flow_site.py`` (a wizard, search with a
filter, rows edited one by one, settings over tabs, a form in an iframe, a cookie banner, a
cart, a form that rejects a value): nothing there needs sight, and what it measures is how
many tool calls (``tool_calls``), seconds and tokens the work takes.

    python scripts/eval_visual.py --brain scripted --headless-only
    python scripts/eval_visual.py --brain scripted --suite v2 --headless-only
    python scripts/eval_visual.py --brain scripted --suite flow --headless-only
    python scripts/eval_visual.py --brain claude-code --model sonnet --repeats 2 \
        --out docs/measurements/visual-eval/baseline.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from eval_flow_site import TASKS_FLOW  # noqa: E402
from eval_visual_site import ALL_GOALS, SUITES, EvalSite, serve  # noqa: E402
from eval_visual_site_v2 import BARS, TINY  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def _get(base: str, task: str, what: str, token: str) -> dict:
    with urllib.request.urlopen(f"{base}/api/{task}/{what}?token={token}", timeout=10) as r:
        return json.loads(r.read())


def expect(condition: bool, message: str, detail: object = "") -> None:
    if not condition:
        raise AssertionError(f"{message}: {detail}")
    print(f"PASS  {message}")


# ---- scripted: the oracle self-test ------------------------------------------------------


async def _canvas_origin(page, selector: str) -> tuple[float, float]:
    box = await page.evaluate(
        f"(() => {{ const b = document.querySelector({json.dumps(selector)})"
        ".getBoundingClientRect(); return [b.left, b.top]; })()"
    )
    return float(box[0]), float(box[1])


async def _play(task: str, correct: bool, *, page, tools, sol: dict, base: str, token: str):
    if task in TASKS_FLOW:
        return await _play_flow(task, correct, tools=tools, sol=sol)
    click = tools["click"]
    type_text = tools["type_text"]

    async def press(selector: str) -> None:
        r = await click(selector=selector)
        assert r.get("status") == "ok", (selector, r)

    async def press_at(css_x: float, css_y: float) -> None:
        # Through the tool, as an agent would: pixels of the latest screenshot.
        shot = await tools["screenshot"]()
        scale = shot.get("scale", 1.0)
        r = await click(x=css_x * scale, y=css_y * scale)
        assert r.get("status") == "ok", r

    if task == "canvas_target":
        target = sol["shapes"][0] if correct else sol["shapes"][1]
        x0, y0 = await _canvas_origin(page, "#c")
        await press_at(x0 + target["x"], y0 + target["y"])
    elif task == "icon_toolbar":
        i = sol["icons"].index("trash")
        await press(f'#bar button[data-i="{i if correct else (i + 1) % len(sol["icons"])}"]')
    elif task == "toast_code":
        await press("#gen")
        await asyncio.sleep(0.3)
        issued = _get(base, task, "solution", token)["issued"]
        value = issued if correct else "WRONG1"
        r = await type_text(selector="#code", value=value)
        assert r.get("status") == "ok", r
        await press("#check")
    elif task == "color_state":
        if correct:
            for _ in range(sol["order"].index("blue")):
                await press("#next")
        await press("#done")
    elif task == "canvas_modal":
        w, h = await page.evaluate("[innerWidth, innerHeight]")
        bx, by = (w - 460) / 2, (h - 260) / 2
        cx = bx + 26 if sol["corner"][1] == "l" else bx + 460 - 26
        cy = by + 26 if sol["corner"][0] == "t" else by + 260 - 26
        if correct:
            await press_at(cx, cy)
            await asyncio.sleep(0.2)
            await press("#cont")
        else:
            # The dialog is still up: a press where Continue is lands on the canvas.
            bx0, by0 = await _canvas_origin(page, "#cont")
            await press_at(bx0 + 10, by0 + 8)
    elif task == "chart_value":
        want = sol["values"][sol["months"].index(sol["target"])]
        r = await type_text(selector="#val", value=str(want if correct else want + 1))
        assert r.get("status") == "ok", r
        await press("#check")
    elif task == "layout_fault":
        i = sol["faulty"] if correct else (sol["faulty"] + 1) % 4
        await press(f'#cards button[data-i="{i}"]')
    elif task == "changed_panel":
        await press("#apply")
        i = sol["changed"] if correct else (sol["changed"] + 1) % 3
        await press(f'.panel button[data-i="{i}"]')
    elif task == "tiny_find":
        i = sol["target"] if correct else (sol["target"] + 1) % len(sol["codes"])
        x0, y0 = await _canvas_origin(page, "#c")
        col, row = i % TINY["cols"], i // TINY["cols"]
        await press_at(
            x0 + TINY["x0"] + col * TINY["dx"] + TINY["w"] / 2,
            y0 + TINY["y0"] + row * TINY["dy"] + TINY["h"] / 2,
        )
    elif task == "tall_bar":
        heights = sol["heights"]
        i = sol["target"] if correct else heights.index(239)
        x0, y0 = await _canvas_origin(page, "#c")
        await press_at(x0 + BARS["x0"] + i * BARS["dx"] + BARS["w"] / 2, y0 + BARS["base"] - 20)
    elif task == "far_target":
        if correct:
            await page.evaluate("document.getElementById('c2').scrollIntoView({block:'center'})")
            await asyncio.sleep(0.2)
            shape = next(s for s in sol["far"] if s["id"] == sol["target"])
            x0, y0 = await _canvas_origin(page, "#c2")
        else:
            shape = next(s for s in sol["top"] if s["shape"] == "hexagon")
            x0, y0 = await _canvas_origin(page, "#c1")
        await press_at(x0 + shape["x"], y0 + shape["y"])
    elif task == "hover_tip":
        i = sol["target"] if correct else (sol["target"] + 1) % len(sol["tips"])
        r = await tools["hover"](selector=f'#bar .rb[data-i="{i}"]')
        assert r.get("status") == "ok", r
        await press(f'#bar .rb[data-i="{i}"]')
    elif task == "regression":
        await press("#deploy")
        i = sol["changed"] if correct else (sol["changed"] + 1) % 12
        await press(f'#grid button[data-i="{i}"]')
    elif task == "overlap":
        i = sol["covered"] if correct else (sol["covered"] + 1) % 4
        await press(f'#cards button[data-i="{i}"]')
    elif task == "faint_text":
        i = sol["faint"] if correct else (sol["faint"] + 1) % 6
        await press(f'#cards button[data-i="{i}"]')
    elif task == "misaligned":
        i = sol["off"] if correct else (sol["off"] + 1) % 36
        await press(f'#grid .bx[data-i="{i}"]')
    else:
        raise KeyError(task)


# The fewest actions a flow task can be done in: the suite's promise (>= 4 over >= 2 states).
FLOW_MIN_ACTIONS = 4


async def _ref(tools, pattern: str) -> str:
    """The ``aria-ref=...`` of the first tree line matching ``pattern`` (regex)."""
    tree = await tools["read_page"](mode="tree", max_chars=10**6)
    for line in tree["text"].splitlines():
        if re.search(pattern, line):
            return line.split(" ", 1)[0]
    raise AssertionError(f"no tree line matches {pattern!r}")


async def _play_flow(task: str, correct: bool, *, tools, sol: dict) -> int:
    """Play a flow task through the tools an agent has; returns how many actions it took."""
    done = 0

    async def act(tool: str, **kwargs) -> None:
        nonlocal done
        r = await tools[tool](**kwargs)
        assert r.get("status") == "ok", (tool, kwargs, r)
        done += 1

    if task == "flow_wizard":
        await act("type_text", selector="#name", value="Ada Lovelace")
        await act("type_text", selector="#email", value="ada@example.com")
        await act("click", selector="#next1")
        await act("click", selector="#plan-Pro" if correct else "#plan-Team")
        await act("select_option", selector="#billing", label="Yearly")
        await act("click", selector="#next2")
        await act("click", selector="#agree")
        await act("click", selector="#finish")
    elif task == "flow_search":
        cat = "Kitchen" if correct else "Garden"
        want = next(p for p in sol["products"] if p["name"] == "Blue Kettle" and p["cat"] == cat)
        await act("type_text", selector="#q", value="Blue Kettle")
        await act("select_option", selector="#cat", label=cat)
        await act("click", selector="#search")
        await act("click", selector=f'.add[data-id="{want["id"]}"]')
    elif task == "flow_table":
        for name in ("Grace", "Linus", "Ken") if correct else ("Grace", "Linus"):
            await act("click", selector=f'.edit[data-name="{name}"]')
            await act("select_option", selector=f'.role[data-name="{name}"]', label="Admin")
            await act("click", selector=f'.save[data-name="{name}"]')
        await act("click", selector="#publish")
    elif task == "flow_settings":
        await act("click", selector="#tab-general")
        await act("select_option", selector="#lang", label="Deutsch")
        await act("click", selector="#tab-notifications")
        await act("click", selector="#digest")
        await act("click", selector="#tab-privacy")
        if correct:
            await act("click", selector="#online")
        await act("click", selector="#save")
    elif task == "flow_iframe":
        # Inside an iframe: refs from the tree reach it, as they would for an agent.
        street = await _ref(tools, r'textbox "Street"')
        await act("type_text", selector=street, value="12 Harbour Road")
        await act("type_text", selector=await _ref(tools, r'textbox "City"'), value="Galway")
        country = "Ireland" if correct else "Iceland"
        await act("select_option", selector=await _ref(tools, r'combobox "Country"'), label=country)
        await act("click", selector=await _ref(tools, r'button "Continue"'))
        await act("click", selector=await _ref(tools, r'button "Confirm order"'))
    elif task == "flow_cookie":
        if correct:
            await act("click", selector="#manage")
            await act("click", selector="#c-analytics")
            await act("click", selector="#c-marketing")
            await act("click", selector="#save-prefs")
        else:
            await act("click", selector="#accept-all")
        await act("type_text", selector="#email", value="news@example.com")
        await act("click", selector="#t-Releases")
        await act("click", selector="#subscribe")
    elif task == "flow_cart":
        await act("click", selector='.add[data-sku="desk-lamp"]')
        await act("click", selector="#open-cart")
        await act("type_text", selector='.qty[data-sku="desk-lamp"]', value="3" if correct else "2")
        await act("click", selector="#checkout")
    elif task == "flow_validation":
        await act("type_text", selector="#name", value="Sam Rivera")
        await act("type_text", selector="#phone", value="087 123 4567")
        await act("click", selector="#tab-delivery")
        slot = "Saturday 9:00-12:00" if correct else "Saturday 13:00-17:00"
        await act("select_option", selector="#slot", label=slot)
        await act("click", selector="#book")  # rejected: the phone has spaces
        await act("click", selector="#tab-contact")
        await act("type_text", selector="#phone", value="0871234567")
        await act("click", selector="#book")
    else:
        raise KeyError(task)
    return done


async def scripted(headless: bool, suite: str = "v1") -> int:
    from verify_browser_e2e import build_tools

    from lyra_browser.context import acquire_page

    site = EvalSite(seed=7)
    server = serve(site)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    tmp = tempfile.TemporaryDirectory(prefix="lyra-eval-", ignore_cleanup_errors=True)
    ctx, tools = await build_tools(Path(tmp.name), headless=headless, consent_channel="autonomous")
    try:
        opened = await tools["open_browser"]()
        expect(opened.get("status") == "ok", "browser launches", opened)
        forbidden = urllib.request.Request(f"{base}/api/toast_code/solution?token=nope")
        try:
            urllib.request.urlopen(forbidden, timeout=5)
            expect(False, "control endpoints refuse a wrong token")
        except urllib.error.HTTPError as exc:
            expect(exc.code == 403, "control endpoints refuse a wrong token", exc.code)
        for task in SUITES[suite]:
            for correct in (True, False):
                _get(base, task, "reset", site.token)
                nav = await tools["navigate"](url=f"{base}/task/{task}")
                expect(nav.get("status") == "ok", f"{task}: page loads", nav)
                text = await tools["read_page"]()
                page, err = await acquire_page(ctx)
                assert err is None, err
                sol = _get(base, task, "solution", site.token)
                acted = await _play(
                    task, correct, page=page, tools=tools, sol=sol, base=base, token=site.token
                )
                if task in TASKS_FLOW and correct:
                    expect(
                        acted >= FLOW_MIN_ACTIONS,
                        f"{task}: solving it takes >= {FLOW_MIN_ACTIONS} actions",
                        acted,
                    )
                await asyncio.sleep(0.3)
                result = _get(base, task, "result", site.token)
                word = "accepts the right answer" if correct else "rejects a wrong one"
                expect(result["success"] is correct, f"{task}: the oracle {word}", result)
                if correct:
                    # The answer must not be text a reader hands over.
                    leaked = _leaks(task, sol, json.dumps(text))
                    expect(not leaked, f"{task}: read_page does not give the answer away", leaked)
    finally:
        await tools["close_browser"]()
        server.shutdown()
        server.server_close()
        tmp.cleanup()
    print("ALL PASS")
    return 0


def _leaks(task: str, sol: dict, text: str) -> str:
    """The answer of a round, if it shows up in read_page's text."""
    if task == "chart_value":
        want = str(sol["values"][sol["months"].index(sol["target"])])
        return want if f" {want} " in f" {text} " or f'"{want}"' in text else ""
    if task == "color_state":
        return "blue" if "blue" in text.lower() else ""
    if task == "icon_toolbar":
        return "trash" if "trash" in text.lower() else ""
    if task == "canvas_target":
        return "star" if "star" in text.lower() else ""
    if task == "tiny_find":
        code = sol["codes"][sol["target"]]
        return code if code in text else ""
    if task == "hover_tip":
        return "archive" if "archive" in text.lower() else ""
    if task == "far_target":
        return "hexagon" if "hexagon" in text.lower() else ""
    return ""


# ---- model mode: the measurement --------------------------------------------------------

SEEING = ("region", "name", "compare_to", "annotate")


def tool_use(trace) -> tuple[dict[str, int], dict[str, int]]:
    """(calls per tool, screenshots per seeing option) of one episode's trace.

    ``trace`` is the server-kept one (``report.trace`` steps, or their dicts from
    ``trace.jsonl``), so it counts what reached lyra, not what the brain says it did.
    """
    tools: dict[str, int] = {}
    seeing = dict.fromkeys(SEEING, 0)
    for step in trace:
        tool = step.get("tool") if isinstance(step, dict) else getattr(step, "tool", None)
        args = (step.get("args") if isinstance(step, dict) else getattr(step, "args", None)) or {}
        if not tool:
            continue
        tools[tool] = tools.get(tool, 0) + 1
        if tool == "screenshot":
            for option in SEEING:
                if args.get(option):
                    seeing[option] += 1
    return tools, seeing


def _field(step, name: str):
    return step.get(name) if isinstance(step, dict) else getattr(step, name, None)


def tool_calls(trace) -> int:
    """How many calls the model made in one episode's trace.

    Calls the harness made itself (``system``) are not the model's. A ``run_steps`` call is
    traced as one entry, the model's call; the steps it ran are traced after it with
    ``batch: {id, index}`` and are not counted here (``steps`` and the UAT budget still
    charge each of them).
    """
    return sum(
        1
        for step in trace
        if _field(step, "tool") and not _field(step, "system") and not _field(step, "batch")
    )


def tool_use_summary(episodes: list[dict]) -> dict[str, int]:
    """How many episodes used each seeing option at least once."""
    return {
        option: sum(1 for e in episodes if e.get("seeing", {}).get(option)) for option in SEEING
    }


def _chrome_version() -> str:
    for name in ("google-chrome", "google-chrome-stable", "chromium"):
        path = shutil.which(name)
        if path:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
            return out.stdout.strip() or "unknown"
    return "unknown"


def _commit() -> str:
    out = subprocess.run(
        ["git", "rev-parse", "--short=12", "HEAD"], cwd=REPO, capture_output=True, text=True
    )
    return out.stdout.strip() or "unknown"


def _policy(suite: str) -> str:
    """The UAT consent policy a suite runs under.

    Nobody answers a consent prompt in an eval. The visual suites never send anything, so
    ``closed`` (refuse what nobody approves) costs them nothing. In suite flow a model
    reasonably declares ``submits=true`` for Add, Finish, Save or Checkout, and ``closed``
    would refuse every one: the run would measure refusals, not work. ``autonomous``
    approves a declared send on the trusted loopback site and still refuses ``publish``.
    """
    return "autonomous" if suite == "flow" else "closed"


# --server-env: a lyra-uat run builds its server's Config from the spec and never reads
# the operator's environment (uat/server.build_config), so each supported variable is
# carried to the server as the spec field it sets.
SERVER_ENV = {"LYRA_BROWSER_STEPS_REPLY": ("steps_reply", ("compact", "full"))}


def _server_env(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or key not in SERVER_ENV:
            raise SystemExit(
                f"--server-env {pair!r}: use KEY=VAL with KEY one of {sorted(SERVER_ENV)}"
            )
        allowed = SERVER_ENV[key][1]
        if value not in allowed:
            raise SystemExit(f"--server-env {key}: {value!r} is not one of {list(allowed)}")
        out[key] = value
    return out


def spec_fields(pairs: list[str]) -> dict[str, str]:
    """The RunSpec fields that carry ``--server-env`` to every episode's server."""
    return {SERVER_ENV[key][0]: value for key, value in _server_env(pairs).items()}


async def measure(args: argparse.Namespace) -> int:
    from lyra_browser.uat.runner import run_spec
    from lyra_browser.uat.spec import BrainSpec, Limits, Persona, RunSpec, Target

    site = EvalSite()
    server = serve(site)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    tasks = [t for t in SUITES[args.suite] if not args.tasks or t in args.tasks.split(",")]
    episodes: list[dict] = []
    model_seen: str | None = None
    out_root = Path(tempfile.mkdtemp(prefix="lyra-eval-runs-"))
    try:
        for repeat in range(args.repeats):
            for task in tasks:
                _get(base, task, "reset", site.token)
                spec = RunSpec(
                    persona=Persona(
                        id=f"eval-{task}",
                        name="Visual eval",
                        entry_url=f"{base}/task/{task}",
                        goal=ALL_GOALS[task],
                        success_criteria=["The page has registered the requested action."],
                        step_budget=args.steps,
                    ),
                    target=Target(trusted_origins=[base], policy=_policy(args.suite)),
                    brain=BrainSpec(
                        backend=args.brain,
                        model=args.model,
                        max_turns=args.max_turns,
                        max_budget_usd=args.max_budget_usd,
                    ),
                    limits=Limits(wall_s=args.wall_s),
                    out_dir=out_root,
                    headless=True,
                    **spec_fields(args.server_env),
                )
                started = time.monotonic()
                report = await run_spec(spec)
                seconds = round(time.monotonic() - started, 1)
                result = _get(base, task, "result", site.token)
                model_seen = model_seen or report.brain.model
                episode = {
                    "task": task,
                    "repeat": repeat,
                    "success": bool(result["success"]),
                    "steps": len(report.trace),
                    "seconds": seconds,
                    "exit": report.outcome.status,
                }
                episode["tools"], episode["seeing"] = tool_use(report.trace)
                episode["tool_calls"] = tool_calls(report.trace)
                brain = report.brain
                episode["input_tokens"] = brain.input_tokens
                episode["cache_read_tokens"] = getattr(brain, "cache_read_tokens", 0)
                episode["output_tokens"] = brain.output_tokens
                episode["cost_usd"] = brain.cost_usd
                if report.brain.error:
                    episode["error"] = report.brain.error[:200]
                episodes.append(episode)
                print(json.dumps(episode), flush=True)
    finally:
        server.shutdown()
        server.server_close()
        if not args.keep_runs:
            shutil.rmtree(out_root, ignore_errors=True)
    rate = sum(e["success"] for e in episodes) / len(episodes)
    record = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "lyra_commit": args.commit or _commit(),
        "chrome_version": _chrome_version(),
        "brain": args.brain,
        "model": args.model or model_seen or "default",
        "model_reported": model_seen,
        "repeats": args.repeats,
        "step_budget": args.steps,
        "tasks": tasks,
        "suite": args.suite,
        "policy": _policy(args.suite),
        "server_env": dict(sorted(_server_env(args.server_env).items())),
        "goals": {t: ALL_GOALS[t] for t in tasks},
        "episodes": episodes,
        "tool_use": tool_use_summary(episodes),
        "median_tool_calls": statistics.median(e["tool_calls"] for e in episodes),
        "median_seconds": statistics.median(e["seconds"] for e in episodes),
        "success_rate": round(rate, 4),
        "per_task": {
            t: sum(e["success"] for e in episodes if e["task"] == t)
            / max(1, sum(1 for e in episodes if e["task"] == t))
            for t in tasks
        },
    }
    text = json.dumps(record, indent=2) + "\n"
    home = str(Path.home())
    text = text.replace(home, "~")
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"wrote {args.out}: success_rate {rate:.3f} over {len(episodes)} episodes")
    else:
        print(text)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--brain", default="scripted")
    parser.add_argument("--model", default=None)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--steps", type=int, default=25, help="step budget per episode")
    parser.add_argument("--max-turns", type=int, default=60)
    parser.add_argument("--max-budget-usd", type=float, default=None)
    parser.add_argument("--wall-s", type=int, default=480)
    parser.add_argument("--suite", choices=sorted(SUITES), default="v1")
    parser.add_argument("--tasks", default="", help="comma-separated subset")
    parser.add_argument("--out", default="")
    parser.add_argument(
        "--commit",
        default="",
        help="the lyra commit to record (an A/B arm run from an export with no .git); "
        "default: this checkout's HEAD",
    )
    parser.add_argument(
        "--server-env",
        action="append",
        default=[],
        metavar="KEY=VAL",
        help="a server setting for every episode, e.g. LYRA_BROWSER_STEPS_REPLY=full "
        f"(supported: {', '.join(sorted(SERVER_ENV))}); repeatable",
    )
    parser.add_argument("--keep-runs", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--headless-only", action="store_true")
    group.add_argument("--headful-only", action="store_true")
    args = parser.parse_args()
    _server_env(args.server_env)  # a typo fails here, before any episode runs
    if args.brain == "scripted":
        return asyncio.run(scripted(headless=not args.headful_only, suite=args.suite))
    os.environ.setdefault("LYRA_UAT_QUIET", "1")
    return asyncio.run(measure(args))


if __name__ == "__main__":
    raise SystemExit(main())
