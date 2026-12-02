"""run_steps reports the steps that went well briefly, and nothing unusual is lost.

The real-browser half (compact vs full on the same batch, size at most half) is in
scripts/verify_steps_e2e.py.
"""

from __future__ import annotations

import json

from lyra_browser.config import Config
from lyra_browser.tools.steps import compact

URL = "https://example.test/form"


def test_an_action_drops_what_repeats_and_measures():
    reply = {
        "status": "ok",
        "url": URL,
        "matches": 1,
        "clicked": {"tag": "button", "role": "button", "name": "Next"},
        "visual_change": {"changed": True, "ratio": 0.0123, "region": [24, 100, 292, 268]},
    }
    assert compact("click", reply, last_url=URL) == {"status": "ok", "changed": True}


def test_the_url_is_kept_when_it_changed():
    reply = {"status": "ok", "url": URL + "/2"}
    assert compact("click", reply, last_url=URL)["url"] == URL + "/2"
    assert compact("click", reply, last_url=None)["url"] == URL + "/2"


def test_anything_unusual_stays():
    reply = {
        "status": "ok",
        "url": URL,
        "matches": 3,
        "hint": "3 elements matched; the first was clicked.",
        "new_tab": True,
        "tab_count": 2,
        "download": {"name": "a.pdf"},
        "challenge": {"kind": "captcha"},
    }
    out = compact("click", reply, last_url=URL)
    for key in ("matches", "hint", "new_tab", "tab_count", "download", "challenge"):
        assert out[key] == reply[key], key


def test_a_read_step_keeps_its_whole_reply():
    reply = {"status": "ok", "text": "Step 2 of 3", "url": URL}
    assert compact("read_page", reply, last_url=URL) == {"status": "ok", "reply": reply}
    assert compact("get_url", {"url": URL}, last_url=URL)["reply"] == {"url": URL}


async def test_the_batch_lists_compact_steps_by_default(make_ctx, tools_of, page):
    tools = await tools_of(make_ctx())
    result = await tools["run_steps"](
        steps=[
            {"tool": "type_text", "args": {"selector": "#email", "value": "a@b.c"}},
            {"tool": "click", "args": {"selector": "#next"}},
            {"tool": "get_url"},
        ],
        observe="none",
    )
    assert result["status"] == "ok"
    first, second, read = result["steps"]
    assert first["index"] == 0 and first["tool"] == "type_text" and first["status"] == "ok"
    assert "reply" not in first and "reply" not in second
    assert "visual_change" not in json.dumps(result["steps"][:2])
    assert read["reply"]["url"] == page.url


async def test_full_restores_each_whole_reply(make_ctx, tools_of):
    ctx = make_ctx()
    ctx.config.steps_reply = "full"
    tools = await tools_of(ctx)
    result = await tools["run_steps"](
        steps=[{"tool": "click", "args": {"selector": "#next"}}], observe="none"
    )
    assert result["steps"][0]["reply"]["status"] == "ok"


async def test_the_stopping_step_stays_whole(make_ctx, tools_of):
    """A send nobody approved stops the batch: its envelope is given whole."""
    tools = await tools_of(make_ctx())
    result = await tools["run_steps"](
        steps=[
            {"tool": "type_text", "args": {"selector": "#q", "value": "kettle"}},
            {"tool": "click", "args": {"selector": "#buy", "submits": True}},
        ]
    )
    assert result["status"] == "needs_approval"
    assert result["steps"][0]["status"] == "ok" and "reply" not in result["steps"][0]
    stopped = result["stopped"]["reply"]
    assert stopped["status"] == "needs_approval" and stopped.get("hint")


def test_the_env_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("LYRA_BROWSER_DATA_DIR", str(tmp_path))
    for value, want in (("full", "full"), (" FULL ", "full"), ("", "compact"), ("x", "compact")):
        monkeypatch.setenv("LYRA_BROWSER_STEPS_REPLY", value)
        assert Config.from_env().steps_reply == want, value
    monkeypatch.delenv("LYRA_BROWSER_STEPS_REPLY")
    assert Config.from_env().steps_reply == "compact"
