"""With spaces on, the console and network log is read per space.

Each entry belongs to the space that owns the tab it came from; a read names its viewer
and gets that space's entries only, by id too. The real-browser half (two MCP sessions
on one server) is in scripts/verify_spaces_e2e.py.
"""

from __future__ import annotations

from conftest import FakeConsoleMessage, FakePage, FakeRequest, FakeResponse
from lyra_browser.devtools import ALL, DevtoolsRecorder
from lyra_browser.spaces import CALLER


def _three() -> tuple[DevtoolsRecorder, FakePage, FakePage, FakePage, dict]:
    """A recorder over A's tab, B's tab and a tab of the user's (no space)."""
    pa, pb, pu = FakePage("https://a.example/"), FakePage("https://b.example/"), FakePage()
    owners = {id(pa): "a", id(pb): "b"}
    recorder = DevtoolsRecorder()
    recorder.owner_of = lambda page: owners.get(id(page))
    for page in (pa, pb, pu):
        recorder.attach(page)
    return recorder, pa, pb, pu, owners


def _request(page: FakePage, url: str, status: int = 200) -> FakeRequest:
    request = FakeRequest(url)
    page.emit("request", request)
    page.emit("response", FakeResponse(request, status))
    page.emit("requestfinished", request)
    return request


def _urls(out: dict) -> list[str]:
    return [row["url"] for row in out["entries"]]


def test_each_space_reads_only_its_own_tabs_requests():
    recorder, pa, pb, pu, _ = _three()
    _request(pa, "https://a.example/api")
    _request(pb, "https://b.example/api", 500)
    _request(pu, "https://user.example/mail")

    assert _urls(recorder.network(viewer="a")) == ["https://a.example/api"]
    assert _urls(recorder.network(viewer="b")) == ["https://b.example/api"]
    # Spaces off: everything, as before.
    assert len(recorder.network()["entries"]) == 3
    # The user's tab is nobody's.
    for viewer in ("a", "b"):
        assert not any("user.example" in u for u in _urls(recorder.network(viewer=viewer)))
    assert recorder.counts("a") == {
        "requests": 1,
        "failed": 0,
        "http_errors": 0,
        "console_errors": 0,
    }
    assert recorder.counts("b")["http_errors"] == 1


def test_another_spaces_request_id_does_not_exist():
    recorder, pa, pb, _, _ = _three()
    _request(pa, "https://a.example/api")
    a_id = recorder.network(viewer="a")["entries"][0]["id"]

    assert recorder.entry(a_id, "a") is not None
    assert recorder.entry(a_id, "b") is None
    assert recorder.entry(a_id) is not None  # spaces off
    assert [e.id for e in recorder.network_entries("b")] == []
    assert [e.id for e in recorder.network_entries("a")] == [a_id]


def test_a_tab_owned_only_later_is_read_by_its_owner():
    """A popup's first requests arrive before the popup is adopted by its space."""
    recorder, _, _, _, owners = _three()
    popup = FakePage("https://a.example/popup")
    recorder.attach(popup)
    _request(popup, "https://a.example/popup-first")
    assert _urls(recorder.network(viewer="a")) == []

    owners[id(popup)] = "a"
    assert _urls(recorder.network(viewer="a")) == ["https://a.example/popup-first"]
    assert _urls(recorder.network(viewer="b")) == []


def test_console_capture_is_switched_per_space():
    recorder, pa, pb, _, _ = _three()
    added = recorder.set_console(True, [pa], viewer="a")

    assert added == 1
    assert "console" in pa.listeners and "console" not in pb.listeners, (
        "turning it on for A must not send Runtime.enable to B's tab"
    )
    assert recorder.console_on_for("a") and not recorder.console_on_for("b")
    assert not recorder.console_enabled

    pa.emit("console", FakeConsoleMessage("from A"))
    assert [r["text"] for r in recorder.console(viewer="a")["entries"]] == ["from A"]
    assert recorder.console(viewer="b")["entries"] == []

    recorder.set_console(False, [pa], viewer="a")
    assert not pa.listeners.get("console")


def test_a_new_tab_of_a_space_with_capture_on_is_subscribed():
    recorder, _, _, _, owners = _three()
    recorder.set_console(True, [], viewer="a")
    born_owned = FakePage("https://a.example/next")
    owners[id(born_owned)] = "a"
    recorder.attach(born_owned)
    assert "console" in born_owned.listeners

    adopted_late = FakePage("https://a.example/popup")
    recorder.attach(adopted_late)
    assert "console" not in adopted_late.listeners
    owners[id(adopted_late)] = "a"
    recorder.ensure_console("a", [adopted_late])
    assert "console" in adopted_late.listeners
    recorder.ensure_console("b", [FakePage()])  # B never turned it on: nothing happens


def test_what_the_bounded_log_let_go_is_counted_per_space():
    recorder = DevtoolsRecorder(network_limit=2)
    pa, pb = FakePage(), FakePage()
    owners = {id(pa): "a", id(pb): "b"}
    recorder.owner_of = lambda page: owners.get(id(page))
    recorder.attach(pa)
    recorder.attach(pb)
    _request(pa, "https://a.example/1")
    _request(pb, "https://b.example/1")
    _request(pb, "https://b.example/2")

    assert recorder.network(viewer="a")["dropped"] == 1
    assert recorder.network(viewer="b")["dropped"] == 0
    assert recorder.network(viewer=ALL)["dropped"] == 1


async def test_the_tools_read_the_callers_log_only(tmp_path, page, tools_of, monkeypatch):
    import lyra_browser.context as context
    from test_spaces import _spaces_ctx

    ctx = _spaces_ctx(tmp_path, page)
    tools = await tools_of(ctx)
    page.is_closed = lambda: False
    a = ctx.spaces.get_or_create("a")
    a.pages.append(page)
    ctx.devtools.attach(page)
    _request(page, "https://start.example/api")

    # The tools name the caller's space from its MCP session, as a real call would.
    monkeypatch.setattr(context, "_live_session_id", lambda: "a")
    mine = await tools["network_requests"]()
    assert mine["status"] == "ok" and len(mine["entries"]) == 1
    a_id = mine["entries"][0]["id"]
    # (its "status" is the HTTP status: summary() fills it in)
    assert (await tools["network_request"](id=a_id)).get("id") == a_id
    har = await tools["export_har"]()
    assert har["status"] == "ok" and har["entries"] == 1
    assert CALLER.get() == "a"

    monkeypatch.setattr(context, "_live_session_id", lambda: "b")
    theirs = await tools["network_requests"]()
    assert theirs["status"] == "ok" and theirs["entries"] == []
    assert theirs["counts"]["requests"] == 0
    assert (await tools["network_request"](id=a_id))["status"] == "not_found"
    har = await tools["export_har"]()
    assert har["status"] == "ok" and har["entries"] == 0
    console = await tools["console_messages"](capture=True)
    assert console["capture"] is True
    assert "console" not in page.listeners, "B's switch must not reach A's tab"
    monkeypatch.setattr(context, "_live_session_id", lambda: "a")
    assert (await tools["console_messages"]())["capture"] is False, "and A's is still off"
