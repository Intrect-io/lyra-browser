"""Devtools-log defects found by the pre-1.0 audit (2026-12-02), each pinned here.

A10: export_har(include_bodies=true) asked INSPECT on the page's origin and then wrote the
     bodies and full URLs of every origin in the log (another site's account JSON, an
     OAuth ``code=``).
A14: network_requests matched ``url_contains`` against the full URL, so query values the
     rows hide could be read one character a call, with no approval.
A15: Location and Referer headers were returned (and written to the HAR) verbatim, with
     the query values every URL shown without INSPECT drops.

The real-browser half is scripts/verify_devtools_e2e.py.
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FakePage, FakeRequest, FakeResponse
from lyra_browser.devtools import redact_headers
from lyra_browser.origin import parse_origin
from lyra_browser.permission import Capability

BANK = "https://bank.example/api/accounts?session=BANK-SECRET-1"
IDP = "https://accounts.idp.example/cb?code=OAUTH-SECRET-2&state=s"
OWN = "https://start.example/data?q=mine"


def _finished(page: FakePage, url: str, body: str = "", headers: dict | None = None):
    request = FakeRequest(url, resource_type="fetch")
    page.emit("request", request)
    response = FakeResponse(
        request,
        200,
        headers={"content-type": "application/json", **(headers or {})},
        body=(body or "{}").encode(),
    )
    page.emit("response", response)
    page.emit("requestfinished", request)
    return request, response


async def _logged(make_ctx, tools_of, page):
    ctx = make_ctx()
    tools = await tools_of(ctx)
    ctx.devtools.attach(page)
    return ctx, tools


# -- A10 ---------------------------------------------------------------------------


async def test_a10_a_bodies_export_opens_only_origins_inspect_is_held_for(make_ctx, tools_of, page):
    ctx, tools = await _logged(make_ctx, tools_of, page)
    _finished(page, BANK, body='{"balance": "BANK-SECRET-3"}')
    _finished(page, IDP)
    _finished(page, OWN, body='{"mine": true}')

    # INSPECT is asked for the page's origin (start.example) and given.
    out = await tools["export_har"](include_bodies=True, confirm=True)
    text = Path(out["har_path"]).read_text(encoding="utf-8")

    for secret in ("BANK-SECRET-1", "BANK-SECRET-3", "OAUTH-SECRET-2"):
        assert secret not in text, secret
    assert set(out["withheld"]) == {"https://bank.example", "https://accounts.idp.example"}
    own = [e for e in json.loads(text)["log"]["entries"] if "start.example" in e["request"]["url"]]
    assert own and own[0]["request"]["url"] == OWN, "the inspected origin is exported whole"


async def test_a10_an_origin_inspected_on_its_own_is_exported_whole(make_ctx, tools_of, page):
    ctx, tools = await _logged(make_ctx, tools_of, page)
    _finished(page, BANK, body='{"balance": 1}')
    ctx.perms.grant("default", parse_origin(BANK), Capability.INSPECT)

    out = await tools["export_har"](include_bodies=True, confirm=True)
    text = Path(out["har_path"]).read_text(encoding="utf-8")

    assert "BANK-SECRET-1" in text and "withheld" not in out


# -- A14 ---------------------------------------------------------------------------


async def test_a14_url_contains_does_not_see_query_values(make_ctx, tools_of, page):
    ctx, tools = await _logged(make_ctx, tools_of, page)
    _finished(page, "https://api.example/v1/data?access_token=Q7xSECRET")

    for probe in ("access_token=q", "q7x", "secret"):
        found = await tools["network_requests"](url_contains=probe)
        assert found["entries"] == [], probe
    # The parameter's name and the path still filter.
    assert len((await tools["network_requests"](url_contains="access_token"))["entries"]) == 1
    assert len((await tools["network_requests"](url_contains="/v1/data"))["entries"]) == 1


async def test_a14_with_inspect_held_the_whole_url_is_searched(make_ctx, tools_of, page):
    ctx, tools = await _logged(make_ctx, tools_of, page)
    _finished(page, "https://api.example/v1/data?access_token=Q7xSECRET")
    ctx.perms.grant("default", parse_origin("https://api.example/"), Capability.INSPECT)

    assert len((await tools["network_requests"](url_contains="q7x"))["entries"]) == 1


# -- A15 ---------------------------------------------------------------------------


def test_a15_url_headers_are_redacted_like_urls():
    out = redact_headers(
        {
            "Location": IDP,
            "Referer": "https://start.example/reset?reset_token=RESET-SECRET-4",
            "Content-Location": "https://start.example/doc?id=7",
            "Refresh": "0; url=https://start.example/next?t=REFRESH-SECRET-5",
            "Accept": "*/*",
        }
    )
    assert "OAUTH-SECRET-2" not in out["location"] and out["location"].startswith(
        "https://accounts.idp.example/cb?<redacted"
    )
    assert "RESET-SECRET-4" not in out["referer"]
    assert "id=7" not in out["content-location"]
    assert "REFRESH-SECRET-5" not in out["refresh"] and out["refresh"].startswith("0; url=")
    assert out["accept"] == "*/*"
    assert redact_headers({"Location": IDP}, full_urls=True)["location"] == IDP


async def test_a15_network_request_and_the_har_hide_a_redirects_code(make_ctx, tools_of, page):
    ctx, tools = await _logged(make_ctx, tools_of, page)
    request, _ = _finished(
        page, "https://accounts.idp.example/authorize", headers={"location": IDP}
    )
    request.headers = {"referer": "https://start.example/reset?reset_token=RESET-SECRET-4"}

    listed = (await tools["network_requests"]())["entries"]
    detail = await tools["network_request"](id=listed[0]["id"])
    har = await tools["export_har"]()
    text = json.dumps(detail) + Path(har["har_path"]).read_text(encoding="utf-8")

    assert "OAUTH-SECRET-2" not in text and "RESET-SECRET-4" not in text
