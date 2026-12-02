"""A navigation that never commits: navigate's ``timeout_ms`` and the stop that frees the tab.

The real-browser half is ``scripts/verify_stall_e2e.py``; these pin the replies, the stop
command and the audit on the fake page.
"""

from __future__ import annotations

import json

import pytest

from conftest import FakeRequest, cdp_for
from lyra_browser.native.events import Request as NativeRequest
from lyra_browser.native.page import NativeFrame
from lyra_browser.origin import parse_origin
from lyra_browser.tools import navigation
from lyra_browser.tools.actionable import guard_action
from lyra_browser.tools.pending import PendingNavigation, timed_out
from lyra_browser.tools.reading import Element, Tree, below_viewport

START = "https://start.example/"
SLOW = "https://start.example/slow"


def _audit(ctx) -> list[dict]:
    return [json.loads(line) for line in ctx.config.audit_path.read_text().splitlines() if line]


def _document(page, url: str, frame=None) -> FakeRequest:
    return FakeRequest(url, resource_type="document", frame=frame or page.main_frame)


# -- navigate -------------------------------------------------------------------------


async def test_navigate_that_never_commits_is_stopped_and_named(make_ctx, tools_of, page):
    page.goto_hangs = True
    page.context.new_cdp_session = cdp_for
    ctx = make_ctx()
    tools = await tools_of(ctx)

    result = await tools["navigate"](url=SLOW, timeout_ms=2000)

    assert result["status"] == "timeout"
    assert result["pending_url"] == SLOW
    assert result["url"] == START, "the tab stays on the page it was on"
    assert result["stopped"] is True
    assert "2000ms" in result["hint"] and "larger timeout_ms" in result["hint"]
    assert ("cdp", "Page.stopLoading") in page.calls
    statuses = [(e["tool"], e["status"]) for e in _audit(ctx)]
    assert ("navigate", "pending_navigation") in statuses
    assert statuses[-1] == ("navigate", "timeout")


async def test_a_stop_that_fails_is_said_and_not_claimed(make_ctx, tools_of, page):
    page.goto_hangs = True
    page.stop_fails = True
    page.context.new_cdp_session = cdp_for
    tools = await tools_of(make_ctx())

    result = await tools["navigate"](url=SLOW, timeout_ms=2000)

    assert result["status"] == "timeout"
    assert result["pending_url"] == SLOW
    assert result["stopped"] is False
    assert "could not be stopped" in result["hint"]


async def test_no_cdp_at_all_is_a_stop_that_failed(make_ctx, tools_of, page, monkeypatch):
    from conftest import FakeBrowserContext

    page.goto_hangs = True
    # A context with no DevTools session at all (the fake offers one by default).
    monkeypatch.delattr(FakeBrowserContext, "new_cdp_session")
    tools = await tools_of(make_ctx())

    result = await tools["navigate"](url=SLOW, timeout_ms=2000)

    assert (result["status"], result["stopped"]) == ("timeout", False)


async def test_a_page_that_arrived_but_never_reached_wait_until_has_no_pending_url(
    make_ctx, tools_of, page
):
    async def arrives_then_stalls(url, wait_until=None, timeout=None):
        page.url = url
        raise TimeoutError(f"Page.goto: Timeout {timeout:g}ms exceeded.")

    page.goto = arrives_then_stalls
    tools = await tools_of(make_ctx())

    result = await tools["navigate"](url=SLOW, wait_until="networkidle", timeout_ms=1500)

    assert result["status"] == "timeout"
    assert result["url"] == SLOW
    assert "pending_url" not in result
    assert "networkidle" in result["hint"]


@pytest.mark.parametrize(
    ("asked", "given"),
    [(None, navigation.NAVIGATE_TIMEOUT_MS), (0, 1), (10**7, navigation.MAX_NAVIGATE_TIMEOUT_MS)],
)
async def test_navigate_hands_the_driver_a_bounded_timeout(make_ctx, tools_of, page, asked, given):
    seen: list = []

    async def goto(url, wait_until=None, timeout=None):
        seen.append(timeout)
        page.url = url

    page.goto = goto
    tools = await tools_of(make_ctx())
    kwargs = {} if asked is None else {"timeout_ms": asked}

    result = await tools["navigate"](url=SLOW, **kwargs)

    assert result["status"] == "ok"
    assert seen == [given]


# -- an action that started one ------------------------------------------------------


async def test_an_action_timeout_stops_the_navigation_it_started(make_ctx, page):
    page.context.new_cdp_session = cdp_for
    ctx = make_ctx()
    origin = parse_origin(page.url)

    async with guard_action(
        ctx, [], tool="click", selector="#go", page=page, origin=origin, timeout_ms=3000
    ) as done:
        page.emit("request", _document(page, SLOW))
        raise TimeoutError("Locator.click: Timeout 3000ms exceeded.")

    result = done.result
    assert result["status"] == "timeout"
    assert result["pending_url"] == SLOW
    assert result["stopped"] is True
    assert "Do not click again" in result["hint"], "the click landed: a retry is not harmless"
    assert "form" in result["hint"], "an action may have sent a form: say how to repeat it"
    assert ("cdp", "Page.stopLoading") in page.calls
    assert not page.listeners.get("request"), "the watch is removed with the action"


async def test_an_action_timeout_without_a_navigation_is_left_as_it_was(make_ctx, page):
    page.context.new_cdp_session = cdp_for
    ctx = make_ctx()

    async with guard_action(
        ctx, [], tool="click", selector="#go", page=page, origin=parse_origin(page.url)
    ) as done:
        raise TimeoutError("Locator.click: Timeout 10000ms exceeded.")

    assert done.result["status"] == "timeout"
    assert "pending_url" not in done.result
    assert ("cdp", "Page.stopLoading") not in page.calls


# -- what counts as pending ----------------------------------------------------------


def test_only_a_main_frame_document_is_watched(page):
    watch = PendingNavigation(page).start()
    page.emit("request", FakeRequest(START + "api", resource_type="fetch"))
    page.emit("request", _document(page, START + "frame", frame=object()))
    assert watch.pending() == ""
    page.emit("request", _document(page, SLOW))
    assert watch.pending() == SLOW
    watch.stop()
    assert not page.listeners.get("request")


def test_a_navigation_that_committed_is_not_pending(page):
    watch = PendingNavigation(page).start()
    page.emit("request", _document(page, SLOW + "#part"))
    page.url = SLOW
    assert watch.pending() == "", "the fragment does not make it another document"


def test_a_request_with_no_frame_is_not_ours(page):
    class Worker:
        url = SLOW

        def is_navigation_request(self):
            return True

        @property
        def frame(self):
            raise ValueError("Service Worker requests do not have an associated frame")

    watch = PendingNavigation(page).start()
    page.emit("request", Worker())
    assert watch.pending() == ""


def test_a_timeout_is_known_by_its_class_name():
    driver_timeout = type("TimeoutError", (Exception,), {})("Timeout 1ms exceeded.")
    assert timed_out(driver_timeout)
    assert timed_out(TimeoutError())
    assert not timed_out(RuntimeError("net::ERR_NAME_NOT_RESOLVED"))


# -- the native driver's request and frame ---------------------------------------------


def test_native_request_says_whether_it_navigates_and_which_frame():
    page = object()
    navigation_params = {
        "requestId": "L1",
        "loaderId": "L1",
        "type": "Document",
        "frameId": "F1",
        "request": {"url": SLOW},
    }
    request = NativeRequest(navigation_params, page)
    assert request.is_navigation_request()
    assert request.frame == NativeFrame(page, "F1")
    assert request.frame != NativeFrame(page, "F2")
    assert request.frame != NativeFrame(object(), "F1")

    subresource = NativeRequest(
        {"requestId": "7", "loaderId": "L1", "type": "Script", "frameId": "F1"}, page
    )
    assert not subresource.is_navigation_request()
    with pytest.raises(ValueError):
        _ = NativeRequest({"requestId": "8"}, page).frame


# -- read_page(scope="viewport") ----------------------------------------------------------


def test_below_viewport_counts_only_what_lies_under_it():
    on = Element("link", "on", in_view=True, box=(0, 10, 50, 30))
    above = Element("link", "above", in_view=False, box=(0, -200, 50, -180))
    beside = Element("link", "beside", in_view=False, box=(2000, 10, 2050, 30))
    under = Element("link", "under", in_view=False, box=(0, 900, 50, 920))
    unmeasured = Element("link", "unmeasured", in_view=False)
    tree = Tree([on, above, beside, under, unmeasured], in_viewport=1)
    assert below_viewport(tree, 800) == 1


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"scope": "viewport"}, 'needs mode="tree"'),
        ({"mode": "tree", "scope": "nearby"}, "scope must be"),
    ],
)
async def test_read_page_refuses_a_scope_it_cannot_apply(make_ctx, tools_of, kwargs, reason):
    tools = await tools_of(make_ctx())
    result = await tools["read_page"](**kwargs)
    assert result["status"] == "error"
    assert reason in result["reason"]
