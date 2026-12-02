"""A navigation an action started and the browser never committed.

While a main-frame navigation is pending, the page's own context does not answer
(measured; see ``enforcement.stop_loading``), so a tool that merely stopped waiting for it
would hand back a tab nobody can read: the next ``read_page`` hangs with it. A tool that
gives up on such a navigation therefore stops the load, which leaves the previous document
standing and usable, and names where the tab was going so the caller can decide.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urldefrag

from ..enforcement import stop_loading
from ..origin import parse_origin

_STOPPED = (
    "The navigation to pending_url had not committed after {ms}ms and was stopped: the tab "
    "is still on url and can be read and used. "
)
# navigate can simply be repeated. An action was delivered and started the load, so the
# way to reach a slow page is navigate; only a form it sent is lost that way.
_RETRY = {
    "navigate": "If that site is only slow, navigate there again with a larger timeout_ms.",
}
_RETRY_ACTION = (
    "The action was delivered. Do not click again or press again to retry a slow page: "
    "navigate to pending_url with a larger timeout_ms. Only when it sent a form (navigating "
    "would not resend it) repeat it, with a larger timeout_ms."
)
_NOT_STOPPED_HINT = (
    "The navigation to pending_url had not committed after {ms}ms and could not be stopped "
    "({why}): the tab may not answer until it does. get_url says where it stands."
)


def timed_out(exc: BaseException) -> bool:
    """Whether the driver gave up waiting.

    By class name rather than ``isinstance``: playwright and its patchright fork
    each define a ``TimeoutError`` of their own, and importing either here would
    pin the driver before the session has chosen one.
    """
    return any(cls.__name__ == "TimeoutError" for cls in type(exc).__mro__)


def _bare(url: str) -> str:
    return urldefrag(url)[0]


def _main_document(page: Any, request: Any) -> bool:
    """Whether ``request`` loads ``page``'s main-frame document."""
    try:
        return bool(request.is_navigation_request()) and request.frame == page.main_frame
    except Exception:  # noqa: BLE001 — no frame (a worker's request) is not ours
        return False


class PendingNavigation:
    """Watches one page, for the length of one action, for main-frame navigations.

    ``pending()`` is the URL the last one was going to, while the tab is not there:
    empty when none started or when it committed.
    """

    def __init__(self, page: Any) -> None:
        self._page = page
        self._url = ""

    def _on_request(self, request: Any) -> None:
        if _main_document(self._page, request):
            self._url = request.url

    def start(self) -> PendingNavigation:
        on = getattr(self._page, "on", None)
        if on is not None:
            on("request", self._on_request)
        return self

    def stop(self) -> None:
        remove = getattr(self._page, "remove_listener", None)
        if remove is not None:
            try:
                remove("request", self._on_request)
            except Exception:  # noqa: BLE001 — a closed page drops its listeners itself
                pass

    def pending(self) -> str:
        if not self._url:
            return ""
        return "" if _bare(self._url) == _bare(getattr(self._page, "url", "")) else self._url

    async def stop_into(
        self, ctx: Any, reply: dict, *, tool: str, timeout_ms: int, asked: str = ""
    ) -> bool:
        """Stop the pending load, if there is one, and say so in ``reply``.

        ``asked`` is the URL the tool itself sent the tab to: pending too when no request
        was seen and the tab has not moved. Adds ``pending_url``, ``stopped`` and a
        ``hint``, and re-reads ``url``. Audited as ``pending_navigation``. Returns whether
        there was one; never raises.
        """
        url = self.pending()
        if not url and asked and not self._url:
            url = "" if _bare(asked) == _bare(getattr(self._page, "url", "")) else asked
        if not url:
            return False
        reply["pending_url"] = url
        origin = parse_origin(url).describe()
        try:
            await stop_loading(self._page)
        except Exception as exc:  # noqa: BLE001 — reported, never raised
            why = type(exc).__name__
            reply["stopped"] = False
            reply["hint"] = _NOT_STOPPED_HINT.format(ms=timeout_ms, why=why)
            ctx.audit.record(
                tool, status="pending_navigation", detail=f"not stopped ({why})", origin=origin
            )
            return True
        reply["stopped"] = True
        reply["url"] = getattr(self._page, "url", reply.get("url", ""))
        reply["hint"] = _STOPPED.format(ms=timeout_ms) + _RETRY.get(tool, _RETRY_ACTION)
        ctx.audit.record(tool, status="pending_navigation", detail="stopped", origin=origin)
        return True
