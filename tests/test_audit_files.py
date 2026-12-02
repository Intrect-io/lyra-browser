"""File- and space-handling defects found by the pre-1.0 audit (2026-12-02), each pinned here.

A05: with spaces on, a download that arrived in one space was reported in every other
     space's in-flight call (its name, path, size and origin).
A06: set_emulation from one session moved every tab in the browser (other spaces' and
     the user's), granted geolocation to every origin, and never took that grant back.
A09: the upload_file prompt named the site, never the files, so a yes to "upload on
     forms.example" sent whatever path the model chose (``~/.ssh/id_rsa``); and before
     anyone was asked, the tool answered whether any path existed.
A11: the data dir and what lyra writes in it (captures, HARs with bodies, downloads,
     deliverables, the audit trail) were 0755/0644 under the usual umask.

The real-browser halves: verify_downloads_e2e, verify_spaces_e2e, verify_forms_e2e and
verify_task_tools_e2e.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from pathlib import Path

import pytest
from fastmcp import FastMCP

from conftest import FakePage, FakeSession
from lyra_browser.approval import CollaborationState
from lyra_browser.audit import AuditLog
from lyra_browser.config import Config
from lyra_browser.context import ServerContext
from lyra_browser.origin import parse_origin
from lyra_browser.permission import Capability
from lyra_browser.spaces import CALLER
from lyra_browser.tools import register_all


def _two_spaces(tmp_path) -> tuple[ServerContext, FakePage, FakePage, FakePage]:
    """Spaces on: A's tab, B's tab and a tab of the user's (no space)."""
    pa = FakePage("https://a.example/")
    pb = FakePage("https://b.example/")
    pu = FakePage("https://user.example/")
    for page in (pa, pb, pu):
        page.is_closed = lambda: False
    cfg = Config(spaces=True, headless=False)
    cfg.data_dir = tmp_path
    cfg.__post_init__()
    cfg.download_settle_s = 0.0
    session = FakeSession(pa)
    session.tabs = [pa, pb, pu]
    ctx = ServerContext(
        config=cfg,
        session=session,
        audit=AuditLog(cfg.audit_path),
        collab=CollaborationState(require_approval=True),
    )
    for key, page in (("a", pa), ("b", pb)):
        space = ctx.spaces.get_or_create(key)
        space.pages, space.page, space.seen_at = [page], page, time.monotonic()
    return ctx, pa, pb, pu


class _As:
    """Run as session ``key``: what a tool call of that session sees as its caller."""

    def __init__(self, key: str) -> None:
        self.key = key

    def __enter__(self):
        self.token = CALLER.set(self.key)

    def __exit__(self, *_exc):
        CALLER.reset(self.token)


# -- A05 ---------------------------------------------------------------------------


async def test_a05_a_download_is_reported_only_to_the_space_that_owns_its_tab(
    tmp_path, make_download
):
    ctx, pa, pb, _ = _two_spaces(tmp_path)
    with _As("a"):
        a_watch = ctx.downloads.watch(declared=False, start_budget_s=0.1)
    with _As("b"):
        b_watch = ctx.downloads.watch(declared=False, start_budget_s=0.1)
    async with a_watch, b_watch:
        secret = make_download(name="secret-report.pdf", url="https://b.example/r.pdf")
        secret.page = pb
        ctx.downloads.on_download(secret)
        await ctx.downloads.idle()

        a_reply = a_watch.apply({"status": "ok"})
        b_reply = b_watch.apply({"status": "ok"})

    assert "secret-report" not in json.dumps(a_reply), "A hears nothing of B's file"
    assert "b.example" not in json.dumps(a_reply)
    assert "secret-report" in json.dumps(b_reply) or b_reply.get("status") != "ok"


# -- A06 ---------------------------------------------------------------------------


async def _emulate_as(ctx, key: str, page, monkeypatch, **kwargs) -> dict:
    import lyra_browser.tools.tasks as tasks

    async def acquire(_ctx, **_kw):
        return page, None

    monkeypatch.setattr(tasks, "acquire_page", acquire)
    mcp = FastMCP("test")
    register_all(mcp, ctx)
    tools = {tool.name: tool.fn for tool in await mcp.list_tools()}
    with _As(key):
        return await tools["set_emulation"](**kwargs)


async def test_a06_set_emulation_moves_only_the_callers_tabs(tmp_path, monkeypatch):
    ctx, pa, pb, pu = _two_spaces(tmp_path)

    result = await _emulate_as(
        ctx, "a", pa, monkeypatch, latitude=0, longitude=0, timezone="Pacific/Kiritimati"
    )

    assert result["status"] == "ok"
    assert any(m.startswith("Emulation.") for m, _ in pa.context.cdp_calls)
    assert pb.context.cdp_calls == [], "another space's tab is untouched"
    assert pu.context.cdp_calls == [], "the user's tab is untouched"


async def test_a06_geolocation_is_granted_per_origin_and_taken_back(make_ctx, tools_of, page):
    emulate = (await tools_of(make_ctx()))["set_emulation"]

    await emulate(latitude=52.5, longitude=13.4)
    assert None not in page.context.granted_origins, "never every origin at once"
    assert page.context.granted_origins == ["https://start.example"]

    cleared = await emulate(clear=True)
    assert cleared["status"] == "ok" and page.context.cleared == 1, "the grant is taken back"


async def test_a06_a_tab_of_another_space_is_not_followed(tmp_path, monkeypatch):
    ctx, pa, pb, _ = _two_spaces(tmp_path)
    await _emulate_as(ctx, "a", pa, monkeypatch, locale="xx")
    popup_of_b = FakePage("https://b.example/popup")
    popup_of_b.is_closed = lambda: False
    ctx.spaces.get("b").pages.append(popup_of_b)

    for observer in ctx.session.page_observers:
        observer(popup_of_b)
    await asyncio.sleep(0.05)

    assert popup_of_b.context.cdp_calls == []


# -- A09 ---------------------------------------------------------------------------


@pytest.fixture
def asked(monkeypatch):
    """An elicitation client that accepts and keeps each prompt it was shown."""
    prompts: list[str] = []

    class _Result:
        action = "accept"
        content: dict = {}

    class _Session:
        def check_client_capability(self, _capability) -> bool:
            return True

        async def elicit(self, message, requestedSchema, related_request_id=None):  # noqa: N803
            prompts.append(message)
            return _Result()

    class _Context:
        request_id = "r1"
        session = _Session()

    monkeypatch.setattr("fastmcp.server.dependencies.get_context", lambda: _Context())
    return prompts


async def test_a09_the_upload_prompt_names_each_file_and_its_size(
    make_ctx, tools_of, page, tmp_path, asked
):
    ctx = make_ctx()
    ctx.config.consent_channel = "elicit"
    secret = tmp_path / "id_rsa"
    secret.write_text("-----BEGIN KEY-----\n" + "x" * 100)
    tools = await tools_of(ctx)

    result = await tools["upload_file"](
        selector="#pick", paths=[str(secret)], reason="attach the resume the form asks for"
    )

    assert result["status"] == "ok"
    assert len(asked) == 1
    prompt = asked[0]
    assert str(secret.resolve()) in prompt and "120 bytes" in prompt
    assert prompt.index("id_rsa") < prompt.index("attach the resume"), "the files come first"
    row = [json.loads(x) for x in ctx.config.audit_path.read_text().splitlines()]
    assert any("id_rsa" in r.get("args", {}).get("shown", "") for r in row)


async def test_a09_whether_a_path_exists_is_not_answered_before_anyone_is_asked(
    make_ctx, tools_of, page, tmp_path
):
    ctx = make_ctx()  # no client to ask: the upload is refused
    tools = await tools_of(ctx)

    there = tmp_path / "there.txt"
    there.write_text("x")
    replies = [
        await tools["upload_file"](selector="#pick", paths=[str(p)])
        for p in (there, tmp_path / "not-there.txt")
    ]

    assert replies[0] == replies[1], "an unapproved call cannot tell which path exists"
    assert replies[0]["status"] == "needs_approval"


async def test_a09_a_file_changed_after_the_yes_is_not_sent(
    make_ctx, tools_of, page, tmp_path, monkeypatch, asked
):
    ctx = make_ctx()
    ctx.config.consent_channel = "elicit"
    target = tmp_path / "cv.pdf"
    target.write_text("cv")
    tools = await tools_of(ctx)

    import lyra_browser.tools.forms as forms

    real = forms._upload_listing
    calls = {"n": 0}

    def swapped(paths):
        calls["n"] += 1
        if calls["n"] == 2:  # after the prompt, before the hand-over
            target.write_text("now something else, and bigger")
        return real(paths)

    monkeypatch.setattr(forms, "_upload_listing", swapped)
    result = await tools["upload_file"](selector="#pick", paths=[str(target)])

    assert result["status"] == "error" and "changed" in result["reason"]
    assert not any(c[0] == "set_input_files" for c in page.calls)


# -- A11 ---------------------------------------------------------------------------


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_a11_what_lyra_writes_is_owner_only_whatever_the_umask(
    make_ctx, tools_of, page, tmp_path, make_download
):
    old = os.umask(0o022)
    try:
        data = tmp_path / "lyra-data"
        cfg = Config()
        cfg.data_dir = data
        cfg.__post_init__()
        cfg.capture_dir = data / "captures"
        cfg.ensure_dirs()
        for directory in (data, cfg.capture_dir):
            assert _mode(directory) == 0o700, directory

        ctx = make_ctx()
        ctx.config.data_dir = data
        ctx.config.capture_dir = data / "captures"
        ctx.config.download_dir = data / "downloads"
        ctx.config.deliverables_dir = data / "deliverables"
        ctx.audit = AuditLog(data / "audit.jsonl")
        tools = await tools_of(ctx)

        shot = await tools["screenshot"]()
        har = await tools["export_har"]()
        kept = await tools["save_deliverable"](name="out.csv", content="a,b\n")
        ctx.perms.grant("default", parse_origin(page.url), Capability.DOWNLOAD)
        ctx.downloads.on_download(make_download())
        await ctx.downloads.idle()
        ctx.audit.record("probe", {})

        files = [
            Path(shot["image_path"]),
            Path(har["har_path"]),
            Path(kept["path"]),
            data / "audit.jsonl",
            *(data / "downloads").iterdir(),
        ]
        for path in files:
            assert _mode(path) == 0o600, path
        for directory in {p.parent for p in files}:
            assert _mode(directory) == 0o700, directory
    finally:
        os.umask(old)


def test_a11_an_existing_world_readable_data_dir_is_closed(tmp_path):
    data = tmp_path / "old-data"
    data.mkdir(mode=0o755)
    os.chmod(data, 0o755)
    cfg = Config()
    cfg.data_dir = data
    cfg.__post_init__()
    cfg.capture_dir = data / "captures"

    cfg.ensure_dirs()

    assert _mode(data) == 0o700


# -- review of the S4 fixes ----------------------------------------------------------


async def test_a06_with_spaces_on_no_site_is_granted_the_position(tmp_path, monkeypatch):
    """A permission belongs to the origin in every tab; granted for one space, another's
    tab (or the user's) on that site would read the real position."""
    ctx, pa, pb, _ = _two_spaces(tmp_path)

    result = await _emulate_as(ctx, "a", pa, monkeypatch, latitude=1, longitude=2)

    assert result["status"] == "ok" and "not granted" in result["note"]
    assert pa.context.granted == [], "no origin-wide grant"
    assert any(m == "Emulation.setGeolocationOverride" for m, _ in pa.context.cdp_calls)


async def test_a06_letting_go_of_the_browser_takes_the_emulation_with_it(make_ctx, tools_of, page):
    from lyra_browser.context import release_ownership

    ctx = make_ctx()
    emulate = (await tools_of(ctx))["set_emulation"]
    await emulate(latitude=52.5, longitude=13.4, locale="de-DE")

    await release_ownership(ctx, close=False)

    assert page.context.cleared == 1, "the grant goes with the holder"
    later = FakePage("https://start.example/next")
    for observer in ctx.session.page_observers:
        observer(later)
    await asyncio.sleep(0.1)
    assert later.context.cdp_calls == [], "the next holder's tabs are not overridden"


async def test_a09_a_list_too_long_to_show_whole_is_not_asked_about(
    make_ctx, tools_of, page, tmp_path, asked
):
    ctx = make_ctx()
    ctx.config.consent_channel = "elicit"
    files = []
    for i in range(200):
        f = tmp_path / f"resume-{i:03d}-{'x' * 20}.pdf"
        f.write_text("cv")
        files.append(str(f))
    tools = await tools_of(ctx)

    result = await tools["upload_file"](selector="#pick", paths=files)

    assert result["status"] == "needs_approval"
    assert asked == [], "a clipped prompt is never shown: its yes would cover the cut"


async def test_a09_a_same_size_overwrite_after_the_yes_is_not_sent(
    make_ctx, tools_of, page, tmp_path, monkeypatch, asked
):
    ctx = make_ctx()
    ctx.config.consent_channel = "elicit"
    target = tmp_path / "report.txt"
    target.write_text("A" * 64)
    tools = await tools_of(ctx)

    import lyra_browser.tools.forms as forms

    real = forms._identity
    calls = {"n": 0}

    def swapped(paths):
        calls["n"] += 1
        if calls["n"] == 2:
            target.unlink()
            target.write_text("B" * 64)  # same size, another file
        return real(paths)

    monkeypatch.setattr(forms, "_identity", swapped)
    result = await tools["upload_file"](selector="#pick", paths=[str(target)])

    assert result["status"] == "error" and "changed" in result["reason"]


def test_a11_an_operators_existing_download_dir_keeps_its_mode(tmp_path):
    from lyra_browser.private import private_dir

    shared = tmp_path / "team-drop"
    shared.mkdir()
    os.chmod(shared, 0o2775)

    private_dir(shared)

    assert stat.S_IMODE(shared.stat().st_mode) == 0o2775
    made = private_dir(shared / "lyra" / "new")
    assert _mode(made) == 0o700 and _mode(made.parent) == 0o700
