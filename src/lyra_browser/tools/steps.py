"""``run_steps``: several interaction steps in one call, each through its own tool.

A model that knows what a page needs (fill these fields, pick that option, press Next)
otherwise spends one round trip per action. ``run_steps`` takes the list and runs each
step by calling the very tool it names, inside this one MCP request, so declared intent
(``submits=true``), consent (asked here, where the request is live), the navigation guard,
the audit trail and every envelope are that tool's own. Nothing about permission is
decided here.

It is deliberately not a script: the steps are a fixed list of the tools below with their
own arguments, never code. ``evaluate`` stays its own gated tool, ``publish`` its own call
(a release must never ride along with other steps), and nothing that waits on a human
(``ask_user_to_do``, ``request_takeover``) or writes a draft or a file is allowed.

The list is checked whole before anything runs. The batch stops at the first step whose
reply is not ``ok`` and says which; the steps after it never run.

The reply is short where it can be (``compact``, the default). A step that went well and
was not the last is reported by what a model needs to go on: its status, the url when it
changed, whether the screen changed, and anything unusual the tool said (a hint, a new
tab, a dialog, a download). The stopping step's reply and the final observation stay
whole, and so does a read step's (``read_page``, ``get_url``, ``tabs``), which is why it
was in the batch. Measured on the flow suite's batches (2026-12-02): the steps' replies
were 70% of a batch's reply, each repeating the url and a ``visual_change`` box.
``LYRA_BROWSER_STEPS_REPLY=full`` gives each step's whole reply instead.
"""

from __future__ import annotations

import inspect
import time
import uuid
from typing import Any

from fastmcp import FastMCP

from ..audit import in_batch
from ..context import ServerContext

# Tools a step may name. Each is an action or a read whose reply says how it went.
ALLOWED: tuple[str, ...] = (
    "navigate",
    "click",
    "type_text",
    "press_key",
    "hover",
    "scroll",
    "select_option",
    "wait_for",
    "read_page",
    "get_url",
    "tabs",
)
# tabs may list and switch; closing a tab is not a step.
_TAB_ACTIONS = frozenset({"list", "switch"})
MAX_STEPS = 20
# The whole batch: past it no further step starts (the running one finishes).
WALL_S = 120.0
_OBSERVE = ("tree", "text", "none")
# A step's reply says how it went with ``status``; the reads answer without one.
_OK = frozenset({"ok"})


def _refuse(reason: str, index: int | None = None) -> dict:
    out: dict[str, Any] = {"status": "error", "reason": reason, "ran": 0}
    if index is not None:
        out["index"] = index
    out["hint"] = (
        "Nothing ran. Steps name one of: "
        + ", ".join(ALLOWED)
        + ' — as {"tool": name, "args": {...}}.'
    )
    return out


def check(steps: Any, tools: dict[str, Any]) -> tuple[list[tuple[str, dict]], dict | None]:
    """The steps as ``(tool, args)``, or the refusal that stops the batch before it starts.

    ``tools`` maps the tool names this session is offered to their functions; each step's
    arguments are bound to its tool's signature here, so a misspelt argument refuses the
    batch instead of failing half-way through it.
    """
    if not isinstance(steps, list) or not steps:
        return [], _refuse("steps must be a non-empty list.")
    if len(steps) > MAX_STEPS:
        return [], _refuse(f"at most {MAX_STEPS} steps in one call; split the rest.")
    checked: list[tuple[str, dict]] = []
    for i, step in enumerate(steps):
        problem = _problem(step, tools)
        if problem:
            return [], _refuse(f"step {i}: {problem}", i)
        checked.append((step["tool"], step.get("args", {})))
    return checked, None


def _problem(step: Any, tools: dict[str, Any]) -> str:
    """What is wrong with one step, or ``""``."""
    if not isinstance(step, dict):
        return "each step is an object {tool, args}."
    if extra := set(step) - {"tool", "args"}:
        return f"unknown keys {sorted(extra)}."
    tool, args = step.get("tool"), step.get("args", {})
    if not isinstance(tool, str) or tool not in ALLOWED:
        return f"{tool!r} cannot be a step."
    if tool not in tools:
        return f"{tool!r} is not offered to this session."
    if not isinstance(args, dict):
        return "args must be an object."
    if args.get("capture"):
        return "capture is not available inside run_steps; take a screenshot after it."
    if tool == "tabs" and str(args.get("action", "list")) not in _TAB_ACTIONS:
        return "tabs may only list or switch inside run_steps."
    try:
        inspect.signature(tools[tool]).bind(**args)
    except TypeError as exc:
        return f"{tool} does not take these args ({exc})."
    return ""


# Steps whose reply is the point of running them: kept whole.
_READS = frozenset({"read_page", "get_url", "tabs"})


def compact(tool: str, reply: Any, last_url: str | None) -> dict:
    """An ``ok`` step as a model needs it to go on (module docstring).

    Drops only what repeats or measures: the url when it did not change, the
    ``visual_change`` box (kept as ``changed``), what a click hit and a match count of
    one. Everything else the tool said stays, so nothing unusual is hidden.
    """
    if not isinstance(reply, dict):
        return {"status": "ok", "reply": reply}
    if tool in _READS:
        return {"status": _status(reply), "reply": reply}
    out: dict[str, Any] = {}
    for key, value in reply.items():
        if key == "url" and value == last_url:
            continue
        if key == "visual_change":
            if isinstance(value, dict) and "changed" in value:
                out["changed"] = value["changed"]
            continue
        if key == "clicked" or (key == "matches" and value == 1):
            continue
        out[key] = value
    out.setdefault("status", "ok")
    return out


def _status(reply: Any) -> str:
    if isinstance(reply, dict):
        return str(reply.get("status") or "ok")
    return "ok"


class _Batch:
    """One run_steps call: runs its steps and words its reply."""

    def __init__(self, ctx: ServerContext, tools: dict[str, Any]) -> None:
        self.ctx = ctx
        self.tools = tools
        self.id = uuid.uuid4().hex[:8]
        self.deadline = time.monotonic() + WALL_S

    async def step(self, index: int, tool: str, args: dict) -> Any:
        """Run one step as its tool, through the host's hook when there is one."""
        if time.monotonic() > self.deadline:
            return {
                "status": "timeout",
                "reason": f"run_steps ran out of its {WALL_S:.0f}s before this step.",
            }

        def call():
            return self.tools[tool](**args)

        with in_batch(self.id, index):
            hook = self.ctx.step_hook
            if hook is not None:
                return await hook(tool, args, {"id": self.id, "index": index}, call)
            return await call()

    def stopped(self, done: list[dict], index: int, tool: str, reply: Any) -> dict:
        status = _status(reply)
        self.ctx.audit.record("run_steps", {"batch": self.id, "completed": index}, status="stopped")
        return {
            "status": status,
            "batch": self.id,
            "completed": index,
            "steps": done,
            "stopped": {"index": index, "tool": tool, "reply": reply},
            "hint": f"Step {index} ({tool}) answered {status}; the steps after it did not "
            "run. Read the page before going on.",
        }


def register(mcp: FastMCP, ctx: ServerContext) -> None:
    @mcp.tool
    async def run_steps(steps: list[dict], observe: str = "tree", reason: str = "") -> dict:
        """Do several actions in one call — fill a form, pick options, press Next — then
        read the page once. Prefer it to one call per action whenever you already know
        the next few actions. Each step is
        ``{"tool": name, "args": {...}}`` with the arguments that tool takes, e.g.::

            [{"tool": "type_text", "args": {"selector": "#email", "value": "a@b.c"}},
             {"tool": "select_option", "args": {"selector": "#plan", "label": "Pro"}},
             {"tool": "click", "args": {"selector": "text=Next"}},
             {"tool": "wait_for", "args": {"text": "Step 2"}}]

        Steps may be: navigate, click, type_text, press_key, hover, scroll,
        select_option, wait_for, read_page, get_url, tabs (list/switch); at most 20.
        Each runs exactly as that tool does, with the same permissions: declare
        ``submits=true`` in the step that sends a form. Refs from your last
        ``read_page(mode="tree")`` work, but a step that changes the page ends them,
        so later steps need selectors that survive it. The whole list is checked first:
        an unknown tool or argument refuses it and nothing runs.

        The batch stops at the first step whose reply is not ``ok``; ``stopped`` names it
        (``index``, ``tool``, its whole reply) and the top-level ``status`` is its status —
        a ``needs_approval`` or ``blocked_by_policy`` means exactly what it means from that
        tool. Steps after it did not run; ``completed`` is how many did. Steps that went
        well are listed briefly: status, url when it changed, ``changed`` (the screen
        did), and any hint or event; a read step keeps its whole reply. When all ran,
        ``observe`` ("tree" default, "text", "none") reads the page once at the end.
        """
        tools = {tool.name: tool.fn for tool in await mcp.list_tools()}
        checked, refusal = check(steps, tools)
        if refusal is None and observe not in _OBSERVE:
            refusal = _refuse(f"observe must be one of {', '.join(_OBSERVE)}.")
        if refusal is not None:
            ctx.audit.record("run_steps", {"steps": len(steps or [])}, status="refused")
            return refusal
        batch = _Batch(ctx, tools)
        ctx.audit.record(
            "run_steps",
            {"batch": batch.id, "steps": [tool for tool, _ in checked]},
            status="started",
            detail=reason or None,
        )
        done: list[dict] = []
        full = ctx.config.steps_reply == "full"
        last_url: str | None = None
        for index, (tool, args) in enumerate(checked):
            reply = await batch.step(index, tool, args)
            if _status(reply) not in _OK:
                return batch.stopped(done, index, tool, reply)
            if full:
                done.append({"index": index, "tool": tool, "reply": reply})
            else:
                done.append({"index": index, "tool": tool, **compact(tool, reply, last_url)})
            if isinstance(reply, dict) and isinstance(reply.get("url"), str):
                last_url = reply["url"]
        result: dict[str, Any] = {
            "status": "ok",
            "batch": batch.id,
            "completed": len(checked),
            "steps": done,
        }
        if observe != "none":
            result["observation"] = await batch.step(len(checked), "read_page", {"mode": observe})
        ctx.audit.record("run_steps", {"batch": batch.id, "completed": len(checked)})
        return result
