"""run_steps on the fake page: each step is its own tool, checked first, stopped at the first no.

The real-browser half is scripts/verify_steps_e2e.py; these pin the checking, the stop,
the audit rows and the host hook.
"""

from __future__ import annotations

import json

import pytest

from lyra_browser.tools.steps import ALLOWED, MAX_STEPS


def _audit(ctx) -> list[dict]:
    return [json.loads(line) for line in ctx.config.audit_path.read_text().splitlines() if line]


def _touched(page) -> list[tuple]:
    """What reached the page, without the listeners tools add."""
    return [c for c in page.calls if c[0] not in ("on",)]


async def test_steps_run_in_order_as_their_tools(make_ctx, tools_of, page):
    ctx = make_ctx()
    tools = await tools_of(ctx)

    result = await tools["run_steps"](
        steps=[
            {"tool": "type_text", "args": {"selector": "#email", "value": "a@b.c"}},
            {"tool": "click", "args": {"selector": "#next"}},
            {"tool": "get_url"},
        ],
        observe="none",
    )

    assert result["status"] == "ok"
    assert result["completed"] == 3
    assert [s["tool"] for s in result["steps"]] == ["type_text", "click", "get_url"]
    assert result["steps"][2]["reply"]["url"] == page.url
    assert "observation" not in result
    kinds = [c[0] for c in _touched(page)]
    assert kinds.index("fill") < kinds.index("click")


async def test_observe_reads_the_page_once_at_the_end(make_ctx, tools_of):
    tools = await tools_of(make_ctx())
    result = await tools["run_steps"](
        steps=[{"tool": "click", "args": {"selector": "#next"}}], observe="text"
    )
    assert result["status"] == "ok"
    assert "text" in result["observation"]


@pytest.mark.parametrize(
    ("steps", "words"),
    [
        ([{"tool": "publish", "args": {}}], "cannot be a step"),
        ([{"tool": "evaluate", "args": {"expression": "1"}}], "cannot be a step"),
        ([{"tool": "click", "args": {"selector": "#a", "capture": True}}], "capture"),
        ([{"tool": "tabs", "args": {"action": "close", "index": 0}}], "only list or switch"),
        ([{"tool": "click", "args": {"selectr": "#a"}}], "does not take these args"),
        ([{"tool": "click", "args": {"selector": "#a"}, "why": "x"}], "unknown keys"),
        (["click"], "object"),
        ([], "non-empty"),
        ([{"tool": "get_url"}] * (MAX_STEPS + 1), f"at most {MAX_STEPS}"),
    ],
)
async def test_a_bad_step_refuses_the_whole_batch_before_anything_runs(
    make_ctx, tools_of, page, steps, words
):
    ctx = make_ctx()
    tools = await tools_of(ctx)
    # A good first step, so "nothing ran" is a real claim.
    batch = [{"tool": "click", "args": {"selector": "#first"}}, *steps] if steps else steps
    if len(batch) > MAX_STEPS + 1:
        batch = steps

    result = await tools["run_steps"](steps=batch)

    assert result["status"] == "error"
    assert words in result["reason"]
    assert result["ran"] == 0
    assert _touched(page) == []
    assert _audit(ctx)[-1]["status"] == "refused"


async def test_an_unknown_observe_is_refused(make_ctx, tools_of, page):
    tools = await tools_of(make_ctx())
    result = await tools["run_steps"](steps=[{"tool": "get_url"}], observe="pixels")
    assert result["status"] == "error"
    assert _touched(page) == []


async def test_the_first_no_stops_the_batch_and_says_which(make_ctx, tools_of, page):
    """A declared send nobody approved is needs_approval, as from click itself."""
    ctx = make_ctx()
    tools = await tools_of(ctx)

    result = await tools["run_steps"](
        steps=[
            {"tool": "type_text", "args": {"selector": "#q", "value": "kettle"}},
            {"tool": "click", "args": {"selector": "#buy", "submits": True}},
            {"tool": "click", "args": {"selector": "#after"}},
        ]
    )

    assert result["status"] == "needs_approval"
    assert result["completed"] == 1
    assert result["stopped"]["index"] == 1 and result["stopped"]["tool"] == "click"
    assert result["stopped"]["reply"]["status"] == "needs_approval"
    assert "did not run" in result["hint"]
    assert not any(c[0] == "click" for c in _touched(page)), "neither click reached the page"
    assert "observation" not in result


async def test_audit_rows_carry_the_batch_and_the_step(make_ctx, tools_of):
    ctx = make_ctx()
    tools = await tools_of(ctx)
    result = await tools["run_steps"](
        steps=[
            {"tool": "type_text", "args": {"selector": "#q", "value": "kettle"}},
            {"tool": "click", "args": {"selector": "#go"}},
        ],
        observe="none",
    )
    rows = _audit(ctx)
    batch = result["batch"]
    marks = [(r["tool"], r.get("batch")) for r in rows]
    assert ("type_text", {"id": batch, "index": 0}) in marks
    assert ("click", {"id": batch, "index": 1}) in marks
    ends = [r["status"] for r in rows if r["tool"] == "run_steps"]
    assert ends == ["started", "ok"]
    assert "kettle" not in ctx.config.audit_path.read_text(), "typed values stay redacted"


async def test_a_host_hook_wraps_every_step_and_may_refuse_one(make_ctx, tools_of, page):
    ctx = make_ctx()
    seen: list[tuple] = []

    async def hook(tool, args, batch, call):
        seen.append((tool, batch["index"]))
        if tool == "type_text":
            return {"status": "blocked_by_uat_policy", "reason": "no"}
        return await call()

    ctx.step_hook = hook
    tools = await tools_of(ctx)
    result = await tools["run_steps"](
        steps=[
            {"tool": "click", "args": {"selector": "#a"}},
            {"tool": "type_text", "args": {"selector": "#card", "value": "x"}},
            {"tool": "click", "args": {"selector": "#b"}},
        ]
    )
    assert seen == [("click", 0), ("type_text", 1)]
    assert result["status"] == "blocked_by_uat_policy"
    assert result["completed"] == 1
    assert not any(c[0] == "fill" for c in _touched(page))


def test_nothing_that_releases_writes_or_waits_on_a_human_can_be_a_step():
    for tool in (
        "publish",
        "save_draft",
        "set_editor",
        "upload_file",
        "evaluate",
        "ask_user_to_do",
        "request_takeover",
        "close_browser",
        "open_browser",
        "run_steps",
    ):
        assert tool not in ALLOWED


def test_redaction_reaches_the_arguments_of_each_step():
    from lyra_browser.audit import _redact

    out = _redact(
        {
            "steps": [
                {"tool": "type_text", "args": {"selector": "#pw", "value": "hunter2"}},
                {"tool": "click", "args": {"selector": "#go"}},
            ]
        }
    )
    assert out["steps"][0]["args"] == {"selector": "#pw", "value": "<redacted:7 chars>"}
    assert out["steps"][1]["args"] == {"selector": "#go"}
