"""The native tree snapshot's boxes and hrefs, taken from one DOM snapshot per session.

A real browser compares the result with the per-node path and with Playwright
(``scripts/verify_native_parity_e2e.py``, ``scripts/measure_tree_latency.py``); these pin
how a snapshot reply is read, what falls back to a per-node call, and the collector pause.
"""

from __future__ import annotations

import asyncio
import gc
import json

import pytest

from lyra_browser.native import connection, snapshot
from lyra_browser.native.errors import ProtocolError
from lyra_browser.native.frames import FrameRef

MAIN = FrameRef("MAIN", "PAGE")


def _ax(node_id: int, role: str, backend: int | None, *, name: str = "", children=(), **extra):
    node = {"nodeId": str(node_id), "role": {"value": role}, "childIds": [str(c) for c in children]}
    if backend is not None:
        node["backendDOMNodeId"] = backend
    if name:
        node["name"] = {"value": name}
    node.update(extra)
    return node


def _tree() -> list[dict]:
    nodes = [
        _ax(1, "RootWebArea", 1, children=(2, 3, 4, 5, 7)),
        _ax(2, "link", 10, name="Home", children=(8,)),
        _ax(
            3,
            "button",
            11,
            name="Save",
            properties=[{"name": "disabled", "value": {"value": True}}],
        ),
        _ax(4, "textbox", 12, name="Qty", children=(6,)),
        _ax(5, "button", 98, name="Play"),  # a control inside a user-agent shadow root
        _ax(6, "generic", 99),  # the text field's inner editor
        _ax(7, "link", 13, name="Far"),
        _ax(8, "StaticText", 20, name="Home"),
    ]
    for node in nodes[1:]:
        parent = next(n for n in nodes if node["nodeId"] in n["childIds"])
        node["parentId"] = parent["nodeId"]
    return nodes


def _dom_snapshot(*, scroll_y: float = 100.0, frame_id: str = "MAIN") -> dict:
    strings = [frame_id, "href", "/home", "class", "x", "/far?a=1&b=2"]
    return {
        "strings": strings,
        "documents": [
            {"frameId": 4, "nodes": {"backendNodeId": [7]}, "layout": {}},  # another frame's
            {
                "frameId": 0,
                "scrollOffsetX": 0,
                "scrollOffsetY": scroll_y,
                "nodes": {
                    "backendNodeId": [1, 10, 11, 12, 13, 20],
                    "attributes": [[], [3, 4, 1, 2], [], [], [1, 5], []],
                },
                "layout": {
                    "nodeIndex": [0, 1, 2, 3, 4, 1, 5],
                    "bounds": [
                        [0, 0, 1280, 3000],
                        [8, 108, 40, 20],
                        [8, 140, 60, 22],
                        [8, 170, 185, 21],
                        [8, 2108, 30, 20],
                        [999, 999, 5, 5],  # a later fragment of the link: the first wins
                        [10, 110, 30, 16],
                    ],
                },
            },
        ],
    }


class _Frames:
    def is_out_of_process(self, _frame_id: str) -> bool:
        return False

    async def frame_origin(self, _frame: FrameRef) -> tuple[float, float]:
        return 0.0, 0.0


class _Page:
    def __init__(self, dom: dict | None) -> None:
        self._dom = dom
        self._frame_map = _Frames()
        self._refs: dict = {}
        self._ids: dict = {}
        self.sent: list[tuple[str, dict]] = []

    def _ref_for(self, frame_id: str, backend: int, prefix: str) -> str:
        key = (frame_id, backend)
        if key not in self._ids:
            self._ids[key] = f"{prefix}e{len(self._ids) + 1}"
        return self._ids[key]

    async def _send_on(self, session: str, method: str, params: dict | None = None, **_kw):
        self.sent.append((method, params or {}))
        if method == "Accessibility.getFullAXTree":
            return {"nodes": _tree()}
        if method == "DOMSnapshot.captureSnapshot":
            if self._dom is None:
                raise ProtocolError("DOMSnapshot.captureSnapshot", "not available")
            return self._dom
        if method == "DOM.getContentQuads":
            x, y = {98: (300, 50), 10: (8, 8), 11: (8, 40), 12: (8, 70), 13: (8, 2008)}.get(
                params["backendNodeId"], (1, 1)
            )
            return {"quads": [[x, y, x + 20, y, x + 20, y + 10, x, y + 10]]}
        if method == "DOM.describeNode":
            href = {10: "/home", 13: "/far?a=1&b=2"}.get(params["backendNodeId"])
            return {"node": {"attributes": ["href", href] if href else []}}
        raise AssertionError(f"unexpected {method}")


def _methods(page: _Page) -> list[str]:
    return [method for method, _params in page.sent]


async def test_boxes_and_hrefs_come_from_the_snapshot_with_the_scroll_taken_off():
    page = _Page(_dom_snapshot(scroll_y=100))
    raw = await snapshot.aria_snapshot(page, MAIN, None, refs=True, boxes=True)
    lines = raw.splitlines()
    assert lines[0] == '- link "Home" [ref=e1] [box=8,8,40,20]'
    assert lines[1] == "  - /url: /home"
    assert lines[3] == '- button "Save" [disabled] [ref=e2] [box=8,40,60,22]'
    assert lines[4] == '- textbox "Qty" [ref=e3] [box=8,70,185,21]'
    assert '- link "Far" [ref=e6] [box=8,2008,30,20]' in lines
    assert "  - /url: /far?a=1&b=2" in lines
    # One snapshot and one tree; per-node calls only for what the snapshot cannot have.
    assert _methods(page).count("DOMSnapshot.captureSnapshot") == 1
    assert _methods(page).count("Accessibility.getFullAXTree") == 1
    asked = [p["backendNodeId"] for m, p in page.sent if m == "DOM.getContentQuads"]
    assert asked == [98]
    assert "DOM.describeNode" not in _methods(page)
    assert page._refs["e1"] == ("MAIN", 10)


async def test_a_text_fields_inner_editor_takes_its_hosts_box_and_keeps_its_ref():
    page = _Page(_dom_snapshot(scroll_y=0))
    raw = await snapshot.aria_snapshot(page, MAIN, None, refs=True, boxes=True)
    # The generic sits under the textbox: same box, and it is numbered where it always was.
    assert "  - generic [ref=e4] [box=8,170,185,21]" in raw.splitlines()
    assert '- button "Play" [ref=e5] [box=300,50,20,10]' in raw.splitlines()


async def test_without_a_snapshot_every_box_and_href_is_asked_per_node():
    page = _Page(None)
    raw = await snapshot.aria_snapshot(page, MAIN, None, refs=True, boxes=True)
    lines = raw.splitlines()
    assert lines[0] == '- link "Home" [ref=e1] [box=8,8,20,10]'
    assert lines[1] == "  - /url: /home"
    asked = sorted(p["backendNodeId"] for m, p in page.sent if m == "DOM.getContentQuads")
    assert asked == [10, 11, 12, 13, 98, 99]
    assert _methods(page).count("DOM.describeNode") == 2


async def test_a_snapshot_without_the_frames_document_falls_back_too():
    page = _Page(_dom_snapshot(frame_id="OTHER"))
    raw = await snapshot.aria_snapshot(page, MAIN, None, refs=True, boxes=True)
    assert raw.splitlines()[0] == '- link "Home" [ref=e1] [box=8,8,20,10]'
    assert "DOM.getContentQuads" in _methods(page)


async def test_one_snapshot_per_session_per_read():
    page = _Page(_dom_snapshot())
    builder = snapshot._Builder(page, refs=True, boxes=True, depth=None)
    first = builder._layout_of("PAGE")
    assert builder._layout_of("PAGE") is first
    assert builder._layout_of("OOPIF") is not first
    await first
    await builder._layout_of("OOPIF")
    assert _methods(page).count("DOMSnapshot.captureSnapshot") == 2


def test_the_document_reader_skips_what_it_cannot_place():
    doc = snapshot._Document.of(_dom_snapshot(scroll_y=0), "MAIN")
    assert doc is not None
    assert doc.has(10) and not doc.has(99)
    assert doc.box(99) is None
    assert doc.box(20) == (10.0, 110.0, 30.0, 16.0)
    assert doc.attribute(10, "class") == "x" and doc.attribute(10, "href") == "/home"
    assert doc.attribute(11, "href") is None and doc.attribute(99, "href") is None
    empty = {
        "strings": ["MAIN"],
        "documents": [
            {
                "frameId": 0,
                "layout": {"nodeIndex": [0], "bounds": [[5, 5, 0, 10]]},
                "nodes": {"backendNodeId": [3]},
            }
        ],
    }
    flat = snapshot._Document.of(empty, "MAIN")
    assert flat is not None and flat.box(3) is None  # zero width: no box, so no ref
    assert snapshot._Document.of(None, "MAIN") is None
    assert snapshot._Document.of({"strings": [], "documents": [{"frameId": 5}]}, "MAIN") is None


def test_states_take_the_first_property_of_a_name():
    node = {
        "properties": [
            {"name": "checked", "value": {"value": "true"}},
            {"name": "checked", "value": {"value": "false"}},
            {"name": "focusable", "value": {"value": True}},
            {"name": "level", "value": {"value": 2}},
        ]
    }
    assert snapshot._states(node) == ["checked", "level=2"]


async def test_the_walk_prints_in_document_order_at_each_depth():
    page = _Page(_dom_snapshot())
    raw = await snapshot.aria_snapshot(page, MAIN, None, refs=False, boxes=False)
    assert raw.splitlines() == [
        '- link "Home"',
        "  - /url: /home",
        '  - text "Home"',
        '- button "Save" [disabled]',
        '- textbox "Qty"',
        "  - generic",
        '- button "Play"',
        '- link "Far"',
        "  - /url: /far?a=1&b=2",
    ]
    limited = await snapshot.aria_snapshot(page, MAIN, None, refs=False, boxes=False, depth=0)
    assert '  - text "Home"' not in limited.splitlines()


def test_the_collector_pause_is_counted_and_restores_what_it_found():
    assert gc.isenabled()
    with snapshot._collector_paused():
        assert not gc.isenabled()
        with snapshot._collector_paused():
            assert not gc.isenabled()
        assert not gc.isenabled()  # the outer read still holds it
    assert gc.isenabled()
    gc.disable()
    try:
        with snapshot._collector_paused():
            assert not gc.isenabled()
        assert not gc.isenabled()  # someone else turned it off: left off
    finally:
        gc.enable()


@pytest.mark.parametrize("size", [10, connection._LARGE + 10])
def test_replies_parse_the_same_whatever_their_size(size):
    message = json.dumps({"id": 1, "result": {"pad": "x" * size}})
    assert connection._loads(message) == json.loads(message)
    assert gc.isenabled()


async def test_a_node_in_the_document_without_a_layout_object_is_asked_per_node():
    dom = _dom_snapshot(scroll_y=0)
    doc = dom["documents"][1]
    # The button (index 2) loses its layout entry, as a `display: contents` box does.
    doc["layout"] = {
        "nodeIndex": [i for i in doc["layout"]["nodeIndex"] if i != 2],
        "bounds": [
            b
            for i, b in zip(doc["layout"]["nodeIndex"], doc["layout"]["bounds"], strict=True)
            if i != 2
        ],
    }
    page = _Page(dom)
    raw = await snapshot.aria_snapshot(page, MAIN, None, refs=True, boxes=True)
    assert '- button "Save" [disabled] [ref=e2] [box=8,40,20,10]' in raw.splitlines()
    asked = sorted(p["backendNodeId"] for m, p in page.sent if m == "DOM.getContentQuads")
    assert asked == [11, 98]


async def test_a_failed_accessibility_read_leaves_no_layout_request_behind():
    class Failing(_Page):
        async def _send_on(self, session, method, params=None, **kw):
            if method == "Accessibility.getFullAXTree":
                raise ProtocolError(method, "gone")
            if method == "DOMSnapshot.captureSnapshot":
                await asyncio.sleep(10)
            return await super()._send_on(session, method, params, **kw)

    page = Failing(_dom_snapshot())
    builder = snapshot._Builder(page, refs=True, boxes=True, depth=None)
    assert await builder.frame(MAIN, None, "", 0) == []
    pending = list(builder._layouts.values())
    builder.close()
    await asyncio.sleep(0)
    assert pending and all(f.cancelled() for f in pending)
