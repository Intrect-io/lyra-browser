"""Which sessions have a call running, and when each one's last call ended.

A holder (spaces off) or a space (spaces on) that goes quiet for ``owner_idle_timeout_s``
is let go on the next call of another session, its tabs closed: that is how a client that
crashed with the window open stops blocking everyone else. "Quiet" has to mean quiet. A
session in the middle of a call is working, however long the call takes (a slow page, a
long ``wait_for``, a consent dialog the person has not answered yet), and its quiet time
starts when that call ends, not when it began.

``CallActivity`` keeps that per MCP session id, and ``ActivityMiddleware`` feeds it: every
tool call is counted in for its session before the tool runs and counted out after,
whatever the tool did (returned, raised, or was cancelled). ``tools.register_all`` adds
the middleware, so every server built from lyra's tools has it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from fastmcp.server.middleware import Middleware, MiddlewareContext


class CallActivity:
    """Calls in flight and the end of the last call, per session key."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._in_flight: dict[str, int] = {}
        self._ended: dict[str, float] = {}

    @contextmanager
    def call(self, key: str) -> Iterator[None]:
        """Count one call of ``key`` for as long as the block runs."""
        self._in_flight[key] = self._in_flight.get(key, 0) + 1
        try:
            yield
        finally:
            left = self._in_flight.get(key, 1) - 1
            if left > 0:
                self._in_flight[key] = left
            else:
                self._in_flight.pop(key, None)
            self._ended[key] = self._clock()

    def busy(self, key: str | None) -> bool:
        """Whether ``key`` has a call running right now."""
        return key is not None and self._in_flight.get(key, 0) > 0

    def quiet_for(self, key: str | None, seen_at: float, now: float | None = None) -> float:
        """Seconds since ``key`` last did anything: the later of ``seen_at`` (when its last
        call was seen starting) and the end of its last call. Zero while a call runs."""
        if self.busy(key):
            return 0.0
        last = max(seen_at, self._ended.get(key, seen_at) if key is not None else seen_at)
        return (self._clock() if now is None else now) - last

    def forget(self, key: str | None) -> None:
        """Drop what is known of a session that has been let go."""
        if key is not None and not self.busy(key):
            self._ended.pop(key, None)


class ActivityMiddleware(Middleware):
    """Counts every tool call in for its session while it runs."""

    def __init__(self, activity: CallActivity, key_of: Callable[[], str]) -> None:
        self._activity = activity
        self._key_of = key_of

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        with self._activity.call(self._key_of()):
            return await call_next(context)
