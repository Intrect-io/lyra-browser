"""Spaces: what one MCP session holds in the browser, kept apart from every other session's.

A space is the state that belongs to whoever drives the browser, and must never pass to
the next driver: the grants it was approved for, the named captures it took, the turn it
handed to the user, and when it last made a call (the idle timer that lets a vanished
holder be displaced). Releasing a space drops all of it at once — the one boundary
``context._release_ownership`` exists to keep.

Today the browser serves one session at a time (``claim_session``), so the registry holds
exactly one space, whose holder changes hands. The objects a space owns are the very ones
the rest of the server was built around (``ServerContext.perms``, ``.snapshots``,
``.collab``): this module gives them an owner without changing what any of them does.
Serving several spaces at once is opt-in and needs the guard to know whose page a request
came from; that is not this module's to decide.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .approval import CollaborationState
from .compare import Snapshots
from .permission import PermissionStore


@dataclass(slots=True, eq=False)
class Space:
    """One session's share of the browser."""

    perms: PermissionStore
    """The grants this space's holder was approved for."""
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

    def release(self) -> None:
        """Drop what the holder earned: grants, the user's turn, captures.

        The holder itself is let go by the caller once the window has been dealt with,
        so a close in between still runs under the outgoing holder.
        """
        self.perms.revoke_all()
        # A step the outgoing holder asked the user to do is not the incoming one's.
        self.collab.end_user_turn()
        # Captures of the outgoing holder's pages are theirs, like the grants.
        if self.snapshots is not None:
            self.snapshots.clear()


@dataclass(slots=True)
class SpaceRegistry:
    """The spaces of one server. With spaces off (the only mode so far) there is one."""

    holder: Space
    """The space the one session driving the browser holds."""
    _all: list[Space] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self._all:
            self._all.append(self.holder)

    def all(self) -> list[Space]:
        return list(self._all)

    def __len__(self) -> int:
        return len(self._all)
