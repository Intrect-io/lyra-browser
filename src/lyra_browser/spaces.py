"""Spaces: what one MCP session holds in the browser, kept apart from every other session's.

A space is the state that belongs to whoever drives the browser, and must never pass to
another driver: the grants it was approved for, the named captures it took, the turn it
handed to the user, its tabs, and when it last made a call (the idle timer that lets a
vanished holder be displaced). Releasing a space drops all of it at once.

**Spaces off** (the default): the browser serves one session at a time
(``context.claim_session``). The registry holds exactly one space, whose holder changes
hands, and the objects it owns are the very ones the rest of the server was built around
(``ServerContext.perms``, ``.snapshots``, ``.collab``).

**Spaces on** (``LYRA_BROWSER_SPACES=1``): every MCP session gets a space of its own in the
one browser, created on its first call. What keeps them apart:

- *Grants* stay in the context's one ``PermissionStore``, which has always been keyed by
  session: a space's grants are the ones under its key, and releasing it revokes those
  alone.
- *Requests* are judged against the space that owns the page (or iframe) they came from,
  never against whoever called last: the cdp sidecar records each target's owner when it
  attaches — a popup inherits its opener's, an out-of-process iframe its parent page's —
  and the guard looks the owner up by target id. A request no space owns is judged
  against no grants at all.
- *Tabs*: a space acts only on the tabs it opened (and their popups). A tab no space
  opened is the user's.
- *Captures* are per space.

- *The user's turn and a takeover* are per space: one session handing the browser to the
  user stands only its own tools down and waves through only its own tabs' navigations.
- *Windows*: headful, each space works in a window of its own.

Shared, by the nature of one browser: cookies and storage (one profile), and what the
user can see on the screen.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from .approval import CollaborationState
from .compare import Snapshots
from .permission import PermissionStore

# The key of the space whose MCP call is running, set when the call claims (spaces on).
# Code that runs inside a tool call reads it; the guard's handlers, which run outside any
# call, attribute by target instead.
CALLER: ContextVar[str | None] = ContextVar("lyra_space_caller", default=None)


def tag_for(key: str) -> str:
    """A short, stable label for a session key, for audit rows (never the key itself)."""
    return "s-" + hashlib.sha256(key.encode()).hexdigest()[:8]


@dataclass(slots=True, eq=False)
class Space:
    """One session's share of the browser."""

    perms: PermissionStore
    """The grants store (shared by all spaces when spaces are on; theirs are under ``key``)."""
    snapshots: Snapshots | None
    """Its named captures (``screenshot(name=...)``)."""
    collab: CollaborationState
    """Its takeover and user-turn state."""
    key: str | None = None
    """The MCP session holding it; None while nobody does."""
    seen_at: float = 0.0
    """When the holder last used the browser (monotonic seconds)."""
    tag: str | None = None
    """Written as ``space`` on every audit row while set. None while spaces are off, so
    the trail keeps the shape it always had."""
    shared_perms: bool = False
    """True when ``perms`` is shared with other spaces: release then revokes only ``key``."""
    page: Any = None
    """The tab it works in (spaces on)."""
    pages: list[Any] = field(default_factory=list)
    """The tabs it owns, oldest first (spaces on)."""
    targets: set[str] = field(default_factory=set)
    """CDP target ids of its tabs and their iframes (spaces on)."""

    def release(self) -> None:
        """Drop what the holder earned: grants, the user's turn, captures.

        The holder itself is let go by the caller once the window has been dealt with,
        so a close in between still runs under the outgoing holder.
        """
        if self.shared_perms:
            if self.key is not None:
                self.perms.revoke_all(self.key)
        else:
            self.perms.revoke_all()
        # A step the outgoing holder asked the user to do is not the incoming one's.
        self.collab.end_user_turn()
        # Captures of the outgoing holder's pages are theirs, like the grants.
        if self.snapshots is not None:
            self.snapshots.clear()

    def live_pages(self) -> list[Any]:
        """Its tabs that are still open, oldest first."""
        self.pages = [p for p in self.pages if not p.is_closed()]
        return list(self.pages)

    def owns(self, page: Any) -> bool:
        return any(p is page for p in self.pages)


@dataclass(slots=True)
class SpaceRegistry:
    """The spaces of one server.

    Spaces off: exactly one, ``holder``. Spaces on: one per session key, made on the
    session's first call; ``holder`` is then only the template the others copy.
    """

    holder: Space
    """Spaces off: the space the one session driving the browser holds."""
    concurrent: bool = False
    _all: list[Space] = field(default_factory=list)
    _by_key: dict[str, Space] = field(default_factory=dict)
    _target_owner: dict[str, str] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    """Serialises who gets which tab (spaces on)."""
    _adopting: set[asyncio.Future] = field(default_factory=set)

    def track(self, task: asyncio.Future) -> None:
        """A new tab being given to its opener's space; ``settle`` waits for it."""
        self._adopting.add(task)
        task.add_done_callback(self._adopting.discard)

    async def settle(self) -> None:
        """Return once every new tab has been given its owner."""
        while pending := [t for t in self._adopting if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    def __post_init__(self) -> None:
        if not self._all and not self.concurrent:
            self._all.append(self.holder)

    def all(self) -> list[Space]:
        return list(self._all)

    def __len__(self) -> int:
        return len(self._all)

    # -- spaces on --------------------------------------------------------------------

    def get(self, key: str | None) -> Space | None:
        return self._by_key.get(key) if key is not None else None

    def get_or_create(self, key: str) -> Space:
        """The space of session ``key``, made on its first call."""
        space = self._by_key.get(key)
        if space is None:
            space = Space(
                perms=self.holder.perms,
                snapshots=Snapshots(),
                # Its own takeover and user turn: one session handing over never waves
                # through another's navigations.
                collab=CollaborationState(require_approval=self.holder.collab.require_approval),
                key=key,
                tag=tag_for(key),
                shared_perms=True,
            )
            self._by_key[key] = space
            self._all.append(space)
        return space

    def remove(self, space: Space) -> None:
        """Forget a released space and every target it owned."""
        self._by_key.pop(space.key or "", None)
        self._all = [s for s in self._all if s is not space]
        for target in space.targets:
            if self._target_owner.get(target) == space.key:
                del self._target_owner[target]
        space.targets.clear()

    def caller(self) -> Space | None:
        """The space of the MCP call that is running (spaces on), else None."""
        return self.get(CALLER.get())

    def collab_of(self, key: str | None) -> CollaborationState | None:
        """The takeover and user-turn state of session ``key``'s space, if it has one."""
        space = self.get(key)
        return space.collab if space is not None else None

    def owner_of_page(self, page: Any) -> Space | None:
        return next((s for s in self._all if s.owns(page)), None)

    # -- targets (the guard's view) ------------------------------------------------------

    def owner_of_target(self, target_id: str) -> str | None:
        """The session key that owns a CDP target, or None (the user's, or unknown)."""
        return self._target_owner.get(target_id)

    def assign_target(self, target_id: str, space: Space) -> None:
        if not target_id or space.key is None:
            return
        self._target_owner[target_id] = space.key
        space.targets.add(target_id)

    def inherit_target(self, target_id: str, from_target: str | None) -> str | None:
        """Give a new target (a popup, an out-of-process iframe) its opener's or parent's
        owner, at once: its first request may be paused before any other code runs."""
        owner = self._target_owner.get(from_target or "")
        space = self._by_key.get(owner or "")
        if space is None:
            return None
        self.assign_target(target_id, space)
        return owner

    def forget_target(self, target_id: str) -> None:
        owner = self._target_owner.pop(target_id, None)
        space = self._by_key.get(owner or "")
        if space is not None:
            space.targets.discard(target_id)


class CallerCollab:
    """``ServerContext.collab`` with spaces on: the calling space's takeover and user turn.

    Every tool reads and changes ``ctx.collab`` inside its call; this hands each to the
    caller's own ``CollaborationState``. Outside a call (no caller) it answers with
    ``base``, where no turn is ever opened. The guard and downloads, which run outside
    any call, ask ``SpaceRegistry.collab_of`` for the owner of the tab instead.
    """

    __slots__ = ("_registry", "base")

    def __init__(self, registry: Any, base: CollaborationState) -> None:
        object.__setattr__(self, "_registry", registry)
        object.__setattr__(self, "base", base)

    def _target(self) -> CollaborationState:
        registry = self._registry()
        space = registry.caller() if registry is not None else None
        return space.collab if space is not None else self.base

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._target(), name, value)
