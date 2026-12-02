"""``aria_snapshot``: Chrome's accessibility tree, written the way Playwright writes its own.

``read_page(mode="tree")`` reads Playwright's ``aria_snapshot(mode="ai", boxes=True)``
through ``tools.reading.compact_snapshot``. This produces the same text from
``Accessibility.getFullAXTree``, frame by frame (an out-of-process iframe through its own
session), so the reader does not change:

    - button "Save" [disabled] [ref=e12] [box=964,128,46,22]
    - link "Home" [ref=e3] [box=8,8,40,20]
      - /url: /home
    - iframe [ref=e31] [box=269,337,404,124]
      - button "Inner" [ref=f1e2] [box=8,8,120,22]

- Roles are Chrome's computed ARIA roles; the few internal ones it adds are mapped back
  (``MenuListOption`` is an ``option``, ``StaticText`` a ``text``) or skipped.
- ``box`` is the element's content box in its own frame's viewport (CSS pixels), as
  Playwright gives it; ``compact_snapshot`` adds the frame offsets itself.
- A ref goes to every rendered node with a non-empty box, ``e<n>`` in the top frame and
  ``f<k>e<n>`` in the k-th frame met. The same element keeps its ref across snapshots of
  one document, as Playwright's do (a region read hands out the refs the whole page did).
  Only the latest snapshot's refs resolve: taking one replaces the page's ref table.

Measured in the phase-0 spike: 324 of 324 listed elements matched Playwright's (role,
name, states, href) on a page with forms, a same-site and a cross-site iframe, an open
shadow root, Korean text and a 300-button list.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
from typing import TYPE_CHECKING

from .errors import ProtocolError

if TYPE_CHECKING:
    from .frames import FrameRef
    from .page import NativePage

# Chrome's internal roles, mapped to what Playwright prints, or None to print nothing
# (the children are kept, one level up).
_ROLE_MAP: dict[str, str | None] = {
    "MenuListOption": "option",
    "MenuListPopup": None,
    "RootWebArea": None,
    "WebArea": None,
    "StaticText": "text",
    "InlineTextBox": None,
    "LineBreak": None,
    "LabelText": None,
    "DisclosureTriangle": "group",
    "Iframe": "iframe",
    "IframePresentational": "iframe",
    "image": "img",
    "generic": "generic",
    "none": None,
    "ListMarker": None,
}
# Nodes that get neither a ref nor a box: text runs, and wrappers nobody acts on.
_NO_REF = frozenset({"text"})
_STATES = ("checked", "disabled", "expanded", "pressed", "selected", "level")


def _prop(node: dict, name: str):
    for prop in node.get("properties", ()):
        if prop.get("name") == name:
            return (prop.get("value") or {}).get("value")
    return None


_STATE_NAMES = frozenset(_STATES)


def _states(node: dict) -> list[str]:
    # One pass over the properties (a long page has thousands of printed nodes); the first
    # property of a name wins, as in _prop.
    found: dict[str, object] = {}
    for prop in node.get("properties", ()):
        name = prop.get("name")
        if name in _STATE_NAMES and name not in found:
            found[name] = (prop.get("value") or {}).get("value")
    out = []
    for state in _STATES:
        value = found.get(state)
        if value is None or value is False or value == "false":
            continue
        out.append(state if value is True or value == "true" else f"{state}={value}")
    return out


class _Builder:
    def __init__(self, page: NativePage, *, refs: bool, boxes: bool, depth: int | None) -> None:
        self._page = page
        self._refs = refs
        self._boxes = boxes
        self._depth = depth
        self.table: dict[str, tuple[str, int]] = {}
        # One DOM snapshot per session per read: a session's same-process child frames
        # are documents of the same snapshot (see _layout).
        self._layouts: dict[str, asyncio.Future] = {}

    async def frame(
        self, frame: FrameRef, root_backend: int | None, prefix: str, indent: int
    ) -> list[str]:
        page = self._page
        params = {} if page._frame_map.is_out_of_process(frame.id) else {"frameId": frame.id}
        # The layout snapshot goes out with the accessibility tree, not after it.
        layout = self._layout_of(frame.session)
        try:
            nodes = (await page._send_on(frame.session, "Accessibility.getFullAXTree", params)).get(
                "nodes", []
            )
        except ProtocolError:
            return []
        if not nodes:
            return []
        by_id = {n["nodeId"]: n for n in nodes}
        root = None
        if root_backend is not None:
            root = next((n for n in nodes if n.get("backendDOMNodeId") == root_backend), None)
        if root is None:
            root = next((n for n in nodes if "parentId" not in n), nodes[0])

        # Pass 1: which nodes print, at which depth.
        printed: list[tuple[dict, str, int]] = []

        # Depth first, in document order, without recursion (a long page nests deep).
        limit = self._depth
        stack: list[tuple[dict, int]] = [(root, indent)]
        while stack:
            node, depth = stack.pop()
            role = node.get("role", {}).get("value", "")
            mapped = _ROLE_MAP.get(role, role)
            below = depth
            if not node.get("ignored") and mapped:
                printed.append((node, mapped, depth))
                below = depth + 1
            if mapped == "iframe" or (limit is not None and below - indent > limit):
                continue
            children = [by_id.get(child_id) for child_id in node.get("childIds", ())]
            stack.extend((child, below) for child in reversed(children) if child is not None)

        # Pass 2: boxes and hrefs, from the layout snapshot when there is one.
        boxed = [(n, r) for n, r, _d in printed if r not in _NO_REF and n.get("backendDOMNodeId")]
        links = [n for n, role, _d in printed if role == "link" and n.get("backendDOMNodeId")]
        doc = _Document.of(await layout, frame.id)
        if doc is None:
            box_of, href_of = await self._per_node(frame, [n for n, _r in boxed], links)
        else:
            box_of, href_of = {}, {}
            ask_boxes: list[dict] = []
            for node, role in boxed:
                backend = node["backendDOMNodeId"]
                if doc.laid_out(backend):
                    box_of[id(node)] = doc.box(backend)
                elif doc.has(backend):
                    # In the document but with no layout object of its own: a box with
                    # `display: contents` (MDN's table cells), whose quads are its
                    # children's. DOM.getContentQuads gives those; the snapshot cannot.
                    ask_boxes.append(node)
                elif role == "generic":
                    # A user-agent shadow node (a text field's inner editor): the snapshot
                    # leaves those out. Nothing lists a generic; it takes its host's box so
                    # it keeps the ref it always had, and the refs after it keep theirs.
                    box_of[id(node)] = _host_box(node, by_id, doc)
                else:
                    ask_boxes.append(node)  # a control inside one (a video's buttons, say)
            ask_links = [n for n in links if not doc.has(n["backendDOMNodeId"])]
            for node in links:
                if doc.has(node["backendDOMNodeId"]):
                    href_of[id(node)] = doc.attribute(node["backendDOMNodeId"], "href")
            if ask_boxes or ask_links:
                more_boxes, more_hrefs = await self._per_node(frame, ask_boxes, ask_links)
                box_of.update(more_boxes)
                href_of.update(more_hrefs)

        lines: list[str] = []
        for node, role, depth in printed:
            name = (node.get("name") or {}).get("value", "") or ""
            if role == "iframe":
                name = ""  # Playwright names a frame by its content, not its title
            attrs = _states(node)
            box = box_of.get(id(node))
            backend = node.get("backendDOMNodeId")
            if box is not None:
                if self._refs:
                    ref = page._ref_for(frame.id, backend, prefix)
                    attrs.append(f"ref={ref}")
                    self.table[ref] = (frame.id, backend)
                if self._boxes:
                    attrs.append("box=" + ",".join(str(round(v)) for v in box))
            key = role + (f" {json.dumps(str(name), ensure_ascii=False)}" if name else "")
            key += "".join(f" [{a}]" for a in attrs)
            lines.append(f"{'  ' * depth}- {key}")
            url = href_of.get(id(node)) or _prop(node, "url")
            if role == "link" and url:
                lines.append(f"{'  ' * (depth + 1)}- /url: {url}")
            if role == "iframe" and backend:
                lines.extend(await self._child_frame(frame, backend, depth + 1))
        return lines

    def close(self) -> None:
        """Settle the layout requests: one a failed accessibility read never awaited is
        cancelled, and an error nobody read is read here, not logged as lost."""
        for future in self._layouts.values():
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    def _layout_of(self, session: str) -> asyncio.Future:
        """The session's layout snapshot, requested once per read."""
        if session not in self._layouts:
            self._layouts[session] = asyncio.ensure_future(self._capture(session))
        return self._layouts[session]

    async def _capture(self, session: str) -> dict | None:
        """``DOMSnapshot.captureSnapshot``: every rendered node's layout box and every
        element's attributes, for each document of the session, in one round trip."""
        try:
            return await self._page._send_on(
                session, "DOMSnapshot.captureSnapshot", {"computedStyles": []}
            )
        except ProtocolError:
            return None

    async def _per_node(
        self, frame: FrameRef, boxed: list[dict], links: list[dict]
    ) -> tuple[dict[int, tuple[float, float, float, float] | None], dict[int, str | None]]:
        """Boxes and hrefs one DevTools call per node: the way when no snapshot came back."""
        origin = await self._page._frame_map.frame_origin(frame)
        quads, hrefs = await asyncio.gather(
            asyncio.gather(*(self._box(frame, n["backendDOMNodeId"], origin) for n in boxed)),
            asyncio.gather(*(self._href(frame, n["backendDOMNodeId"]) for n in links)),
        )
        return (
            {id(n): q for n, q in zip(boxed, quads, strict=True)},
            {id(n): h for n, h in zip(links, hrefs, strict=True)},
        )

    async def _child_frame(self, frame: FrameRef, backend: int, indent: int) -> list[str]:
        page = self._page
        try:
            node = (
                await page._send_on(frame.session, "DOM.describeNode", {"backendNodeId": backend})
            )["node"]
        except ProtocolError:
            return []
        child_id = node.get("frameId")
        if not child_id:
            return []
        return await self.frame(page._frame(child_id), None, page._frame_prefix(child_id), indent)

    async def _href(self, frame: FrameRef, backend: int) -> str | None:
        """A link's ``href`` as written, which is what Playwright prints (Chrome's tree has
        the resolved URL)."""
        try:
            node = (
                await self._page._send_on(
                    frame.session, "DOM.describeNode", {"backendNodeId": backend}
                )
            )["node"]
        except ProtocolError:
            return None
        attrs = node.get("attributes") or []
        for name, value in zip(attrs[0::2], attrs[1::2], strict=False):
            if name == "href":
                return value
        return None

    async def _box(
        self, frame: FrameRef, backend: int, origin: tuple[float, float]
    ) -> tuple[float, float, float, float] | None:
        try:
            quads = (
                await self._page._send_on(
                    frame.session, "DOM.getContentQuads", {"backendNodeId": backend}
                )
            ).get("quads", [])
        except ProtocolError:
            return None
        if not quads:
            return None
        xs = quads[0][0::2]
        ys = quads[0][1::2]
        x, y = min(xs), min(ys)
        width, height = max(xs) - x, max(ys) - y
        if width <= 0 or height <= 0:
            return None
        return x - origin[0], y - origin[1], width, height


def _host_box(node: dict, by_id: dict, doc: _Document) -> tuple[float, float, float, float] | None:
    """The box of the nearest accessibility ancestor the layout snapshot has."""
    seen = 0
    parent = by_id.get(node.get("parentId"))
    while parent is not None and seen < 64:
        backend = parent.get("backendDOMNodeId")
        if backend is not None and doc.has(backend):
            return doc.box(backend)
        parent = by_id.get(parent.get("parentId"))
        seen += 1
    return None


class _Document:
    """One document of a ``DOMSnapshot.captureSnapshot`` reply, looked up by backend id."""

    def __init__(self, doc: dict, strings: list[str]) -> None:
        self._strings = strings
        nodes = doc.get("nodes") or {}
        self._index = {b: i for i, b in enumerate(nodes.get("backendNodeId") or ())}
        self._attributes = nodes.get("attributes") or []
        self._scroll = (float(doc.get("scrollOffsetX") or 0), float(doc.get("scrollOffsetY") or 0))
        layout = doc.get("layout") or {}
        self._bounds: dict[int, list[float]] = {}
        indexes, rects = layout.get("nodeIndex") or (), layout.get("bounds") or ()
        for node, bounds in zip(indexes, rects, strict=False):
            # A node's first layout object is its own box; later ones are its fragments.
            self._bounds.setdefault(node, bounds)

    @classmethod
    def of(cls, snapshot: dict | None, frame_id: str) -> _Document | None:
        if not snapshot:
            return None
        strings = snapshot.get("strings") or []
        for doc in snapshot.get("documents") or ():
            index = doc.get("frameId")
            if isinstance(index, int) and 0 <= index < len(strings) and strings[index] == frame_id:
                return cls(doc, strings)
        return None

    def has(self, backend: int) -> bool:
        return backend in self._index

    def laid_out(self, backend: int) -> bool:
        index = self._index.get(backend)
        return index is not None and index in self._bounds

    def box(self, backend: int) -> tuple[float, float, float, float] | None:
        """The node's box in its frame's viewport (CSS px), as ``DOM.getContentQuads`` gave
        it: the snapshot's bounds are in document coordinates, so the scroll comes off."""
        index = self._index.get(backend)
        bounds = self._bounds.get(index) if index is not None else None
        if not bounds or len(bounds) < 4:
            return None
        x, y, width, height = (float(v) for v in bounds[:4])
        if width <= 0 or height <= 0:
            return None
        return x - self._scroll[0], y - self._scroll[1], width, height

    def attribute(self, backend: int, name: str) -> str | None:
        """An attribute as written in the markup (what Playwright prints for an href)."""
        index = self._index.get(backend)
        if index is None or index >= len(self._attributes):
            return None
        pairs = self._attributes[index] or []
        strings = self._strings
        for key, value in zip(pairs[0::2], pairs[1::2], strict=False):
            if 0 <= key < len(strings) and strings[key] == name:
                return strings[value] if 0 <= value < len(strings) else None
        return None


_pauses = 0


@contextlib.contextmanager
def _collector_paused():
    """Hold the cyclic garbage collector off while a snapshot is built.

    A long page's accessibility tree arrives as about a million small objects (10+ MB of
    JSON) that live only until the snapshot is written. With the collector on, parsing and
    then walking them sets off collection after collection, each walking all of them; held
    off, they are freed by reference counting when the build returns and the collector
    never sees them. Nothing here makes cycles. Reads may overlap (several spaces), so
    the pause is counted and the collector comes back with the last of them.
    """
    global _pauses
    if _pauses == 0 and not gc.isenabled():
        yield  # someone else turned it off; leave it to them
        return
    _pauses += 1
    gc.disable()
    try:
        yield
    finally:
        _pauses -= 1
        if _pauses == 0:
            gc.enable()


async def aria_snapshot(
    page: NativePage,
    frame: FrameRef,
    root_backend: int | None,
    *,
    refs: bool,
    boxes: bool,
    depth: int | None = None,
) -> str:
    """The snapshot of ``root_backend``'s subtree; with ``refs``, the page's new ref table."""
    builder = _Builder(page, refs=refs, boxes=boxes, depth=depth)
    with _collector_paused():
        try:
            lines = await builder.frame(frame, root_backend, "", 0)
        finally:
            builder.close()
    if refs:
        page._refs = builder.table
    return "\n".join(lines)
