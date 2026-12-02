"""Secret-handling defects found by the pre-1.0 audit (2026-12-02), each pinned here.

A07: evaluate_readonly refused cookies and web storage by a regex on the expression, so a
     computed name (``document["coo"+"kie"]``) read them with no approval.
A08: read_form, read_draft (and evaluate_readonly) returned a password field's typed value.
A12: the UAT scrubber missed a password as a browser form-encodes it, and a JSON body kept
     inside a JSON line (escaped twice).
A13: fill_credential checked only the top page's origin, so it typed into a third-party
     iframe on the credential's site.
A16: navigate wrote its URL argument verbatim (query values, user:pass@) into the audit.

What runs in Chrome (A07's barrier, A08's page scripts) is also gated in a real browser:
scripts/verify_task_tools_e2e.py and scripts/verify_forms_e2e.py.
"""

from __future__ import annotations

import json
from urllib.parse import urlencode

from fastmcp import FastMCP

from lyra_browser.scrub import MARK, Scrubber
from lyra_browser.tools import tasks
from lyra_browser.tools import uat as uat_tools
from lyra_browser.tools.forms import _DRAFT_JS, _FORM_JS
from lyra_browser.uat.credentials import CredentialStore
from lyra_browser.uat.spec import CredentialRef

# Looked up rather than imported, so this file runs (and fails) against code without it.
_BARRIER_JS = getattr(tasks, "_BARRIER_JS", "<no barrier>")

# -- A07 ---------------------------------------------------------------------------


def _chrome(page, reply: dict, *, install: dict | None = None):
    """Answer Runtime.evaluate as Chrome would: the barrier's handle, then ``reply``."""

    def answer(params: dict) -> dict:
        if params.get("throwOnSideEffect"):
            return reply
        return install or {"result": {"type": "object", "objectId": "barrier-7"}}

    page.context.cdp_answers["Runtime.evaluate"] = answer


async def test_a07_every_evaluation_runs_inside_the_barrier_and_undoes_it(make_ctx, tools_of, page):
    _chrome(page, {"result": {"type": "number", "value": 1}})
    ev = (await tools_of(make_ctx()))["evaluate_readonly"]

    # A spelling the old regex let through.
    assert (await ev(expression='document["coo"+"kie"].length'))["status"] == "ok"

    calls = page.context.cdp_calls
    methods = [m for m, _ in calls]
    assert methods[:2] == ["Runtime.evaluate", "Runtime.evaluate"]
    assert calls[0][1]["expression"] == _BARRIER_JS and not calls[0][1].get("throwOnSideEffect")
    assert calls[1][1]["throwOnSideEffect"] is True
    restore = [p for m, p in calls if m == "Runtime.callFunctionOn"]
    assert restore and restore[0]["objectId"] == "barrier-7", "the page is put back after"


async def test_a07_the_barrier_covers_cookies_storage_and_passwords_in_every_frame():
    for name in ("'cookie'", "'localStorage'", "'sessionStorage'", "'indexedDB'", "'caches'"):
        assert name in _BARRIER_JS
    assert "HTMLInputElement.prototype, 'value'" in _BARRIER_JS and "password" in _BARRIER_JS
    assert "realm(w[i])" in _BARRIER_JS, "child frames' realms are wrapped too"
    assert "trap()" in _BARRIER_JS, "a read becomes a write Chrome refuses"


async def test_a07_a_page_that_refuses_the_barrier_runs_nothing(make_ctx, tools_of, page):
    _chrome(
        page,
        {"result": {"type": "string", "value": "sess=SECRET"}},
        install={"exceptionDetails": {"text": "TypeError: Cannot redefine property: cookie"}},
    )
    ev = (await tools_of(make_ctx()))["evaluate_readonly"]

    result = await ev(expression='document["coo"+"kie"]')

    assert result["status"] == "error" and "SECRET" not in json.dumps(result)
    assert not [p for m, p in page.context.cdp_calls if p.get("throwOnSideEffect")]


async def test_a07_a_result_holding_a_secret_value_is_refused(make_ctx, tools_of, page):
    """A getter the page captured itself (a site helper, React's tracker) escapes the
    wrapping; the values read before evaluating catch what it returns."""
    _chrome(page, {"result": {"type": "string", "value": "token=LS-SECRET-2"}})
    page.context.cdp_answers["Runtime.callFunctionOn"] = lambda params: (
        {"result": {"type": "boolean", "value": True}}
        if "leaks" in params.get("functionDeclaration", "")
        else {}
    )
    ev = (await tools_of(make_ctx()))["evaluate_readonly"]

    result = await ev(expression="window.siteHelpers.readToken()")

    assert result["status"] == "refused_storage" and "SECRET" not in json.dumps(result)


async def test_a07_the_barrier_wraps_every_holder_and_reachable_window():
    assert "guardChain(el, 'value', isPassword)" in _BARRIER_JS, "React's own accessor"
    assert "guardChain(doc, 'cookie')" in _BARRIER_JS, "a shim in front of the native getter"
    assert "'opener', 'parent', 'top'" in _BARRIER_JS, "same-origin windows it can reach"


async def test_a07_a_refused_read_says_where_storage_is_read(make_ctx, tools_of, page):
    _chrome(
        page,
        {
            "result": {"type": "object"},
            "exceptionDetails": {
                "exception": {"description": "EvalError: Possible side-effect in debug-evaluate"}
            },
        },
    )
    ev = (await tools_of(make_ctx()))["evaluate_readonly"]

    result = await ev(expression='window["local"+"Storage"].token')

    assert result["status"] == "refused_side_effect" and "storage" in result["hint"]


# -- A08 ---------------------------------------------------------------------------


async def test_a08_read_form_never_returns_a_password(make_ctx, tools_of, page):
    page.form_dump = {
        "fieldCount": 2,
        "fields": [
            {"tag": "input", "type": "email", "name": "u", "value": "me@example.com"},
            {"tag": "input", "type": "password", "name": "p", "value": "hunter2-SECRET"},
        ],
    }
    result = await (await tools_of(make_ctx()))["read_form"]()

    assert "hunter2-SECRET" not in json.dumps(result)
    password = result["fields"][1]
    assert password["filled"] is True and "value" not in password
    assert result["fields"][0]["value"] == "me@example.com", "other fields are still read"


async def test_a08_read_draft_never_returns_a_password(make_ctx, tools_of, page):
    page.draft_dump = {
        "fieldCount": 1,
        "fields": [{"name": "p", "label": "Password", "type": "password", "value": "hunter2"}],
        "editors": [],
    }
    result = await (await tools_of(make_ctx()))["read_draft"]()

    assert "hunter2" not in json.dumps(result)
    assert result["fields"][0]["filled"] is True


def test_a13_the_frame_origin_is_read_through_unforgeable_names():
    """``el.ownerDocument`` is an accessor a frame's script can redefine; ``document`` and
    ``document.location.origin`` are not (audit review of A13)."""
    js = getattr(uat_tools, "_FIELD_ORIGIN_JS", "")
    assert "document.location.origin" in js and "ownerDocument" not in js


def test_a08_the_page_scripts_leave_a_password_value_in_the_page():
    """What the scripts send back: whether a password is filled, never what it is."""
    assert "el.type === 'password'" in _FORM_JS and "out.filled = !!el.value" in _FORM_JS
    assert "el.type === 'password'" in _DRAFT_JS and "filled: true" in _DRAFT_JS


# -- A12 ---------------------------------------------------------------------------


def test_a12_a_browser_form_encoding_is_scrubbed():
    password = "Tr0ub4dor&3*"
    # What Chrome posts for a form: WHATWG urlencoded keeps '*', encodes '&' and '~'.
    line = json.dumps({"post_data": "user=alice&password=Tr0ub4dor%263*"})
    assert password[:8] not in Scrubber([password]).text(line)
    tilde = "a~b c*d!x"
    assert Scrubber([tilde]).text("p=a%7Eb+c*d%21x") == f"p={MARK}"
    # encodeURIComponent, lower-case hex.
    assert Scrubber([tilde]).text("q=a~b%20c*d!x&r=a%7eb+c*d%21x") == f"q={MARK}&r={MARK}"


def test_a12_a_json_body_inside_a_json_line_is_scrubbed():
    password = 'p"ss\\word'
    body = json.dumps({"password": password})  # the page's fetch(JSON.stringify(...))
    line = json.dumps({"post_data": body})  # observe.py's row, as flushed
    scrubbed = Scrubber([password]).text(line)
    assert "ss\\" not in scrubbed.replace(MARK, "") and MARK in scrubbed
    # A structured result quoting the body goes through ``data`` the same way.
    assert Scrubber([password]).data({"post_data": body}) == {
        "post_data": json.dumps({"password": MARK})
    }


def test_a12_python_urlencoding_is_still_scrubbed():
    password = "canary-Pw-7f3a9c!"
    assert MARK in Scrubber([password]).text(urlencode({"password": password}))


# -- A13 ---------------------------------------------------------------------------


async def _fill_tool(ctx, monkeypatch):
    monkeypatch.setenv("AUDIT_TEST_PW", "canary-Pw-7f3a9c!")
    store = CredentialStore(
        {"shop": CredentialRef(origin="https://start.example", password_env="AUDIT_TEST_PW")}
    )
    mcp = FastMCP("test")
    typed: list[dict] = []

    async def type_text(**kwargs):
        typed.append(kwargs)
        return {"status": "ok"}

    uat_tools.register_credentials(mcp, ctx, store, {"type_text": type_text})
    tools = {tool.name: tool.fn for tool in await mcp.list_tools()}
    return tools["fill_credential"], typed


async def test_a13_a_password_is_not_typed_into_another_sites_frame(make_ctx, page, monkeypatch):
    ctx = make_ctx()
    fill, typed = await _fill_tool(ctx, monkeypatch)
    page.field_origins = {"aria-ref=f3e2": "https://ads.example"}

    result = await fill(name="shop", field="password", selector="aria-ref=f3e2")

    assert result["status"] == "wrong_origin"
    assert result["field_origin"] == "https://ads.example"
    assert typed == [], "nothing was typed"


async def test_a13_a_field_whose_site_cannot_be_read_gets_nothing(make_ctx, page, monkeypatch):
    ctx = make_ctx()
    fill, typed = await _fill_tool(ctx, monkeypatch)
    page.field_origins = {"#srcdoc-pw": "null"}  # an about:srcdoc or sandboxed frame

    assert (await fill(name="shop", field="password", selector="#srcdoc-pw"))["status"] == (
        "wrong_origin"
    )
    assert typed == []


async def test_a13_a_field_on_the_credentials_own_site_is_typed(make_ctx, page, monkeypatch):
    ctx = make_ctx()
    fill, typed = await _fill_tool(ctx, monkeypatch)

    assert (await fill(name="shop", field="password", selector="#p"))["status"] == "ok"
    assert len(typed) == 1 and typed[0]["selector"] == "#p"


# -- A16 ---------------------------------------------------------------------------


async def test_a16_navigate_keeps_query_values_and_userinfo_out_of_the_audit(make_ctx, tools_of):
    ctx = make_ctx()
    tools = await tools_of(ctx)

    await tools["navigate"](url="https://start.example/reset?token=abc123XYZ&u=me")
    await tools["navigate"](url="https://alice:pw0rd-SECRET@start.example/home")

    trail = ctx.config.audit_path.read_text()
    assert "abc123XYZ" not in trail and "pw0rd-SECRET" not in trail
    rows = [json.loads(x) for x in trail.splitlines() if '"navigate"' in x]
    assert any("<redacted: token, u>" in json.dumps(r) for r in rows)
