"""Tools a task needs beyond reading and clicking: dragging, a read-only look at the
page's script state, the content of a saved download, a written deliverable, and the
place and language the browser claims.

Each goes through the same layers as the rest: a page from ``acquire_page``, the
interaction consent and the action guard where the page is acted on, and an audit row.
What a tool does *not* do is part of its contract:

- ``evaluate_readonly`` runs with V8's side-effect check (``Runtime.evaluate`` with
  ``throwOnSideEffect``): an expression that would write anything — the DOM, a global, a
  request — is refused by the engine before it runs, not by a pattern match. It also
  refuses expressions that name cookies or storage: ``storage`` reads those and asks
  before it reveals values.
- ``read_download`` reads only files this session saved (``list_downloads``).
- ``save_deliverable`` writes only inside the session's deliverables directory, under a
  plain file name, never over an existing file unless asked.
- ``set_emulation`` changes what pages are told (geolocation, locale, time zone) for this
  tab and every tab opened after it; it grants the geolocation permission it implies.

``storage`` (``tools/devtools.py``) is the read of cookies and web storage; there is no
second one here.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import time
import weakref
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from ..approval import TakeoverActive
from ..context import ServerContext, acquire_page, claim_session, visible_pages
from ..origin import loggable_url
from ..permission import Capability
from ..private import private_dir, write_private
from .actionable import DEFAULT_TIMEOUT_MS, check_target, clamp_timeout, guard_action
from .aftermath import Aftermath
from .scope import page_origin, require

_EVAL_TIMEOUT_MS = 3000
# How long a new tab is waited for to be adopted into its space (set_emulation).
_ADOPT_WAIT_S = 3.0
_MAX_RESULT_CHARS = 12000
_MAX_DOWNLOAD_CHARS = 50000
_MAX_DELIVERABLE_BYTES = 1_000_000
_DELIVERABLE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
# What ``storage`` reads, and asks before it reveals: not through a side door. The words
# are only the friendly early answer; ``_BARRIER_JS`` is what holds however it is spelt.
_STORAGE_NAMES = re.compile(
    r"\b(cookie|cookieStore|localStorage|sessionStorage|indexedDB|caches)\b"
)

# Installed around each evaluation, then undone. Two layers, because a page's own code
# can hold a getter the first one never sees:
#
# 1. Every getter of what ``storage`` guards (cookies, web storage, the async stores) and
#    of a password field's ``value`` is wrapped so that reading it calls ``trap``, which
#    writes state, and Chrome's throwOnSideEffect refuses the read whatever the
#    expression's spelling. Wrapped wherever it is defined: on the prototypes and on any
#    own accessor in front of them (a consent manager's shim on ``document``, React's
#    value tracker on each input), in the page, every same-origin frame, and the
#    same-origin windows it can reach (opener, parent, top).
# 2. The values themselves, read before anything is wrapped: the result is refused when
#    it contains one as it is. That holds for a getter a site captured and exposes in a
#    function of its own, which no wrapping reaches.
#
# Page code reading them meanwhile is unaffected: outside debug-evaluate a write is just
# a write. Measured 2026-12-02 against Chrome stable (verify_task_tools_e2e.py).
_BARRIER_JS = r"""(() => {
  const undo = [];
  const secrets = new Set();
  let reads = 0;
  const trap = function () { reads++; };
  // A typed password is held whole. A stored value only when it could be a secret: an
  // ``en-US`` or a ``dark`` would refuse every result that happened to say it.
  const keep = (v, typed) => {
    if (typeof v !== 'string') return;
    if (typed ? v.length >= 4 : v.length >= 8 && !/^([A-Za-z]+|\d{1,9})$/.test(v)) {
      secrets.add(v);
    }
  };
  const guard = (holder, name, when) => {
    const d = Object.getOwnPropertyDescriptor(holder, name);
    if (!d || !d.get || !d.configurable) return;
    const get = d.get;
    const wrapped = when
      ? {[name]: function () { if (when(this)) trap(); return get.call(this); }}[name]
      : {[name]: function () { trap(); return get.call(this); }}[name];
    Object.defineProperty(holder, name, {...d, get: wrapped});
    undo.push(() => Object.defineProperty(holder, name, d));
  };
  // Every holder of ``name`` on the chain, not only the first: a shim in front of the
  // native getter must not leave the native one bare.
  const guardChain = (obj, name, when) => {
    for (let o = obj; o; o = Object.getPrototypeOf(o)) {
      if (Object.getOwnPropertyDescriptor(o, name)) guard(o, name, when);
    }
  };
  const isPassword = (el) => !!el && el.type === 'password';
  const seen = new Set();
  const realm = (w) => {
    if (!w || seen.has(w)) return;
    seen.add(w);
    let doc;
    try { doc = w.document; doc.nodeType; } catch (e) { return; }  // cross-origin
    try {
      for (const part of String(doc.cookie).split(';')) {
        const at = part.indexOf('=');
        keep(part.slice(at + 1).trim());
      }
    } catch (e) {}
    for (const n of ['localStorage', 'sessionStorage']) {
      try {
        const store = w[n];
        for (let i = 0; i < store.length; i++) keep(store.getItem(store.key(i)));
      } catch (e) {}
    }
    for (const el of doc.querySelectorAll('input')) {
      if (!isPassword(el)) continue;
      keep(el.value, true);
      guardChain(el, 'value', isPassword);  // an own tracker accessor, then the prototypes
    }
    guardChain(doc, 'cookie');
    for (const n of ['localStorage', 'sessionStorage', 'indexedDB', 'caches', 'cookieStore']) {
      guardChain(w, n);
    }
    if (w.HTMLInputElement) guard(w.HTMLInputElement.prototype, 'value', isPassword);
    for (let i = 0; i < w.length; i++) realm(w[i]);
    for (const other of ['opener', 'parent', 'top']) {
      try { realm(w[other]); } catch (e) {}
    }
  };
  try {
    realm(window);
  } catch (e) {
    while (undo.length) undo.pop()();
    throw e;
  }
  return {
    restore() { while (undo.length) undo.pop()(); },
    leaks(text) {
      for (const s of secrets) if (text.includes(s)) return true;
      return false;
    },
  };
})()"""


def deliverables_dir(ctx: ServerContext) -> Path:
    configured = getattr(ctx.config, "deliverables_dir", None)
    return Path(configured or (ctx.config.data_dir / "deliverables")).expanduser()


async def cdp_send(page: Any, method: str, params: dict | None = None) -> dict:
    """One DevTools command on the page's own target, on either driver."""
    session = await page.context.new_cdp_session(page)
    try:
        return await session.send(method, params or {})
    finally:
        with contextlib.suppress(Exception):
            await session.detach()


class _BarrierFailed(Exception):
    """The guard around an evaluation could not be put in place."""


async def _barred_evaluate(page: Any, expression: str) -> dict:
    """``Runtime.evaluate`` with no side effects, inside ``_BARRIER_JS``, on one session.

    One session for all three steps: the handle that undoes the barrier belongs to the
    session that made it.
    """
    session = await page.context.new_cdp_session(page)
    holder = ""
    try:
        try:
            installed = await session.send(
                "Runtime.evaluate", {"expression": _BARRIER_JS, "returnByValue": False}
            )
        except Exception as exc:  # noqa: BLE001 - whatever failed, nothing may run unguarded
            raise _BarrierFailed(type(exc).__name__) from exc
        if installed.get("exceptionDetails"):
            raise _BarrierFailed("the page would not take it")
        holder = (installed.get("result") or {}).get("objectId") or ""
        if not holder:
            raise _BarrierFailed("no handle to undo it with")
        reply = await session.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "throwOnSideEffect": True,
                "returnByValue": True,
                "timeout": _EVAL_TIMEOUT_MS,
            },
        )
        if not reply.get("exceptionDetails"):
            value = (reply.get("result") or {}).get("value")
            try:
                text = json.dumps(value, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                text = str(value)
            if await _leaks(session, holder, text):
                return {"leaked": True}
        return reply
    finally:
        if holder:
            with contextlib.suppress(Exception):
                await session.send(
                    "Runtime.callFunctionOn",
                    {"objectId": holder, "functionDeclaration": "function () { this.restore(); }"},
                )
            with contextlib.suppress(Exception):
                await session.send("Runtime.releaseObject", {"objectId": holder})
        with contextlib.suppress(Exception):
            await session.detach()


async def _leaks(session: Any, holder: str, text: str) -> bool:
    """Whether ``text`` holds a cookie, storage or password value the barrier read first.

    Any failure counts as a leak: an answer we could not check is not handed over.
    """
    try:
        reply = await session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": holder,
                "functionDeclaration": "function (t) { return this.leaks(t); }",
                "arguments": [{"value": text}],
                "returnByValue": True,
            },
        )
    except Exception:  # noqa: BLE001
        return True
    if reply.get("exceptionDetails"):
        return True
    return (reply.get("result") or {}).get("value") is not False


def _emulation_commands(state: dict[str, Any]) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    if "geolocation" in state:
        geo = state["geolocation"]
        out.append(("Emulation.setGeolocationOverride", geo or {}))
    if "locale" in state:
        out.append(("Emulation.setLocaleOverride", {"locale": state["locale"] or ""}))
    if "timezone" in state:
        out.append(("Emulation.setTimezoneOverride", {"timezoneId": state["timezone"] or ""}))
    return out


# One DevTools session per tab for the overrides, kept open: Chrome drops an
# ``Emulation.*`` override when the session that set it detaches (measured with
# Playwright, whose ``new_cdp_session`` is a session of its own; the native driver's is
# the page's own and never detaches). Keyed weakly, so a closed tab takes its entry.
_EMULATION_SESSIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


async def _emulation_session(page: Any) -> Any:
    session = _EMULATION_SESSIONS.get(page)
    if session is None:
        session = await page.context.new_cdp_session(page)
        _EMULATION_SESSIONS[page] = session
    return session


async def apply_emulation(page: Any, state: dict[str, Any]) -> list[str]:
    """Send the overrides to one tab; the commands that failed, as text."""
    failed = []
    for method, params in _emulation_commands(state):
        try:
            await (await _emulation_session(page)).send(method, params)
        except Exception as exc:  # noqa: BLE001 - reported, the rest still applies
            failed.append(f"{method}: {type(exc).__name__}: {exc}"[:200])
    return failed


async def grant_geolocation(page: Any, origins: Iterable[str]) -> str | None:
    """The permission an overridden position needs, for ``origins`` only, or why not.

    Never for every origin: the profile is shared (by the user's own tabs, and by other
    spaces), and a grant with no origin lets any site read the real position once the
    override is gone (audit A06).
    """
    context = page.context
    try:
        for origin in origins:
            if hasattr(context, "grant_permissions"):
                await context.grant_permissions(["geolocation"], origin=origin)
            else:  # the native driver: the browser-level command itself
                await context._browser_send(
                    "Browser.grantPermissions", {"permissions": ["geolocation"], "origin": origin}
                )
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"[:200]
    return None


async def reset_permissions(page: Any) -> str | None:
    """Take back every permission granted through the driver, or say why it failed."""
    context = page.context
    try:
        if hasattr(context, "clear_permissions"):
            await context.clear_permissions()
        else:
            await context._browser_send("Browser.resetPermissions", {})
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"[:200]
    return None


def register(mcp: FastMCP, ctx: ServerContext) -> None:
    # Per space (audit A06): what each one asked for, and the origins its position was
    # granted on. Spaces off: one holder, one entry.
    emulations: dict[str, dict[str, Any]] = {}
    granted: dict[str, set[str]] = {}
    tabs_seen: set[int] = set()

    def key_of_caller() -> str:
        if ctx.spaces.concurrent:
            space = ctx.spaces.caller()
            return (space.key or "") if space is not None else ""
        return "holder"

    def key_of_page(page: Any) -> str | None:
        if not ctx.spaces.concurrent:
            return "holder"
        owner = ctx.spaces.owner_of_page(page)
        return owner.key if owner is not None else None

    async def follow(page: Any) -> None:
        # The tab is adopted into its space by another observer, which may wait on the
        # spaces lock: look again for a while rather than once.
        key = None
        deadline = time.monotonic() + _ADOPT_WAIT_S
        while True:
            key = key_of_page(page)
            if key is not None or time.monotonic() > deadline:
                break
            await asyncio.sleep(0.05)
        state = emulations.get(key) if key is not None else None
        if state and id(page) not in tabs_seen:
            tabs_seen.add(id(page))
            await apply_emulation(page, dict(state))

    def on_new_tab(page: Any) -> None:
        # Every tab the same space opens after set_emulation is told the same; a popup
        # that loads at once may run a line of script before this lands (README). A tab of
        # another space, or the user's, is never touched.
        if emulations:
            asyncio.ensure_future(follow(page))

    observers = getattr(ctx.session, "page_observers", None)
    if isinstance(observers, list):
        observers.append(on_new_tab)

    async def on_release(key: str | None) -> None:
        # The space lets go of the browser: its overrides do not pass to the next holder's
        # tabs, and the permission granted for them is taken back.
        emulations.pop(key or "", None)
        if granted.pop(key or "", None):
            page = next(iter(ctx.session.open_pages()), None)
            if page is not None:
                await reset_permissions(page)

    hooks = getattr(ctx, "release_hooks", None)
    if isinstance(hooks, list):
        hooks.append(on_release)

    @mcp.tool
    async def drag(
        source: str,
        target: str,
        reason: str = "",
        confirm: bool = False,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> dict:
        """Drag `source` onto `target` (selectors or aria-refs) with the pointer, in steps.
        Each is checked like click's target (`not_found`, `hidden`, `disabled`,
        `element_not_actionable`) before anyone is asked; needs the page's interact
        approval, like `hover`.
        """
        page, err = await acquire_page(ctx)
        if err:
            return err
        origin = page_origin(page)
        try:
            ctx.collab.assert_agent_may_act()
        except TakeoverActive as exc:
            return exc.envelope()
        args = {"source": source, "target": target}
        timeout = clamp_timeout(timeout_ms)
        start, end = page.locator(source).first, page.locator(target).first
        for selector, locator in ((source, start), (target, end)):
            unusable = await check_target(
                ctx,
                tool="drag",
                page=page,
                origin=origin,
                locator=locator,
                selector=selector,
                args=args,
            )
            if unusable:
                return unusable
        denied, bought = await require(
            ctx,
            "drag",
            target=origin,
            capabilities=[Capability.INTERACT],
            initiator=origin,
            reason=reason,
            confirm=confirm,
            subject=getattr(page, "url", ""),
        )
        if denied:
            return denied
        after = Aftermath(ctx, page)
        async with guard_action(
            ctx,
            bought,
            tool="drag",
            selector=source,
            page=page,
            origin=origin,
            args=args,
            timeout_ms=timeout,
        ) as done:
            await start.hover(timeout=timeout)
            await page.mouse.down()
            try:
                await end.hover(timeout=timeout)
                # A last small move on the target: some pages only accept the drop after
                # a pointermove that starts and ends inside it.
                mouse = page.mouse
                x, y = getattr(mouse, "x", None), getattr(mouse, "y", None)
                if x is not None and y is not None:
                    await mouse.move(x + 1, y + 1, steps=2)
            finally:
                await page.mouse.up()
            after.acted()
            done.result = {"status": "ok", "url": page.url, "source": source, "target": target}
            status = await after.fold(done.result, caused_by="drag")
            ctx.audit.record("drag", args, status=status, origin=origin.describe())
        return done.result

    @mcp.tool
    async def evaluate_readonly(expression: str) -> dict:
        """Evaluate a read-only JavaScript expression in the current tab; returns its value
        as JSON, or the exception. Chrome refuses any side effect: `refused_side_effect`,
        nothing ran. Asks no approval. Cookies, web storage and password fields are refused,
        however spelt: storage goes through `storage`.
        """
        if not expression.strip():
            return {"status": "invalid_argument", "error": "expression is empty"}
        if _STORAGE_NAMES.search(expression):
            return {
                "status": "refused_storage",
                "hint": "Read cookies and web storage with the storage tool.",
            }
        page, err = await acquire_page(ctx)
        if err:
            return err
        origin = page_origin(page).describe()
        try:
            reply = await _barred_evaluate(page, expression)
        except _BarrierFailed as exc:
            # Fail closed: without the barrier an expression could read what it guards.
            ctx.audit.record(
                "evaluate_readonly", {"expression": expression}, status="error", origin=origin
            )
            return {
                "status": "error",
                "error": f"could not guard the page's secrets, so nothing ran: {exc}"[:300],
            }
        except Exception as exc:  # noqa: BLE001 - the tab went away, the session failed
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}
        if reply.get("leaked"):
            ctx.audit.record(
                "evaluate_readonly",
                {"expression": expression},
                status="refused_storage",
                origin=origin,
            )
            return {
                "status": "refused_storage",
                "hint": "The result held a cookie, storage or password value. Read cookies "
                "and web storage with the storage tool, which asks first.",
            }
        details = reply.get("exceptionDetails")
        if details:
            text = str(
                (details.get("exception") or {}).get("description") or details.get("text") or ""
            )
            side_effect = "side-effect" in text.lower() or "side effect" in text.lower()
            status = "refused_side_effect" if side_effect else "exception"
            ctx.audit.record(
                "evaluate_readonly", {"expression": expression}, status=status, origin=origin
            )
            out = {"status": status, "error": text[:2000], "url": loggable_url(page.url)}
            if side_effect:
                out["hint"] = (
                    "Nothing ran. Writes are refused, and so are reads of cookies, web "
                    "storage and password fields: use the storage tool for storage."
                )
            return out
        result = reply.get("result") or {}
        value = result.get("value", result.get("description"))

        try:
            encoded = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            encoded = json.dumps(str(value), ensure_ascii=False)
        ctx.audit.record("evaluate_readonly", {"expression": expression}, origin=origin)
        return {
            "status": "ok",
            "result": encoded[:_MAX_RESULT_CHARS],
            "truncated": len(encoded) > _MAX_RESULT_CHARS,
            "type": result.get("type"),
            "url": loggable_url(page.url),
        }

    @mcp.tool
    async def read_download(filename: str, max_chars: int = 20000) -> dict:
        """Read a file this session downloaded (`filename` or `path`, as `list_downloads`
        shows): UTF-8 `text` up to `max_chars` (at most 50000), else `bytes`, `sha256` and
        the first bytes in hex. Any other path is `not_found`. Asks no approval.
        """
        conflict = await claim_session(ctx, claim=False)
        if conflict is not None:
            return conflict
        saved = ctx.downloads.saved()
        entry = next(
            (d for d in reversed(saved) if filename in (d.get("filename"), d.get("path"))),
            None,
        )
        if entry is None:
            return {
                "status": "not_found",
                "known": [d.get("filename") for d in saved],
            }
        path = Path(str(entry["path"]))
        try:
            data = path.read_bytes()
        except OSError as exc:
            return {"status": "error", "error": f"cannot read {path.name}: {exc.strerror}"}
        limit = max(1, min(int(max_chars), _MAX_DOWNLOAD_CHARS))
        out: dict[str, Any] = {
            "status": "ok",
            "filename": entry.get("filename"),
            "path": str(path),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            out["binary"] = True
            out["head_hex"] = data[:64].hex()
        else:
            out["text"] = text[:limit]
            out["truncated"] = len(text) > limit
        ctx.audit.record("read_download", {"filename": entry.get("filename")})
        return out

    @mcp.tool
    async def save_deliverable(name: str, content: str, overwrite: bool = False) -> dict:
        """Write `content` (UTF-8 text, up to 1 MB) as `name` (letters, digits, `.`, `_`,
        `-`; no folders) in the session's deliverables directory; returns its path. An
        existing file is kept unless `overwrite=true`.
        """
        if not _DELIVERABLE_NAME.match(name) or ".." in name:
            return {
                "status": "invalid_argument",
                "error": "name must be a plain file name: letters, digits, '.', '_', '-'",
            }
        data = content.encode("utf-8")
        if len(data) > _MAX_DELIVERABLE_BYTES:
            return {"status": "invalid_argument", "error": "content is over 1 MB"}
        directory = private_dir(deliverables_dir(ctx))
        path = directory / name
        if path.exists() and not overwrite:
            return {"status": "exists", "path": str(path), "hint": "pass overwrite=true"}
        tmp = path.with_name(f".{name}.part")
        write_private(tmp, data)
        tmp.replace(path)
        ctx.audit.record("save_deliverable", {"name": name, "bytes": len(data)})
        return {"status": "ok", "path": str(path), "bytes": len(data)}

    @mcp.tool
    async def set_emulation(
        latitude: float | None = None,
        longitude: float | None = None,
        accuracy: float = 50.0,
        locale: str | None = None,
        timezone: str | None = None,
        clear: bool = False,
    ) -> dict:
        """Override geolocation (`latitude`, `longitude`, `accuracy` in metres; grants the
        permission), `locale` (`de-DE`) and `timezone` (`Europe/Berlin`) for this tab and
        every later one; `clear=true` removes them. `Accept-Language` and the IP do not
        change.
        """
        if (latitude is None) != (longitude is None):
            return {"status": "invalid_argument", "error": "give latitude and longitude"}
        if latitude is not None and not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            return {"status": "invalid_argument", "error": "latitude/longitude out of range"}
        page, err = await acquire_page(ctx)
        if err:
            return err
        key = key_of_caller()
        emulation = emulations.setdefault(key, {})
        if clear:
            state = {"geolocation": None, "locale": None, "timezone": None}
            emulation.clear()
            emulations.pop(key, None)
        else:
            state = {}
            if latitude is not None:
                state["geolocation"] = {
                    "latitude": latitude,
                    "longitude": longitude,
                    "accuracy": accuracy,
                }
            if locale is not None:
                state["locale"] = locale
            if timezone is not None:
                state["timezone"] = timezone
            if not state:
                return {"status": "invalid_argument", "error": "nothing to set"}
            emulation.update(state)
        failed = []
        # This caller's tabs only: another space's and the user's are not theirs to move.
        mine = visible_pages(ctx) if hasattr(ctx.session, "open_pages") else [page]
        notes = []
        if state.get("geolocation") and ctx.spaces.concurrent:
            # A permission is the origin's in every tab, not the caller's tab's: granted
            # here, another space's or the user's tab on that site would read the real
            # position with no prompt. So the site asks for it, as it would anyway.
            notes.append(
                "Spaces are on, so the geolocation permission is not granted for you: "
                "the site asks the user for it (headless: it is refused)."
            )
        elif state.get("geolocation"):
            origins = {o.describe() for tab in mine if not (o := page_origin(tab)).is_opaque}
            granted.setdefault(key, set()).update(origins)
            problem = await grant_geolocation(page, sorted(origins))
            if problem:
                failed.append(f"Browser.grantPermissions: {problem}")
        elif clear and granted.pop(key, None):
            # The permission is taken back with the override: left behind, it hands any
            # tab the real position.
            problem = await reset_permissions(page)
            if problem:
                failed.append(f"Browser.resetPermissions: {problem}")
        for tab in mine:
            tabs_seen.add(id(tab))
            failed += await apply_emulation(tab, state)
        ctx.audit.record("set_emulation", {k: v for k, v in state.items()})
        return {
            "status": "error" if failed else "ok",
            "emulation": dict(emulation),
            **({"failed": failed} if failed else {}),
            **({"note": " ".join(notes)} if notes else {}),
        }
