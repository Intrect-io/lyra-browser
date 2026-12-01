"""Reading tools: extract what the page says and capture what it shows.

Reads are non-mutating, so they are not blocked by a user takeover — the agent
can keep watching the page while the user drives.

``read_page`` answers two different questions. ``mode="text"`` is what a person
reads: the rendered text. ``mode="tree"`` is what a person *does*: one line per
thing on the page that can be clicked, typed into or chosen, each with a handle
(``aria-ref=e12``) that click and type_text accept as a selector. The tree is
built from Playwright's AI aria snapshot, which reaches into open shadow roots
and iframes and names things no CSS selector can (icon-only links, a page full
of identical "Read more"), and is then reduced: the raw snapshot is mostly
structure the model cannot act on, several times the size of the page's text.

Captures are files (see ``capture.py``): the tool result carries a path, and
the client attaches the image to the model's next turn. Base64 is opt-in.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from fastmcp import FastMCP

from .. import compare, cursor, evidence, marks
from ..capture import envelope, save_capture, take
from ..challenge import hint_for, observe
from ..context import ServerContext, acquire_page, tab_info_of

_MODES = frozenset({"text", "tree"})
_SCOPES = frozenset({"page", "viewport"})

# --------------------------------------------------------------------------
# Structural snapshot: the AI aria snapshot, reduced to what can be acted on
# --------------------------------------------------------------------------

# What earns a line. Lists, tables, wrappers and paragraphs are what make the raw
# snapshot large; the model needs the things it can act on, and headings to tell
# regions apart. ``option`` is listed only when it carries a ref (see _wanted).
_ACTIONABLE = frozenset(
    {
        "link",
        "button",
        "textbox",
        "searchbox",
        "combobox",
        "listbox",
        "checkbox",
        "radio",
        "switch",
        "slider",
        "spinbutton",
        "tab",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "option",
        "treeitem",
    }
)
_LISTED = _ACTIONABLE | {"heading"}

# For these the text after the colon is what the user typed or chose, not what
# the control is called. It is never shown — a password field arrives in the
# snapshot with its value — and never mistaken for a name.
_VALUE_ROLES = frozenset({"textbox", "searchbox", "combobox", "listbox", "slider", "spinbutton"})

# The states a model needs to decide what to do: is the box already ticked, is
# the button usable, which tab is open. The rest (focus, cursor, geometry) is
# noise to it.
_STATE = re.compile(r"checked(?:=mixed)?|disabled|expanded|pressed(?:=mixed)?|selected|level=\d+")

_NAME_MAX = 120
_HREF_MAX = 200

# ``- role "name" [attr] [attr]: inline``. A key that YAML cannot leave bare (a
# name with ``: `` or `` #`` in it) arrives wrapped in single quotes; the name
# inside is always a double-quoted literal with backslash escapes.
_LINE = re.compile(r"( *)- (.*)")
_KEY = re.compile(r'(?P<role>[\w-]+)(?: "(?P<name>(?:[^"\\]|\\.)*)")?(?P<attrs>(?: \[[^\]]*\])*)')
_ATTR = re.compile(r"\[([^\]]*)\]")
_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(.))", re.DOTALL)
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
_BOX = re.compile(r"box=(-?[\d.]+),(-?[\d.]+),(-?[\d.]+),(-?[\d.]+)")


@dataclass(slots=True)
class Element:
    """One line of the tree: something on the page a model can act on."""

    role: str
    name: str = ""
    ref: str = ""
    href: str = ""
    states: tuple[str, ...] = ()
    # Whether any part is on screen right now; None when no geometry was given.
    in_view: bool | None = None
    # Left, top, right, bottom in the main frame's viewport (CSS px), when the
    # snapshot carried geometry. Not part of the line: annotated captures use it.
    box: tuple[float, float, float, float] | None = None

    def line(self) -> str:
        """``aria-ref=e4 link "Home" -> /home``.

        The ref comes first and exactly as a selector, so it can be copied
        verbatim into click/type_text. Names and hrefs are shortened: a card
        that is one big link would otherwise cost more than everything around it.
        """
        parts = []
        if self.ref:
            parts.append(f"aria-ref={self.ref}")
        parts.append(self.role)
        if self.name:
            parts.append(json.dumps(_clip(self.name, _NAME_MAX), ensure_ascii=False))
        parts.extend(f"[{state}]" for state in self.states)
        if self.href:
            parts.append(f"-> {_clip(self.href, _HREF_MAX)}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class Tree:
    """What ``compact_snapshot`` makes of a snapshot."""

    elements: list[Element]
    # How many leading elements are on screen; None when they were not reordered.
    in_viewport: int | None = None

    @property
    def text(self) -> str:
        """One element per line, every line newline-terminated."""
        return "".join(f"{element.line()}\n" for element in self.elements)


@dataclass(slots=True)
class _Node:
    role: str
    name: str = ""
    attrs: tuple[str, ...] = ()
    inline: str = ""


# left, top, right, bottom
_Rect = tuple[float, float, float, float]


@dataclass(slots=True)
class _Frame:
    """An iframe whose children are measured from its own top-left corner."""

    depth: int
    x: float
    y: float
    clip: _Rect


def _scrub(text: str) -> str:
    """One line, single spaces, and valid UTF-8.

    Sites cut labels with ``substring`` and leave half an emoji; a lone surrogate
    cannot be encoded, so one such name would fail the whole response.
    """
    return " ".join(text.split()).encode("utf-8", "replace").decode("utf-8")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _unescape(text: str) -> str:
    if "\\" not in text:
        return text

    def one(match: re.Match[str]) -> str:
        byte, unit, char = match.groups()
        if byte or unit:
            return chr(int(byte or unit, 16))
        return _SIMPLE_ESCAPES.get(char, char)

    return _ESCAPE.sub(one, text)


def _scalar(text: str) -> str:
    """A YAML value as Playwright writes it: bare, or double-quoted."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return _unescape(text[1:-1])
    return text


def _unquote_key(content: str) -> tuple[str, str]:
    """Split ``'a key with '' in it': rest`` into the key and what follows it."""
    chars: list[str] = []
    i = 1
    while i < len(content):
        if content[i] == "'":
            if content[i + 1 : i + 2] == "'":
                chars.append("'")
                i += 2
                continue
            return "".join(chars), content[i + 1 :]
        chars.append(content[i])
        i += 1
    return "".join(chars), ""


def _parse_content(content: str) -> _Node | None:
    """Read the part of a snapshot line after ``- ``; None when it is not a node."""
    if content.startswith("/"):  # a property of the node above: ``/url: /home``
        prop, _, value = content.partition(":")
        return _Node(role=prop, inline=_scalar(value))
    if content.startswith("'"):
        key, rest = _unquote_key(content)
        match = _KEY.match(key)
    else:
        match = _KEY.match(content)
        rest = content[match.end() :] if match else ""
    if match is None:
        return None
    return _Node(
        role=match["role"],
        name=_unescape(match["name"] or ""),
        attrs=tuple(_ATTR.findall(match["attrs"] or "")),
        inline=_scalar(rest[1:]) if rest.startswith(":") else "",
    )


def _ref_of(attrs: tuple[str, ...]) -> str:
    return next((a[4:] for a in attrs if a.startswith("ref=")), "")


def _box_of(attrs: tuple[str, ...]) -> _Rect | None:
    """``[box=x,y,w,h]`` as left, top, right, bottom."""
    for attr in attrs:
        match = _BOX.fullmatch(attr)
        if match:
            x, y, w, h = (float(v) for v in match.groups())
            return x, y, x + w, y + h
    return None


def _wanted(node: _Node, ref: str, refs: bool) -> bool:
    if node.role not in _LISTED:
        return False
    if refs:
        # The snapshot hands a ref only to what is rendered with a non-empty box
        # (measured: a zero-size button and a closed <select>'s options have
        # none). Without one the element is there but nobody can see or click it.
        return bool(ref)
    # No refs, so nothing tells a visible option from the two hundred in a
    # closed <select>; the select itself is listed and select_option handles it.
    return node.role != "option"


def _on_screen(rect: _Rect, clip: _Rect) -> bool:
    """Whether any part of a non-empty ``rect`` lies inside ``clip``."""
    left, top, right, bottom = rect
    return (
        right > left
        and bottom > top
        and left < clip[2]
        and right > clip[0]
        and top < clip[3]
        and bottom > clip[1]
    )


def _clipped(clip: _Rect, rect: _Rect) -> _Rect:
    """What of ``clip`` is left once it is narrowed to ``rect``."""
    return (
        max(clip[0], rect[0]),
        max(clip[1], rect[1]),
        min(clip[2], rect[2]),
        min(clip[3], rect[3]),
    )


def compact_snapshot(raw: str, *, refs: bool, viewport: tuple[float, float] | None = None) -> Tree:
    """Reduce an aria snapshot to the elements a model can act on.

    ``raw`` is ``aria_snapshot(mode="ai")`` text, or the plain kind when
    ``refs`` is False. With a ``viewport`` and ``[box=x,y,w,h]`` geometry in the
    snapshot, what is on screen right now is listed first, each group in
    document order. Values of inputs are dropped on purpose.
    """
    elements: list[Element] = []
    # Kept elements with no name yet, waiting for a named descendant. A link that
    # wraps one image arrives without a name and with ``img "Logo"`` under it.
    nameless: list[tuple[int, Element]] = []
    owners: list[Element | None] = []  # the listed element at each depth above
    frames: list[_Frame] = []
    bounds = (0.0, 0.0, viewport[0], viewport[1]) if viewport else None

    for line in raw.split("\n"):
        found = _LINE.fullmatch(line)
        node = _parse_content(found[2]) if found else None
        if found is None or node is None:
            continue
        depth = len(found[1]) // 2
        if node.role.startswith("/"):
            owner = owners[depth - 1] if 0 < depth <= len(owners) else None
            if node.role == "/url" and owner is not None:
                owner.href = _scrub(node.inline)
            continue

        while nameless and nameless[-1][0] >= depth:
            nameless.pop()
        while frames and frames[-1].depth >= depth:
            frames.pop()
        del owners[depth:]
        owners.extend([None] * (depth - len(owners)))

        label = node.name or ("" if node.role in _VALUE_ROLES else node.inline)
        if label and nameless:
            for _, waiting in nameless:
                waiting.name = _scrub(label)
            nameless.clear()

        ref = _ref_of(node.attrs)
        box = _box_of(node.attrs)
        element = None
        if _wanted(node, ref, refs):
            element = Element(
                role=node.role,
                name=_scrub(label),
                ref=ref,
                states=tuple(a for a in node.attrs if _STATE.fullmatch(a)),
            )
            elements.append(element)
            if not element.name:
                nameless.append((depth, element))
        owners.append(element)

        if box is not None and bounds is not None:
            ox, oy, clip = (
                (frames[-1].x, frames[-1].y, frames[-1].clip) if frames else (0.0, 0.0, bounds)
            )
            rect = (ox + box[0], oy + box[1], ox + box[2], oy + box[3])
            if element is not None:
                element.in_view = _on_screen(rect, clip)
                element.box = _clipped(clip, rect) if element.in_view else rect
            if node.role == "iframe":
                frames.append(_Frame(depth, rect[0], rect[1], _clipped(clip, rect)))

    if viewport is None or all(element.in_view is None for element in elements):
        return Tree(elements)
    near = [element for element in elements if element.in_view]
    far = [element for element in elements if not element.in_view]
    return Tree(near + far, in_viewport=len(near))


def below_viewport(tree: Tree, height: float) -> int:
    """How many of the off-screen elements lie under the viewport (scrolling down reaches them).

    The rest are above it or beside it. An element without a box is not counted.
    """
    return sum(
        1
        for element in tree.elements[tree.in_viewport or 0 :]
        if element.box is not None and element.box[1] >= height
    )


def _window(text: str, offset: int, max_chars: int, *, whole_lines: bool) -> tuple[str, int]:
    """The slice of ``text`` a page of output holds, and where it ended.

    Plain characters for text. For the tree a page is made of whole lines, both
    ends: a cut through ``aria-ref=e45`` leaves ``aria-ref=e4``, a valid ref to a
    different element. The end is snapped from the *requested* offset, not from
    the snapped start, so pages tile the text exactly whether a caller continues
    from ``next_offset`` or simply adds ``max_chars``.
    """
    total = len(text)
    start = min(offset, total)
    end = min(start + max_chars, total)
    if whole_lines:
        start = text.rfind("\n", 0, start) + 1
        end = text.rfind("\n", 0, end) + 1 if end < total else total
        if max_chars and end <= start < total:
            # One line longer than the whole budget: better over it than empty.
            end = text.find("\n", start) + 1
    return text[start:end], end


def _snapshot_options(root) -> tuple[dict, bool]:
    """``aria_snapshot`` arguments this Playwright understands, and whether it gives refs.

    ``mode="ai"`` (refs, iframes) arrived in Playwright 1.59 and ``boxes`` in
    1.60, while the declared floor is 1.58 — which is what a VEGA runtime ships.
    Asking it for ``mode`` would be a TypeError, so the signature decides.
    """
    params = inspect.signature(root.aria_snapshot).parameters
    if "mode" not in params:
        return {}, False
    options: dict = {"mode": "ai"}
    if "boxes" in params:
        options["boxes"] = True
    return options, True


_VIEWPORT_JS = "[window.innerWidth, window.innerHeight]"


async def _viewport(page) -> tuple[float, float] | None:
    """The size the snapshot's boxes are measured against.

    Asked of the page, not ``page.viewport_size``: a headful window has no
    emulated viewport, so that is None there.
    """
    try:
        width, height = await page.evaluate(_VIEWPORT_JS)
        return float(width), float(height)
    except Exception:  # noqa: BLE001 — ordering is a nicety; fall back to document order
        return None


async def capture_page(
    ctx,
    page,
    *,
    full_page: bool = False,
    annotate: bool = False,
    inline: bool = False,
    tool: str = "screenshot",
    kind: str = "page",
) -> dict:
    """Capture the viewport (or the page), save it, remember its scale, and describe it.

    Shared by ``screenshot`` and the actions' ``capture=true`` after-image.
    """
    # A navigation clears the overlay: the cursor is drawn again where it last
    # acted, so the picture shows what the person at the window sees.
    await cursor.redraw(ctx, page)
    found: list[dict] | None = None
    geo = await marks.page_geometry(page)
    if annotate:
        found = await _marks_of(page, geo, full_page=full_page)
    raw = await take(lambda: _shoot(page, full_page))
    css_width = (geo[5] if full_page else geo[1]) if geo else None
    png, scale = marks.process(
        raw,
        css_width=css_width,
        dpr=geo[0] if geo else 1.0,
        max_edge=ctx.config.capture_max_edge,
        marks=found,
    )
    if geo is not None:
        marks.remember(
            page,
            marks.Geometry(
                scale=scale,
                full_page=full_page,
                scroll=(geo[3], geo[4]),
                viewport=(geo[1], geo[2]),
            ),
        )
    path = save_capture(ctx.config, png, kind=kind)
    ctx.audit.record(
        tool,
        {
            "full_page": full_page,
            "annotate": annotate,
            "image_path": str(path),
            "bytes": len(png),
        },
    )
    result = envelope(path, png, url=page.url, inline=inline)
    if geo is not None:
        result["scale"] = round(scale, 4)
        result["viewport"] = [geo[1], geo[2]]
    if found is not None:
        result["marks"] = found
        if not found:
            result["hint"] = (
                "No marks: nothing actionable with a box is on screen, or this driver "
                "gives no geometry. read_page(mode='tree') still lists elements."
            )
    return result


async def _snapshot_and_compare(ctx, page, result: dict, name: str, against: str, inline):
    """Keep the capture in ``result`` as ``name`` and/or compare it with ``against``."""
    png = Path(result["image_path"]).read_bytes()
    geo = marks.last(page)
    scale = geo.scale if geo else result.get("scale", 1.0)
    viewport = tuple(geo.viewport) if geo else (0.0, 0.0)
    scroll = tuple(geo.scroll) if geo else (0.0, 0.0)
    if against:
        before = ctx.space().snapshots.get(against)
        why = compare.mismatch(before, scale, viewport, scroll)
        if why:
            result["diff"] = {
                "mismatch": why,
                "compared_to": against,
                "before": {
                    "scale": before.scale,
                    "viewport": before.viewport,
                    "scroll": before.scroll,
                },
                "now": {"scale": round(scale, 4), "viewport": viewport, "scroll": scroll},
                "hint": "Not compared pixel by pixel: restore the scroll position (or window "
                "size) of the snapshot, or take a new one.",
            }
        else:
            started = time.monotonic()
            ratio, boxes = await asyncio.to_thread(compare.diff, before.png, png)
            outlined = await asyncio.to_thread(compare.outline, png, boxes, scale) if boxes else png
            path = save_capture(ctx.config, outlined, kind="compare")
            kept = {k: result[k] for k in ("scale", "viewport") if k in result}
            result = envelope(path, outlined, url=page.url, inline=inline) | kept
            result["diff"] = {
                "changed": bool(boxes),
                "ratio": round(ratio, 5),
                "boxes": compare.describe(boxes, scale),
                "compared_to": against,
                "url_changed": before.url != page.url,
                "ms": round((time.monotonic() - started) * 1000),
            }
        ctx.audit.record("screenshot", {"compare_to": against, "diff": result["diff"]})
    if name:
        dropped = ctx.space().snapshots.put(
            compare.Snapshot(
                name=name,
                png=png,
                scale=scale,
                viewport=viewport,
                scroll=scroll,
                url=page.url,
                taken_at=time.monotonic(),
            )
        )
        result["saved_as"] = name
        if dropped:
            result["dropped_snapshots"] = dropped
    return result


# How far a zoomed region is magnified at most (image px per CSS px). Chrome renders the
# region again at that scale (Page.captureScreenshot clip.scale), so text gains real detail
# rather than being upsampled.
ZOOM_MAX = 4.0


def region_to_css(geometry, region, now) -> tuple[float, float, float, float] | str:
    """``region`` (image px of the last capture) as a viewport rect in CSS px, clipped to
    the viewport; or why it cannot be one ("empty", "outside_viewport")."""
    try:
        x, y, w, h = (float(v) for v in region)
    except (TypeError, ValueError):
        return "malformed"
    if w <= 0 or h <= 0:
        return "empty"
    left = x / geometry.scale + geometry.origin[0]
    top = y / geometry.scale + geometry.origin[1]
    if geometry.full_page and now is not None:
        left -= now[3]
        top -= now[4]
    right, bottom = left + w / geometry.scale, top + h / geometry.scale
    vw, vh = (now[1], now[2]) if now is not None else geometry.viewport
    left, top = max(0.0, left), max(0.0, top)
    right, bottom = min(vw, right), min(vh, bottom)
    if right - left < 1 or bottom - top < 1:
        return "outside_viewport"
    return left, top, right - left, bottom - top


def zoom_for(width: float, height: float, max_edge: int) -> float:
    """The magnification of a ``width`` x ``height`` CSS px region: as large as the max
    edge allows, up to ``ZOOM_MAX``."""
    fit = max_edge / max(width, height) if max_edge else ZOOM_MAX
    return max(0.05, min(ZOOM_MAX, fit))


async def capture_region(ctx, page, region, *, inline: bool = False) -> dict:
    """``screenshot(region=...)``: a part of the last capture, rendered again larger."""
    last = marks.last(page)
    if last is None:
        return {
            "status": "error",
            "reason": "region is in pixels of the latest screenshot of this page: take one first.",
        }
    now = await marks.page_geometry(page)
    rect = region_to_css(last, region, now)
    if isinstance(rect, str):
        reasons = {
            "malformed": "region is [x, y, width, height] in pixels of the latest screenshot.",
            "empty": "region has no area: width and height must be above 0.",
            "outside_viewport": "That region is not on screen now. Take a new screenshot (the "
            "page may have scrolled) and use its pixels.",
        }
        ctx.audit.record("screenshot", {"region": list(region or [])}, status=rect)
        return {"status": rect, "region": region, "reason": reasons[rect]}
    left, top, width, height = rect
    await cursor.redraw(ctx, page)
    zoom = zoom_for(width, height, ctx.config.capture_max_edge)
    scroll = (now[3], now[4]) if now is not None else last.scroll
    reply = await take(
        lambda: cursor.send_cdp(
            page,
            "Page.captureScreenshot",
            {
                "format": "png",
                # Document coordinates (measured: the clip ignores the scroll otherwise).
                "clip": {
                    "x": left + scroll[0],
                    "y": top + scroll[1],
                    "width": width,
                    "height": height,
                    "scale": zoom,
                },
            },
        )
    )
    png = base64.b64decode((reply or {}).get("data", ""))
    png, scale = marks.process(png, css_width=width, max_edge=ctx.config.capture_max_edge)
    viewport = (now[1], now[2]) if now is not None else last.viewport
    marks.remember(
        page,
        marks.Geometry(
            scale=scale, full_page=False, scroll=scroll, viewport=viewport, origin=(left, top)
        ),
    )
    path = save_capture(ctx.config, png, kind="region")
    box = [round(left, 1), round(top, 1), round(width, 1), round(height, 1)]
    ctx.audit.record(
        "screenshot",
        {"region": list(region), "region_css": box, "image_path": str(path), "bytes": len(png)},
    )
    result = envelope(path, png, url=page.url, inline=inline)
    result.update(scale=round(scale, 4), origin=box[:2], region_css=box, viewport=list(viewport))
    return result


async def _shoot(page, full_page: bool) -> bytes:
    """The page as PNG, without writing to it.

    Playwright's default ``caret="hide"`` sets a style on the page's inputs for the
    capture (measured: 2 attribute mutations per screenshot on a page with an input),
    which the page's scripts can see; ``initial`` leaves them alone. The native driver
    writes nothing either way. A driver without the argument gets the plain call.
    """
    try:
        return await page.screenshot(full_page=full_page, caret="initial")
    except TypeError:
        return await page.screenshot(full_page=full_page)


async def _marks_of(page, geo, *, full_page: bool) -> list[dict]:
    """Marks for what is actionable on screen, from a fresh tree read of the page."""
    root = page.locator("body").first
    options, refs = _snapshot_options(root)
    if not refs or "boxes" not in options:
        return []
    raw = await root.aria_snapshot(**options)
    viewport = (geo[1], geo[2]) if geo else await _viewport(page)
    tree = compact_snapshot(raw, refs=refs, viewport=viewport)
    offset = (geo[3], geo[4]) if (full_page and geo) else (0.0, 0.0)
    return marks.marks_from(tree.elements, offset=offset)


# --------------------------------------------------------------------------
# Links of the text view
# --------------------------------------------------------------------------

_LINK_CAP = 100

# Runs in the page: DOM only, so it behaves the same under patchright's isolated
# world. Text is cut on code points, never mid-surrogate.
_LINKS_JS = r"""(root, {cap, nameMax}) => {
  const words = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const cut = (s) => {
    const chars = Array.from(s);
    return chars.length <= nameMax ? s : chars.slice(0, nameMax - 1).join('') + '…';
  };
  const shown = (a) => {
    if (!Array.from(a.getClientRects()).some((r) => r.width > 0 && r.height > 0)) return false;
    const v = getComputedStyle(a).visibility;
    return v !== 'hidden' && v !== 'collapse';
  };
  const label = (a) => {
    const text = words(a.innerText);
    if (text) return text;
    const named = words(a.getAttribute('aria-label')) || words(a.getAttribute('title'));
    if (named) return named;
    const img = a.querySelector('img[alt]');
    return img ? words(img.getAttribute('alt')) : '';
  };
  const anchors = Array.from(root.querySelectorAll('a[href]'));
  if (root.matches && root.matches('a[href]')) anchors.unshift(root);
  const seen = new Set();
  const links = [];
  let truncated = false;
  for (const a of anchors) {
    if (typeof a.href !== 'string' || !shown(a)) continue;
    const text = cut(label(a));
    const key = text + '\n' + a.href;
    if (seen.has(key)) continue;
    if (links.length >= cap) { truncated = true; break; }
    seen.add(key);
    links.push({text, href: a.href});
  }
  return {links, truncated};
}"""


def register(mcp: FastMCP, ctx: ServerContext) -> None:
    @mcp.tool
    async def get_url() -> dict:
        """Return the current URL and page title, and how many tabs are open (``tab_count``)."""
        page, err = await acquire_page(ctx, claim=False)
        if err:
            return err
        return {
            "url": page.url,
            "title": await page.title(),
            "tab_count": tab_info_of(ctx)["tab_count"],
        }

    @mcp.tool
    async def read_page(
        max_chars: int = 8000,
        mode: str = "text",
        selector: str = "",
        offset: int = 0,
        links: bool = False,
        scope: str = "page",
    ) -> dict:
        """Read the page as text, or as a map of what can be acted on.

        ``mode="text"`` (default) returns the rendered text (``innerText``), not
        HTML. ``links=true`` adds the page's visible links as ``{text, href}``
        — absolute, de-duplicated, at most 100 (tree lines carry their own href).

        ``mode="tree"`` returns one line per visible thing you can act on —
        links, buttons, inputs, selects, checkboxes, tabs, menu items — plus
        headings::

            aria-ref=e12 link "Pricing" -> /pricing
            aria-ref=e15 button "Save"
            aria-ref=e16 checkbox "Remember me" [checked]

        Pass the ``aria-ref=...`` token exactly as written as the ``selector`` of
        ``click`` or ``type_text``. It reaches what a text selector cannot name:
        icon-only links, several links with the same text, elements inside open
        shadow roots and iframes. A ref is good for the page it was read from and
        only while its element stays; a region read (``selector``) replaces the
        refs of the read before it. When a ref is rejected or matches nothing,
        read the tree again. Elements on screen come first (``in_viewport``
        counts them). Input values are never shown. ``refs: false`` means this
        Playwright predates aria refs: lines then carry none, so address elements
        with ``role=link[name="Pricing"]`` or ``text=`` selectors.

        ``scope="viewport"`` (tree mode) lists only what is on screen now, and
        ``below_viewport`` counts the elements under it (scroll to reach them) —
        cheaper than the whole page when the next step is on screen.
        ``scope_applied: false`` means this driver gave no geometry, so the whole
        tree came back.

        ``selector`` limits either mode to one region (first match); it returns
        ``not_found`` at once when nothing matches. ``offset`` and ``max_chars``
        page through long output: ``total_chars`` is its full length,
        ``truncated`` says more follows, ``next_offset`` is where to continue.
        Tree pages hold whole lines, so a ref is never cut in half. Every call
        reads the page as it is now, so pages read while it changes or scrolls
        may not line up.
        """
        if mode not in _MODES:
            return {"status": "error", "reason": "mode must be 'text' or 'tree'.", "given": mode}
        if scope not in _SCOPES:
            return {
                "status": "error",
                "reason": "scope must be 'page' or 'viewport'.",
                "given": scope,
            }
        if scope == "viewport" and mode != "tree":
            return {"status": "error", "reason": 'scope="viewport" needs mode="tree".'}
        if offset < 0 or max_chars < 0:
            return {"status": "error", "reason": "offset and max_chars must not be negative."}
        page, err = await acquire_page(ctx, claim=False)
        if err:
            return err
        selector = selector.strip()
        root = page.locator(selector or "body").first
        asked = {
            "mode": mode,
            "selector": selector,
            "offset": offset,
            "max_chars": max_chars,
            "scope": scope,
        }
        # Counted first: a missing element must not cost the 30s a locator waits
        # for it to appear.
        try:
            missing = await root.count() == 0
        except Exception:  # noqa: BLE001 — re-raised unless it is a ref
            # A ref from an earlier document is not a selector that matches
            # nothing: the driver refuses it ("Invalid frame in aria-ref
            # selector"). To a caller it is the same answer — it is not there.
            if not selector.startswith("aria-ref="):
                raise
            missing = True
        if missing:
            ctx.audit.record("read_page", asked, status="not_found")
            absent = {"status": "not_found", "selector": selector or "body", "url": page.url}
            if selector.startswith("aria-ref="):
                absent["hint"] = (
                    'Refs belong to the latest read_page(mode="tree") and stop working once '
                    "the page changes or a newer region read replaces them — read it again."
                )
            return absent

        extra: dict = {}
        if mode == "tree":
            options, refs = _snapshot_options(root)
            raw = await root.aria_snapshot(**options)
            viewport = await _viewport(page) if "boxes" in options else None
            tree = compact_snapshot(raw, refs=refs, viewport=viewport)
            text = tree.text
            extra = {"mode": "tree", "elements": len(tree.elements), "refs": refs}
            if tree.in_viewport is not None:
                extra["in_viewport"] = tree.in_viewport
            if scope == "viewport":
                extra["scope"] = "viewport"
                if tree.in_viewport is None or viewport is None:
                    extra["scope_applied"] = False
                else:
                    shown = tree.elements[: tree.in_viewport]
                    text = "".join(f"{element.line()}\n" for element in shown)
                    extra["elements"] = len(shown)
                    extra["below_viewport"] = below_viewport(tree, viewport[1])
        else:
            text = await root.inner_text()
            if links:
                found = await root.evaluate(_LINKS_JS, {"cap": _LINK_CAP, "nameMax": _NAME_MAX})
                extra = {"links": found["links"], "links_truncated": found["truncated"]}

        window, end = _window(text, offset, max_chars, whole_lines=mode == "tree")
        truncated = end < len(text)
        ctx.audit.record("read_page", {**asked, "links": links and mode == "text"})
        result = {
            "url": page.url,
            "title": await page.title(),
            "text": window,
            "truncated": truncated,
            "total_chars": len(text),
            **extra,
        }
        if truncated:
            result["next_offset"] = end
        if found := await observe(page):
            # The text above may be the check itself; the hint says what to do about it.
            result["challenge"] = found.as_dict()
            result["hint"] = hint_for(found, ctx.config.attended)
        return result

    @mcp.tool
    async def screenshot(
        full_page: bool = False,
        inline: bool = False,
        annotate: bool = False,
        name: str = "",
        compare_to: str = "",
        region: list[float] | None = None,
    ) -> dict:
        """Capture the page as a PNG file and return its path.

        Use it to *see* the page — layout, images, charts, anything
        ``read_page`` cannot put into words. The file is what you look at;
        ``inline=true`` adds base64 only for a client without access to this
        machine's filesystem.

        ``scale`` is image pixels per CSS pixel. A point you read off the image
        can be acted on directly: ``click(x=..., y=...)`` and ``hover(x=..., y=...)``
        take image pixels of the latest screenshot of this page.

        ``annotate=true`` draws numbered boxes on the image (not in the page) for
        what can be acted on on screen, and returns ``marks``: one per box, with
        ``n`` (the number drawn), ``ref`` (use ``aria-ref=<ref>`` as a selector),
        ``role``, ``name`` and the box in CSS (``box_css``) and image (``box_px``)
        pixels as ``[left, top, width, height]``. Like a tree read, it replaces the
        refs of the read before it.

        ``region=[x, y, width, height]`` zooms: pixels of the latest screenshot, rendered
        again up to 4x larger (small text, a dense chart, a few-pixel fault). Its own
        ``scale`` and ``origin`` come back, and click/hover x, y then mean pixels of
        this zoomed image.

        ``name="before"`` keeps this capture under that name; ``compare_to="before"``
        captures again and answers ``diff``: ``changed``, ``ratio`` (share of pixels) and
        ``boxes`` around what changed, outlined on the attached image. For checking a
        change: capture, make the change (or reload), compare. Both are taken without
        lyra's cursor; a different scroll, viewport or scale answers ``mismatch``.
        """
        page, err = await acquire_page(ctx, claim=False)
        if err:
            return err
        if region is not None:
            if name or compare_to:
                return {"status": "error", "reason": "region does not go with name/compare_to."}
            return await capture_region(ctx, page, region, inline=inline)
        if (name or compare_to) and (full_page or annotate):
            return {
                "status": "error",
                "reason": "name and compare_to take the viewport as it is: no full_page or "
                "annotate with them.",
            }
        if compare_to and ctx.space().snapshots.get(compare_to) is None:
            return {
                "status": "not_found",
                "compare_to": compare_to,
                "snapshots": ctx.space().snapshots.names(),
                "hint": "Take screenshot(name=...) first; snapshots are dropped when the "
                "browser closes.",
            }
        settled = None
        if ctx.config.capture_settle_ms > 0:
            settled = await evidence.wait_stable(
                page, timeout_s=ctx.config.capture_settle_ms / 1000
            )
        if name or compare_to:
            async with cursor.out_of_frame(ctx, page):
                result = await capture_page(ctx, page, inline=inline, tool="screenshot")
            result = await _snapshot_and_compare(ctx, page, result, name, compare_to, inline)
        else:
            result = await capture_page(
                ctx, page, full_page=full_page, annotate=annotate, inline=inline, tool="screenshot"
            )
        if settled is not None and settled.get("stable") is False:
            result["settled"] = False
            result["note"] = (
                f"The page was still changing after {settled['waited_ms']} ms; this is a "
                "frame of it. wait_for(visual_stable=true) waits longer."
            )
        return result

    @mcp.tool
    async def read_image(selector: str, inline: bool = False) -> dict:
        """Capture one element — an ``img``, ``canvas``, ``svg``, a chart, a
        map — as a PNG file and return its path.

        This is how you look at a picture on the page: it captures the pixels
        the element renders, so it works for anything drawn, not only ``img``.
        Nothing is fetched — no new request leaves the browser. Returns
        ``not_found`` when ``selector`` matches nothing.
        """
        page, err = await acquire_page(ctx, claim=False)
        if err:
            return err
        target = page.locator(selector).first
        if await target.count() == 0:
            ctx.audit.record("read_image", {"selector": selector}, status="not_found")
            return {"status": "not_found", "selector": selector, "url": page.url}
        png = await take(target.screenshot)
        path = save_capture(ctx.config, png, kind="element")
        ctx.audit.record(
            "read_image", {"selector": selector, "image_path": str(path), "bytes": len(png)}
        )
        return envelope(path, png, url=page.url, inline=inline)
