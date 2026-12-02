"""Shared server context passed to every tool registration module."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .activity import CallActivity
from .approval import CollaborationState
from .audit import AuditLog
from .challenge import ChallengeLedger
from .compare import Snapshots
from .config import Config
from .consent import ConsentBroker
from .devtools import DevtoolsRecorder
from .downloads import Downloads
from .enforcement import NavigationGuard
from .permission import PermissionStore
from .session import (
    BrowserClosed,
    BrowserSession,
    BrowserUnavailable,
    GuardLost,
    target_id_of,
)
from .spaces import CALLER, CallerCollab, Space, SpaceRegistry

if TYPE_CHECKING:
    from playwright.async_api import Page

# (tool name, arguments, {"id", "index"}, run it) -> the step's reply. See ServerContext.
StepHook = Callable[[str, dict, dict, Callable[[], Awaitable[Any]]], Awaitable[Any]]


@dataclass(slots=True)
class ServerContext:
    config: Config
    session: BrowserSession
    audit: AuditLog
    collab: CollaborationState
    # Assembled from the rest when not supplied, so every existing construction
    # site keeps working unchanged.
    perms: PermissionStore | None = None
    consent: ConsentBroker | None = None
    guard: NavigationGuard | None = None
    claim_lock: asyncio.Lock | None = None
    """Serialises claiming and releasing. See claim_session."""
    downloads: Downloads | None = None
    """Judges every file a tab is offered, and saves the ones asked for. See downloads.py."""
    devtools: DevtoolsRecorder | None = None
    """The console and network log every tab feeds. See devtools.py."""
    snapshots: Snapshots | None = None
    """Named captures for screenshot(compare_to=...). See compare.py."""
    spaces: SpaceRegistry | None = None
    """Who holds the browser and what they hold (see spaces.py). Built from ``perms``,
    ``snapshots`` and ``collab`` when not supplied: with spaces off there is one space, and
    those three are its own objects, so every caller that reads them reads that space's."""
    activity: CallActivity | None = None
    """Which sessions have a call running, and when each one's last call ended (see
    activity.py): a session is idle only when it has none running, counted from the end of
    the last. Fed by the middleware ``tools.register_all`` adds."""
    step_hook: StepHook | None = None
    """Wraps each step ``run_steps`` runs, as a host's middleware wraps a tool call.

    ``run_steps`` calls its steps' tools directly, inside its own MCP request, so a host
    middleware (UAT: budget, trace, input guards) would see one call. A host that counts
    or guards calls sets this; ``run_steps`` hands it each step's tool name, arguments,
    ``{"id", "index"}`` and a callable that runs it, and returns what it returns."""
    challenges: ChallengeLedger | None = None
    """How often each bot check has stopped the agent. See challenge.py."""
    release_hooks: list = field(default_factory=list)
    """Called with a space's key (``"holder"`` with spaces off) when it lets go of the
    browser, before its tabs close: what a tool keeps per space (set_emulation's
    overrides and permission grants) goes with it, never to the next holder."""

    def __post_init__(self) -> None:
        # Spaces on: the takeover and the user's turn are each space's own. ``collab`` then
        # answers for the calling space; the one passed in is the template (and serves
        # anything outside a call, where no turn is ever open).
        base_collab = self.collab
        if self.config.spaces and not isinstance(self.collab, CallerCollab):
            self.collab = CallerCollab(lambda: self.spaces, base_collab)
        elif isinstance(self.collab, CallerCollab):
            base_collab = self.collab.base
        if self.perms is None:
            self.perms = PermissionStore(ttl_s=self.config.grant_ttl_s)
        if self.consent is None:
            self.consent = ConsentBroker(self.config, self.perms, self.audit, collab=self.collab)
        if self.guard is None:
            self.guard = NavigationGuard(self.config, self.perms, self.audit, collab=self.collab)
        if self.claim_lock is None:
            self.claim_lock = asyncio.Lock()
        if self.activity is None:
            self.activity = CallActivity()
        if self.challenges is None:
            self.challenges = ChallengeLedger()
        if self.downloads is None:
            self.downloads = Downloads(
                self.config,
                self.perms,
                self.audit,
                collab=self.collab,
                # Read when a file arrives, from a Playwright callback that cannot
                # ask the live request; the tools leave the session key on the guard.
                session_key=lambda: (
                    (CALLER.get() or "\x00nobody")
                    if self.spaces is not None and self.spaces.concurrent
                    else self.guard.session_key
                ),
            )
        if self.devtools is None:
            self.devtools = DevtoolsRecorder()
        if self.snapshots is None:
            self.snapshots = Snapshots()
        if self.spaces is None:
            self.spaces = SpaceRegistry(
                Space(perms=self.perms, snapshots=self.snapshots, collab=base_collab),
                concurrent=self.config.spaces,
            )
        if self.spaces.concurrent:
            # Every request, and every file, is judged against the space that owns the tab
            # it came from (see spaces.py); the cdp sidecar names the tab.
            spaces = self.spaces
            self.guard.key_of = lambda request: spaces.owner_of_target(
                getattr(request, "target_id", "") or ""
            )
            self.guard.target_attached = spaces.inherit_target
            self.guard.collab_of = spaces.collab_of
            self.downloads.collab_of = spaces.collab_of
            self.session.on_new_tab = lambda page: adopt_new_tab(self, page)
            self.downloads.owner_of = lambda page: (
                owner.key if (owner := spaces.owner_of_page(page)) is not None else None
            )
            # The console and network log too: each space reads its own tabs' entries.
            self.devtools.owner_of = self.downloads.owner_of
            # And native dialogs: a dialog is answered and reported by the space whose tab
            # raised it; a call's armed answer and acting span are its space's.
            dialogs = getattr(self.session, "dialogs", None)
            if dialogs is not None:
                dialogs.owner_of = self.downloads.owner_of
                dialogs.caller = CALLER.get
        self.audit.space_tag = lambda: space.tag if (space := self.space()) else None
        # The session puts this on every tab it adopts.
        self.session.download_handler = self.downloads.on_download
        # Called for every tab the session adopts, like a UAT run's observers. A test
        # double without the list simply records nothing.
        observers = getattr(self.session, "page_observers", None)
        if isinstance(observers, list) and self.devtools.attach not in observers:
            observers.append(self.devtools.attach)
        # The session puts this in front of the browser when it starts: as a Playwright
        # route handler (and, for redirect hops, the guard's request listener), or behind the
        # CDP sidecar, whichever config.guard_backend says.
        self.session.guard = self.guard

    def space(self) -> Space | None:
        """The space of the running call: the holder's with spaces off; with spaces on the
        caller's, or None outside a claimed call."""
        if self.spaces.concurrent:
            return self.spaces.caller()
        return self.spaces.holder

    @property
    def owner_session(self) -> str | None:
        """The one session allowed to drive this browser (the holder's space). See
        claim_session."""
        return self.spaces.holder.key

    @owner_session.setter
    def owner_session(self, key: str | None) -> None:
        self.spaces.holder.key = key

    @property
    def owner_seen_at(self) -> float:
        """When the owner last used the browser, for handing it on if they vanish."""
        return self.spaces.holder.seen_at

    @owner_seen_at.setter
    def owner_seen_at(self, at: float) -> None:
        self.spaces.holder.seen_at = at


def _live_session_id() -> str:
    try:
        from fastmcp.server.dependencies import get_context

        return get_context().session_id or "default"
    except Exception:  # noqa: BLE001 — no live request (tests, direct use)
        return "default"


def _conflict(ctx: ServerContext) -> dict:
    """The envelope a session that does not hold the browser gets back."""
    ctx.audit.record("session", {"holder": ctx.owner_session}, status="session_conflict")
    return {
        "status": "session_conflict",
        "reason": "Another session already holds this browser.",
        "hint": (
            "One browser is driven by one session at a time — approvals cannot be "
            "kept apart otherwise. The browser is handed on when the holder closes "
            f"it, or once it has been quiet for {ctx.config.owner_idle_timeout_s:.0f}s "
            "(no call running, no window with the person) — and the window closes with "
            "it. Or run a second server with its own data dir."
        ),
    }


async def release_ownership(ctx: ServerContext, *, close: bool) -> None:
    """Locked wrapper. See :func:`_release_ownership` for what it does.

    With spaces on it lets go of the *caller's* space only: its grants, captures and tabs
    (``close``); the others keep theirs, and the browser stays up while anyone needs it.
    """
    async with ctx.claim_lock:
        if ctx.spaces.concurrent:
            space = ctx.spaces.caller()
            if space is not None:
                await _release_space(ctx, space, close=close)
            return
        await _release_ownership(ctx, close=close)


async def _release_space(ctx: ServerContext, space: Space, *, close: bool) -> None:
    """Spaces on: drop one space — its grants, captures and (``close``) its tabs.

    The browser itself closes only when no tab is left that anyone else needs: closing
    a headful Chrome's last window quits it, which another space or the user would feel.
    """
    await _run_release_hooks(ctx, space.key)
    space.release()
    ctx.spaces.remove(space)
    dialogs = getattr(ctx.session, "dialogs", None)
    if dialogs is not None:
        dialogs.forget(space.key)
    if not close:
        return
    mine = space.live_pages()
    others = [p for p in ctx.session.open_pages() if not any(p is m for m in mine)]
    if not others:
        await ctx.session.stop()
        return
    for page in mine:
        try:
            await page.close()
        except Exception:  # noqa: BLE001 — a tab that went first is closed all the same
            pass


async def _run_release_hooks(ctx: ServerContext, key: str | None) -> None:
    for hook in list(ctx.release_hooks):
        try:
            await hook(key)
        except Exception:  # noqa: BLE001 - one tool's cleanup must not keep the browser held
            pass


async def _release_ownership(ctx: ServerContext, *, close: bool) -> None:
    """Let go of the browser: grants go with the window, always.

    One function because the two ways this happens kept drifting apart. The
    grants must not survive either — an incoming session inheriting what the
    last one was approved for is the whole thing this boundary exists to stop.

    ``close`` is for handing a *running* browser to someone else: the previous
    holder's document is still loaded and can still start navigations, which the
    guard would judge, and charge, against whoever now holds the session.
    """
    await _run_release_hooks(ctx, "holder")
    # Grants, the user's turn and the captures: everything the holder's space earned.
    ctx.spaces.holder.release()
    if close:
        await ctx.session.stop()
    ctx.owner_session = None


async def claim_session(ctx: ServerContext, *, claim: bool = True) -> dict | None:
    """Bind this server to one session, or refuse. Returns an envelope on refusal.

    ``claim=False`` only checks. Reading is not driving: a passive client that
    claimed by reading could lock the browser it never uses, and — once an idle
    holder can be displaced — close the window of a session that was still
    working, on the strength of a screenshot.

    Storing grants per session is only half a defence. The other half is the
    enforcement layer knowing whose request it is judging. The route handler cannot:
    it has no way back to a request context, and Playwright hands it no frame at all
    for a popup's first request (measured 2026-12-02). Keyed by "whoever called last",
    one client's single-use approval would be spent by another's traffic. So by
    default the server serves one session at a time and says so.

    With spaces on (``LYRA_BROWSER_SPACES=1``, see spaces.py) every session gets a
    space instead, and the guard is the cdp sidecar, which does know: it attributes
    each document request to the tab (CDP target) it came from, records a popup's owner
    from its ``openerId`` and an out-of-process iframe's from its ``parentId`` the
    moment the target attaches, and judges the request against that space's grants.

    What is attributed: every document request and redirect hop of a space's tabs,
    their popups (``noopener`` ones too: Chrome still reports the opener, measured)
    and their iframes; the files they download. What is not: a tab no space opened
    (the user's, or one opened from outside the browser), a service or shared worker,
    anything the sidecar cannot name a target for — judged against nobody's grants,
    so refused. Shared regardless: the profile's cookies and storage, and the screen.
    """
    async with ctx.claim_lock:
        if ctx.spaces.concurrent:
            return await _claim_space(ctx)
        return await _claim_locked(ctx, claim=claim)


def _with_the_person(space: Space) -> bool:
    """Whether the space's window is the person's right now: a takeover not yet handed
    back, or an ``ask_user_to_do`` turn the agent has not taken back. The agent waits
    without calling then, often for minutes (a sign-in, a 2FA code), and the person is
    working in the window: that is not a session that went away, so it is never let go
    for idleness. Its quiet time starts again when the call that takes the window back
    ends."""
    return bool(space.collab.takeover or space.collab.user_turn)


async def _claim_space(ctx: ServerContext) -> None:
    """Spaces on: every session gets its own space, made on its first call — reading
    included, which needs a tab of its own to read. Never a conflict.

    The caller's key is set for the rest of this call (``spaces.CALLER``): the grants it
    buys, the refusals it reads and the tabs it may act on are its space's. A space idle
    past ``owner_idle_timeout_s`` is let go here, as a vanished holder is with spaces off.
    """
    key = _live_session_id()
    now = time.monotonic()
    space = ctx.spaces.get_or_create(key)
    space.seen_at = now
    CALLER.set(key)
    for other in ctx.spaces.all():
        # Idle is quiet: no call of its own running, for the timeout since the last ended.
        # A space part-way through a long call (a slow page, a consent dialog nobody has
        # answered yet) is working, not gone.
        idle_for = ctx.activity.quiet_for(other.key, other.seen_at, now)
        if (
            other is not space
            and idle_for > ctx.config.owner_idle_timeout_s
            and not _with_the_person(other)
        ):
            ctx.audit.record(
                "session",
                {"holder": other.tag, "idle_s": round(idle_for)},
                status="owner_timed_out",
            )
            await _release_space(ctx, other, close=True)
            ctx.activity.forget(other.key)
    return None


async def _claim_locked(ctx: ServerContext, *, claim: bool) -> dict | None:
    """The claim itself. Ownership is read, awaited across, and written here, so
    two sessions arriving together must not interleave — one would be admitted
    while the other's handoff erased it."""
    key = _live_session_id()
    if not claim:
        if ctx.owner_session is not None and ctx.owner_session != key and ctx.session.live:
            return _conflict(ctx)
        if ctx.owner_session == key:
            # Reading is using. It does not make anyone the driver, but a holder
            # part-way through a read-only pass is not idle — without this the
            # handoff would close the window they are reading from.
            ctx.owner_seen_at = time.monotonic()
        return None
    # Quiet since the later of its last call starting and its last call ending; zero while
    # one of its calls is still running, so a working holder is never displaced mid-call.
    idle_for = ctx.activity.quiet_for(ctx.owner_session, ctx.owner_seen_at)
    if (
        ctx.owner_session is not None
        and ctx.owner_session != key
        and idle_for > ctx.config.owner_idle_timeout_s
        and not _with_the_person(ctx.spaces.holder)
    ):
        # A holder that stops calling never gets to release: an HTTP client can
        # crash or drop with its window open, and closing is owner-only. Without
        # this the envelope tells the next session to wait for someone who is
        # already gone. Only an *idle* holder is displaced, never a working one.
        ctx.audit.record(
            "session",
            {"holder": ctx.owner_session, "idle_s": round(idle_for)},
            status="owner_timed_out",
        )
        await _release_ownership(ctx, close=True)
    elif ctx.owner_session is not None and not ctx.session.live:
        # A closed window has no holder. Ownership had no release path at all
        # before this, so "one session at a time" was really "the first session,
        # forever" — over HTTP the second client could never be served.
        await _release_ownership(ctx, close=False)
    if ctx.owner_session is None:
        ctx.owner_session = key
    elif ctx.owner_session != key:
        return _conflict(ctx)
    if ctx.guard is not None:
        ctx.guard.session_key = key
    ctx.owner_seen_at = time.monotonic()
    return None


def current_session_key(ctx: ServerContext) -> str:
    """The session this server is bound to (spaces on: the calling session)."""
    if ctx.spaces.concurrent:
        return CALLER.get() or _live_session_id()
    return ctx.owner_session or _live_session_id()


async def acquire_page(
    ctx: ServerContext, *, claim: bool = True
) -> tuple[Page | None, dict | None]:
    """Get the active page, or an envelope to return as-is.

    Centralises the "no browser installed" degradation so every tool stays usable
    for an end user who only has VEGA.app and may not have Chrome yet.

    Only a claiming caller may bring a closed browser back. A read gets the
    ``browser_closed`` envelope instead: it can use a tab that is still open, but
    putting a window back on the screen the user closed is not something reading does.
    """
    conflict = await claim_session(ctx, claim=claim)
    if conflict is not None:
        return None, conflict
    if claim:
        # A call that drives the browser: what a handle_dialog answer is bound to. A read
        # does not count, so it neither spends the answer nor outlives it.
        ctx.session.dialogs.begin_call()
    try:
        if ctx.spaces.concurrent:
            return await _space_page(ctx, ctx.spaces.caller(), revive=claim), None
        if claim:
            return await ctx.session.page(), None
        return await ctx.session.page(revive=False), None
    except BrowserUnavailable as exc:
        ctx.audit.record("open_browser", status="browser_unavailable")
        return None, exc.envelope()
    except BrowserClosed as exc:
        return None, exc.envelope()
    except GuardLost as exc:
        return None, exc.envelope()


# -- spaces on: tabs ------------------------------------------------------------------


async def _space_page(ctx: ServerContext, space: Space, *, revive: bool) -> Page:
    """The tab ``space`` works in: its active tab, else its newest, else a new one.

    Never another space's tab, and never one no space opened (the user's). The first
    space to call on a freshly launched browser is given its first tab.
    """
    await ctx.spaces.settle()
    async with ctx.spaces.lock:
        if space.page is not None and not space.page.is_closed() and space.owns(space.page):
            return space.page
        live = space.live_pages()
        if live:
            space.page = live[-1]
            return space.page
        if not revive and not ctx.session.live and getattr(ctx.session, "_launched_once", False):
            raise BrowserClosed()
        page = None
        if not ctx.session.live:
            first = await ctx.session.page(revive=revive)
            if ctx.spaces.owner_of_page(first) is None:
                page = first
        if page is None:
            # Headful, a space works in a window of its own: its tabs never land among
            # another session's, and the user can tell whose window is whose.
            page = await ctx.session.new_tab(new_window=ctx.config.attended)
        await _give(ctx, space, page)
        return page


async def _give(ctx: ServerContext, space: Space, page: Page) -> None:
    """Make ``page`` one of ``space``'s tabs (and its active one), with its CDP target."""
    space.pages.append(page)
    space.page = page
    target = await target_id_of(page)
    if target:
        ctx.spaces.assign_target(target, space)


def adopt_new_tab(ctx: ServerContext, page: Page) -> None:
    """Spaces on: a tab the browser opened. A popup is its opener's space's, which then
    works in it (as a single holder follows onto a popup); a tab with no opener in any
    space is the user's. Settled before the next call picks a tab (``spaces.settle``)."""

    async def adopt() -> None:
        try:
            opener = await page.opener()
        except Exception:  # noqa: BLE001 — no opener we can name: the user's
            opener = None
        owner = ctx.spaces.owner_of_page(opener) if opener is not None else None
        if owner is None or ctx.spaces.owner_of_page(page) is not None:
            return
        async with ctx.spaces.lock:
            await _give(ctx, owner, page)

    ctx.spaces.track(asyncio.ensure_future(adopt()))


def visible_pages(ctx: ServerContext) -> list[Page]:
    """The tabs the caller may see and act on: all of them with spaces off, its own with
    spaces on."""
    if ctx.spaces.concurrent:
        space = ctx.spaces.caller()
        return space.live_pages() if space is not None else []
    return ctx.session.open_pages()


def tab_info_of(ctx: ServerContext) -> dict[str, int | None]:
    """``tab_count`` and ``active_index`` as the caller sees them (spaces on: its own tabs,
    indexed as in the whole browser, which is how ``tabs`` names them)."""
    if not ctx.spaces.concurrent:
        return ctx.session.tab_info()
    space = ctx.spaces.caller()
    mine = visible_pages(ctx)
    every = ctx.session.open_pages()
    active = next((i for i, p in enumerate(every) if space is not None and p is space.page), None)
    return {"tab_count": len(mine), "active_index": active}


async def activate_tab(ctx: ServerContext, page: Page) -> bool:
    """Make ``page`` the tab the caller works in; False when it closed first."""
    if not ctx.spaces.concurrent:
        return await ctx.session.activate(page)
    space = ctx.spaces.caller()
    if space is None or page.is_closed() or not space.owns(page):
        return False
    space.page = page
    return await ctx.session._to_front(page)


async def close_tab(ctx: ServerContext, page: Page) -> Page:
    """Close one of the caller's tabs; return the tab it works in afterwards.

    Spaces on: the browser is never left without a window (closing headful Chrome's last
    one quits it), so the caller is given a new tab first when this is the last of all.
    """
    if not ctx.spaces.concurrent:
        return await ctx.session.close_page(page)
    space = ctx.spaces.caller()
    assert space is not None and space.owns(page)
    if not [p for p in ctx.session.open_pages() if p is not page]:
        async with ctx.spaces.lock:
            await _give(ctx, space, await ctx.session.new_tab())
    try:
        opener = await page.opener()
    except Exception:  # noqa: BLE001 — no opener to go back to
        opener = None
    await page.close()
    space.live_pages()
    if space.page is page:
        space.page = opener if opener is not None and space.owns(opener) else None
    return await _space_page(ctx, space, revive=True)
