"""``NativePage``: one tab, driven over its own flat DevTools session.

The slice of Playwright's ``Page`` that lyra uses (``docs`` of the native driver list
it), built from CDP:

- navigation (``goto``/``go_back``/``reload``) from ``Page.navigate`` and the history
  commands, waited on through ``Page.lifecycleEvent`` for the loader the navigation
  created, and answered with the document's ``Network.responseReceived``;
- scripts through ``evaluate`` (see ``evaluate.py``: isolated world by default, never
  ``Runtime.enable``);
- dialogs, downloads, screenshots, and the tab itself (front, close, opener).

Errors are worded as Playwright words them, because the tools read the words
(``errors.py``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .dialog import Dialog
from .errors import Error, ProtocolError, TargetClosedError, timeout_error, with_call_log
from .evaluate import (
    CONTEXT_DESTROYED,
    MAIN,
    NO_ARG,
    UTILITY_WORLD,
    WorldCache,
    call_argument,
    decode_result,
    is_stale_context,
)
from .events import (
    OBSERVER_EVENTS,
    RUNTIME_EVENTS,
    ConsoleMessage,
    ObservedResponse,
    PageError,
    Request,
    url_matcher,
)
from .frames import FrameRef, FrameTracker
from .input import Keyboard, Mouse
from .locator import FrameLocator, Locator

if TYPE_CHECKING:
    from .context import NativeContext
    from .download import Download

INIT_TIMEOUT_S = 10.0
DEFAULT_TIMEOUT_MS = 30_000.0
# Page.lifecycleEvent names for each ``wait_until``. "commit" is the frame navigating.
_LIFECYCLE = {"domcontentloaded": "DOMContentLoaded", "load": "load", "networkidle": "networkIdle"}
_WAIT_UNTIL = frozenset({"commit", *_LIFECYCLE})


class Response:
    """The document response of a navigation: what ``navigation.py`` reads."""

    def __init__(self, params: dict) -> None:
        response = params.get("response") or {}
        self.url: str = response.get("url", "")
        self.status: int = int(response.get("status") or 0)
        self.status_text: str = response.get("statusText", "")
        self.headers: dict[str, str] = {
            str(k).lower(): str(v) for k, v in (response.get("headers") or {}).items()
        }

    @property
    def ok(self) -> bool:
        return self.status == 0 or 200 <= self.status < 300


class _Outcome:
    """What a history navigation (back, reload) turned into, as the frame reports it.

    A stop counts only after this navigation has started loading. The document that was
    there before still reports its own ``frameStoppedLoading`` a moment after its
    ``load`` event; taken at face value, that late stop settled a ``go_back`` or
    ``reload`` sent right after a ``goto`` as "stopped" before Chrome had begun it
    (measured: native failed cdp_guard's back/reload case 2 runs of 3, Playwright 0).
    """

    def __init__(self) -> None:
        self.future: asyncio.Future[tuple[str, str | None]] = (
            asyncio.get_running_loop().create_future()
        )
        self.started = False

    def settle(self, kind: str, value: str | None = None) -> None:
        if kind == "stopped" and not self.started:
            return  # the previous document's stop, not ours
        if not self.future.done():
            self.future.set_result((kind, value))


_FETCH_TOP_DOCUMENTS = {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]}


class NativePage:
    def __init__(
        self, context: NativeContext, target_id: str, session: str, opener_id: str | None, url: str
    ) -> None:
        self._context = context
        self.target_id = target_id
        self._session = session
        self._opener_id = opener_id
        self._url = url
        self._closed = False
        self._handlers: dict[str, list[Callable]] = {}
        self._worlds = WorldCache()
        self._frames: set[str] = {target_id}
        self._frame_urls: dict[str, str] = {}
        self._loader: str | None = None
        # Main-frame commits, numbered, so a navigation can tell its own commit from
        # one that replaced it.
        self._commit_seq = 0
        self._commits: list[tuple[int, str]] = []
        self._lifecycle: dict[str, set[str]] = {}
        self._responses: dict[str, Response] = {}
        # Set by enable_request_filter: a predicate over paused document requests.
        self._request_filter: Callable[[dict], bool] | None = None
        self._waiters: list[Callable[[], None]] = []
        self._outcome: _Outcome | None = None
        self._failed_loads: dict[str, str] = {}
        self._requests: dict[str, Request] = {}
        self._timeout_default: float | None = None
        self._nav_requests = 0
        self._stops = 0
        self._runtime_on = False
        self.keyboard = Keyboard(self)
        self.mouse = Mouse(self, self.keyboard)
        self._frame_map = FrameTracker(self)
        # aria-ref -> (frame id, backend node id), from the latest snapshot only.
        self._refs: dict[str, tuple[str, int]] = {}
        # Stable within one document: (frame id, backend node id) -> ref, frame -> prefix.
        self._ref_ids: dict[tuple[str, int], str] = {}
        self._ref_counts: dict[str, int] = {}
        self._frame_prefixes: dict[str, str] = {}

    # -- plumbing -------------------------------------------------------------------

    @property
    def context(self) -> NativeContext:
        return self._context

    @property
    def url(self) -> str:
        return self._url

    @property
    def main_frame_id(self) -> str:
        return self.target_id

    def owns_frame(self, frame_id: str) -> bool:
        return frame_id in self._frames

    async def _send(
        self, method: str, params: dict | None = None, *, timeout: float | None = None
    ) -> dict:
        if self._closed:
            raise TargetClosedError()
        return await self._context._conn.send(
            method, params, session=self._session, timeout=timeout
        )

    async def _send_on(
        self, session: str, method: str, params: dict | None = None, *, timeout: float | None = None
    ) -> dict:
        """A command to one of this page's sessions (its own, or an OOPIF's)."""
        if self._closed:
            raise TargetClosedError()
        return await self._context._conn.send(method, params, session=session, timeout=timeout)

    def _default_timeout(self) -> float:
        """``set_default_timeout`` on this page, else on the context, else 30 s."""
        if self._timeout_default is not None:
            return self._timeout_default
        return self._context._timeout_default or DEFAULT_TIMEOUT_MS

    def set_default_timeout(self, timeout: float) -> None:
        self._timeout_default = float(timeout)

    def set_default_navigation_timeout(self, timeout: float) -> None:
        self._timeout_default = float(timeout)

    def _frame(self, frame_id: str) -> FrameRef:
        return self._frame_map.frame(frame_id)

    def _on(self, method: str, handler: Callable[[dict], None]) -> None:
        self._context._conn.on(method, lambda params, _s: handler(params), session=self._session)

    def _emit(self, event: str, *args: Any) -> None:
        for handler in list(self._handlers.get(event, ())):
            try:
                handler(*args)
            except Exception:  # noqa: BLE001 — a listener's failure is its own
                pass

    def _notify(self) -> None:
        for waiter in list(self._waiters):
            waiter()

    async def _initialize(
        self, *, headless_viewport: dict | None, screen: dict | None, block_service_workers: bool
    ) -> None:
        """Subscribe and enable what this page needs, in one round of commands."""
        self._on("Page.frameNavigated", self._on_frame_navigated)
        self._on("Page.navigatedWithinDocument", self._on_within_document)
        self._on("Page.frameAttached", lambda p: self._frames.add(p.get("frameId", "")))
        self._on("Page.frameDetached", self._on_frame_detached)
        self._on("Page.lifecycleEvent", self._on_lifecycle)
        self._on("Page.frameStartedLoading", self._on_started_loading)
        self._on("Page.frameStoppedLoading", self._on_stopped_loading)
        self._on("Page.frameRequestedNavigation", self._on_requested_navigation)
        self._on("Page.javascriptDialogOpening", self._on_dialog)
        self._on("Network.requestWillBeSent", self._on_request)
        self._on("Network.responseReceived", self._on_response)
        self._on("Network.loadingFinished", self._on_loading_finished)
        self._on("Network.loadingFailed", self._on_loading_failed)
        commands = [
            self._send("Page.enable", timeout=INIT_TIMEOUT_S),
            # A page the window does not focus (headless, a background tab) still takes
            # keys and reports document.hasFocus(), as Playwright arranges it.
            self._send(
                "Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=INIT_TIMEOUT_S
            ),
            self._send("Page.setLifecycleEventsEnabled", {"enabled": True}, timeout=INIT_TIMEOUT_S),
            self._send("Network.enable", timeout=INIT_TIMEOUT_S),
        ]
        if block_service_workers:
            commands.append(
                self._send(
                    "Network.setBypassServiceWorker", {"bypass": True}, timeout=INIT_TIMEOUT_S
                )
            )
        if headless_viewport:
            metrics = {
                "width": headless_viewport["width"],
                "height": headless_viewport["height"],
                "deviceScaleFactor": 1,
                "mobile": False,
            }
            if screen:
                metrics["screenWidth"] = screen["width"]
                metrics["screenHeight"] = screen["height"]
            commands.append(
                self._send("Emulation.setDeviceMetricsOverride", metrics, timeout=INIT_TIMEOUT_S)
            )
        await asyncio.gather(*commands)
        await self._frame_map.watch(self._session)
        tree = await self._send("Page.getFrameTree", timeout=INIT_TIMEOUT_S)
        self._absorb_tree(tree.get("frameTree") or {})

    def _absorb_tree(self, node: dict) -> None:
        frame = node.get("frame") or {}
        if frame.get("id"):
            self._frames.add(frame["id"])
            self._frame_urls[frame["id"]] = frame.get("url", "") + frame.get("urlFragment", "")
            if not frame.get("parentId"):
                self._url = frame.get("url", self._url) + frame.get("urlFragment", "")
                self._loader = frame.get("loaderId", self._loader)
        for child in node.get("childFrames") or ():
            self._absorb_tree(child)

    # -- events -----------------------------------------------------------------------

    def _on_frame_navigated(self, params: dict) -> None:
        frame = params.get("frame") or {}
        frame_id = frame.get("id", "")
        self._frames.add(frame_id)
        self._frame_urls[frame_id] = frame.get("url", "") + frame.get("urlFragment", "")
        self._worlds.forget(frame_id)
        if frame.get("parentId"):
            return
        self._url = frame.get("url", "") + frame.get("urlFragment", "")
        self._loader = frame.get("loaderId")
        # A new document: its elements are new, and so are their refs.
        self._ref_ids.clear()
        self._ref_counts.clear()
        self._frame_prefixes.clear()
        self._commit_seq += 1
        self._commits.append((self._commit_seq, self._loader or ""))
        del self._commits[:-32]
        if self._outcome is not None and self._loader:
            self._outcome.settle("navigated", self._loader)
        self._notify()

    def _on_within_document(self, params: dict) -> None:
        if params.get("frameId") == self.target_id:
            self._url = params.get("url", self._url)
            if self._outcome is not None:
                self._outcome.settle("same_document")
            self._notify()

    def _on_frame_detached(self, params: dict) -> None:
        frame_id = params.get("frameId", "")
        self._worlds.forget(frame_id)
        if frame_id != self.target_id:
            self._frames.discard(frame_id)
            self._frame_urls.pop(frame_id, None)

    def _on_lifecycle(self, params: dict) -> None:
        if params.get("frameId") != self.target_id:
            return
        loader = params.get("loaderId", "")
        name = params.get("name", "")
        if name == "init":
            self._lifecycle[loader] = set()
        else:
            self._lifecycle.setdefault(loader, set()).add(name)
        self._notify()

    def _on_started_loading(self, params: dict) -> None:
        if params.get("frameId") == self.target_id and self._outcome is not None:
            self._outcome.started = True

    def _on_stopped_loading(self, params: dict) -> None:
        if params.get("frameId") != self.target_id:
            return
        self._stops += 1
        if self._outcome is not None:
            self._outcome.settle("stopped")
        self._notify()

    def _on_requested_navigation(self, params: dict) -> None:
        if params.get("frameId") == self.target_id and params.get("disposition") == "currentTab":
            self._nav_requests += 1
            self._notify()

    def _nav_marks(self) -> tuple[int, int, int]:
        """(navigations requested, commits, loads stopped) of the main frame so far."""
        return self._nav_requests, self._commit_seq, self._stops

    async def _settle_scheduled(
        self,
        before: tuple[int, int, int],
        deadline: float,
        api: str,
        log: list[str],
        timeout_ms: float,
    ) -> None:
        """After an action: wait for a navigation it requested to commit, as Playwright does.

        Over when the frame commits, or the load stops (refused by the guard, a 204, a
        download), or a newer request replaces it. A navigation the action did not
        request (a timer that fires later) is not waited for.
        """
        await asyncio.sleep(0.05)  # the request event can trail the input's answer
        if self._nav_requests == before[0]:
            return
        log.append("  - waiting for scheduled navigations to finish")
        self._timeout_ms = timeout_ms
        await self._wait(
            lambda: self._commit_seq > before[1] or self._stops > before[2] or self._closed,
            deadline,
            api,
            log,
        )
        log.append("  - navigated")

    def _on_request(self, params: dict) -> None:
        if not self._observed():
            return
        request = Request(params, self)
        self._requests[params.get("requestId", "")] = request
        while len(self._requests) > 512:
            self._requests.pop(next(iter(self._requests)))
        self._emit("request", request)

    def _observed(self) -> bool:
        return any(self._handlers.get(event) for event in OBSERVER_EVENTS)

    def _on_response(self, params: dict) -> None:
        if self._observed():
            request = self._requests.get(params.get("requestId", ""))
            self._emit("response", ObservedResponse(params, request, self))
        if params.get("type") == "Document" and params.get("frameId") == self.target_id:
            loader = params.get("loaderId") or params.get("requestId", "")
            self._responses[loader] = Response(params)
            # Only the latest few matter: a goto reads its own right after it lands.
            while len(self._responses) > 16:
                self._responses.pop(next(iter(self._responses)))

    def _on_loading_finished(self, params: dict) -> None:
        if not self._observed():
            return
        request = self._requests.pop(params.get("requestId", ""), None)
        if request is not None:
            request._finished(params)
            self._emit("requestfinished", request)

    def _on_loading_failed(self, params: dict) -> None:
        if self._observed():
            request = self._requests.pop(params.get("requestId", ""), None)
            if request is not None:
                request.failure = params.get("errorText", "") or "failed"
                self._emit("requestfailed", request)
        if params.get("type") == "Document":
            self._failed_loads[params.get("requestId", "")] = params.get("errorText", "")
            while len(self._failed_loads) > 16:
                self._failed_loads.pop(next(iter(self._failed_loads)))

    def _on_dialog(self, params: dict) -> None:
        self._context._dialog_opened(Dialog(self, params))

    def _gone(self) -> None:
        """The target detached or the browser went away."""
        if self._closed:
            return
        self._closed = True
        if self._outcome is not None:
            self._outcome.settle("closed")
        self._notify()
        self._emit("close", self)

    # -- events for callers -----------------------------------------------------------

    def on(self, event: str, handler: Callable) -> None:
        """Playwright's ``page.on``; the handler gets the event's payload(s) — e.g.
        ``"download"`` hands over the ``Download``, ``"console"`` the ``ConsoleMessage``."""
        self._handlers.setdefault(event, []).append(handler)
        if event in RUNTIME_EVENTS and not self._runtime_on:
            self._enable_runtime()

    def off(self, event: str, handler: Callable) -> None:
        """Playwright's ``page.off``: undo ``on`` for exactly this pair."""
        handlers = self._handlers.get(event)
        if handlers and handler in handlers:
            handlers.remove(handler)
            if not handlers:
                del self._handlers[event]

    def _enable_runtime(self) -> None:
        """Console and page errors need Runtime.enable: only for a page someone observes."""
        self._runtime_on = True
        self._on("Runtime.consoleAPICalled", lambda p: self._emit("console", ConsoleMessage(p)))
        self._on("Runtime.exceptionThrown", lambda p: self._emit("pageerror", PageError(p)))
        if not self._closed:
            task = asyncio.ensure_future(self._send("Runtime.enable"))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())

    def remove_listener(self, event: str, handler: Callable) -> None:
        with contextlib.suppress(KeyError, ValueError):
            self._handlers[event].remove(handler)

    # -- navigation -------------------------------------------------------------------

    async def _wait(
        self, ready: Callable[[], bool], deadline: float, api: str, log: list[str]
    ) -> None:
        """Until ``ready()`` holds, the page closes (raise) or ``deadline`` passes (raise)."""
        loop = asyncio.get_running_loop()
        while not ready():
            if self._closed:
                raise TargetClosedError(
                    with_call_log(api, "Target page, context or browser has been closed", log)
                )
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise timeout_error(api, self._timeout_ms, log)
            event = asyncio.Event()
            self._waiters.append(event.set)
            try:
                await asyncio.wait_for(event.wait(), remaining)
            except TimeoutError:
                pass  # the loop re-reads ready() and raises the timeout with its call log
            finally:
                self._waiters.remove(event.set)

    def _first_commit_since(self, since: int) -> str | None:
        return next((loader for seq, loader in self._commits if seq > since), None)

    def _interrupted(self, api: str, url: str, log: list[str]) -> Error:
        return Error(
            with_call_log(
                api,
                f'Navigation to "{url}" is interrupted by another navigation to "{self._url}"',
                log,
            )
        )

    async def _settle_loader(
        self,
        loader: str,
        since: int,
        wait_until: str,
        deadline: float,
        api: str,
        log: list[str],
        url: str,
    ) -> Response | None:
        """Wait for ``loader`` to commit and reach ``wait_until``; its document response.

        The first main-frame commit after ``since`` decides: ours, or another navigation
        that got there first (Playwright's "interrupted by another navigation").
        """
        await self._wait(lambda: self._first_commit_since(since) is not None, deadline, api, log)
        if self._first_commit_since(since) != loader:
            raise self._interrupted(api, url, log)
        name = _LIFECYCLE.get(wait_until)
        if name is not None:
            await self._wait(
                lambda: name in self._lifecycle.get(loader, ()) or self._loader != loader,
                deadline,
                api,
                log,
            )
            if self._loader != loader:
                raise self._interrupted(api, url, log)
        return self._responses.get(loader)

    def _deadline(self, timeout: float | None) -> float:
        self._timeout_ms = self._default_timeout() if timeout is None else float(timeout)
        if self._timeout_ms <= 0:
            return float("inf")
        return asyncio.get_running_loop().time() + self._timeout_ms / 1000

    @staticmethod
    def _check_wait_until(api: str, wait_until: str) -> None:
        if wait_until not in _WAIT_UNTIL:
            raise Error(
                f"{api}: waitUntil: expected one of (load|domcontentloaded|networkidle|commit)"
            )

    async def goto(
        self,
        url: str,
        *,
        wait_until: str = "load",
        timeout: float | None = None,
        referer: str | None = None,
    ) -> Response | None:
        api = "Page.goto"
        self._check_wait_until(api, wait_until)
        deadline = self._deadline(timeout)
        log = [f'navigating to "{url}", waiting until "{wait_until}"']
        downloads_before = self._context._download_count(self)
        since = self._commit_seq
        params: dict = {"url": url, "frameId": self.target_id}
        if referer:
            params["referrer"] = referer
        # Chrome answers Page.navigate only once the server has (the response decides
        # whether this is a download), so a server that never answers would hold it past
        # any deadline: the command itself is bounded by it.
        left = deadline - asyncio.get_running_loop().time()
        try:
            result = await self._send(
                "Page.navigate", params, timeout=None if left == float("inf") else max(left, 0)
            )
        except TimeoutError:
            raise timeout_error(api, self._timeout_ms, log) from None
        error_text = result.get("errorText")
        if error_text:
            if await self._context._download_started(self, downloads_before):
                raise Error(with_call_log(api, "Download is starting", log))
            raise Error(with_call_log(api, f"{error_text} at {url}", log))
        loader = result.get("loaderId")
        if not loader:
            return None  # same-document: nothing new loads, Playwright answers null
        return await self._settle_loader(loader, since, wait_until, deadline, api, log, url)

    async def _history(
        self, api: str, command: Callable[[], Any], wait_until: str, timeout: float | None
    ) -> Response | None:
        self._check_wait_until(api, wait_until)
        deadline = self._deadline(timeout)
        log = [f'waiting for navigation until "{wait_until}"']
        failed_before = set(self._failed_loads)
        since = self._commit_seq
        self._outcome = outcome = _Outcome()
        try:
            await command()
            loop = asyncio.get_running_loop()
            try:
                kind, loader = await asyncio.wait_for(
                    asyncio.shield(outcome.future), max(0.0, deadline - loop.time())
                )
            except TimeoutError:
                raise timeout_error(api, self._timeout_ms, log) from None
        finally:
            self._outcome = None
        if kind == "closed":
            raise TargetClosedError(
                with_call_log(api, "Target page, context or browser has been closed", log)
            )
        if kind == "same_document":
            return None
        if kind == "stopped":
            new_failures = [
                self._failed_loads[k] for k in self._failed_loads if k not in failed_before
            ]
            reason = new_failures[-1] if new_failures else "net::ERR_ABORTED"
            raise Error(with_call_log(api, f"{reason}; maybe frame was detached?", log))
        assert loader is not None
        return await self._settle_loader(loader, since, wait_until, deadline, api, log, self._url)

    async def go_back(
        self, *, wait_until: str = "load", timeout: float | None = None
    ) -> Response | None:
        history = await self._send("Page.getNavigationHistory")
        index = history.get("currentIndex", 0)
        entries = history.get("entries") or []
        if index <= 0 or index > len(entries) - 1:
            return None
        entry_id = entries[index - 1]["id"]
        return await self._history(
            "Page.goBack",
            lambda: self._send("Page.navigateToHistoryEntry", {"entryId": entry_id}),
            wait_until,
            timeout,
        )

    async def reload(
        self, *, wait_until: str = "load", timeout: float | None = None
    ) -> Response | None:
        return await self._history(
            "Page.reload", lambda: self._send("Page.reload"), wait_until, timeout
        )

    def _loaded(self, name: str) -> bool:
        """Whether the current document reached lifecycle ``name``.

        A document that committed before this page was set up (the first about:blank)
        reported its lifecycle to nobody; it is taken as loaded, as Playwright takes it.
        """
        loader = self._loader
        if loader is None or loader not in self._lifecycle:
            return True
        return name in self._lifecycle[loader]

    async def wait_for_load_state(
        self, state: str = "load", *, timeout: float | None = None
    ) -> None:
        api = "Page.wait_for_load_state"
        name = _LIFECYCLE.get(state)
        if name is None:
            raise Error(f"{api}: state: expected one of (load|domcontentloaded|networkidle)")
        deadline = self._deadline(timeout)
        await self._wait(lambda: self._loaded(name), deadline, api, [f'waiting for "{state}"'])

    async def wait_for_url(
        self, url: Any, *, timeout: float | None = None, wait_until: str = "load"
    ) -> None:
        api = "Page.wait_for_url"
        matches = url_matcher(url)
        deadline = self._deadline(timeout)
        log = [f'waiting for navigation to "{url}" until "{wait_until}"']
        await self._wait(lambda: matches(self._url), deadline, api, log)
        name = _LIFECYCLE.get(wait_until)
        if name is not None:
            await self._wait(lambda: self._loaded(name), deadline, api, log)

    async def wait_for_function(
        self,
        expression: str,
        *,
        arg: Any = NO_ARG,
        timeout: float | None = None,
        polling: Any = "raf",
    ) -> Any:
        """Poll ``expression`` until it returns something truthy; that value.

        ``polling`` in milliseconds (``"raf"`` polls about every frame). A navigation in
        the middle is not an error: the next poll runs in the new document.
        """
        api = "Page.wait_for_function"
        deadline = self._deadline(timeout)
        interval = 0.016 if polling == "raf" else max(0.001, float(polling) / 1000)
        loop = asyncio.get_running_loop()
        while True:
            try:
                value = await self._run(api, expression, arg, None, self.target_id)
            except Error as exc:
                if CONTEXT_DESTROYED not in str(exc):
                    raise
                value = None
            if value:
                return value
            if self._closed:
                raise TargetClosedError()
            if loop.time() >= deadline:
                raise timeout_error(api, self._timeout_ms, ["waiting for function"])
            await asyncio.sleep(min(interval, max(0.0, deadline - loop.time())))

    async def wait_for_timeout(self, timeout: float) -> None:
        await asyncio.sleep(max(0.0, timeout) / 1000)

    # -- scripts ----------------------------------------------------------------------

    async def _context_id(self, frame_id: str) -> int:
        cached = self._worlds.get(frame_id)
        if cached is not None:
            return cached
        frame = self._frame(frame_id)
        reply = await self._send_on(
            frame.session,
            "Page.createIsolatedWorld",
            {"frameId": frame_id, "worldName": UTILITY_WORLD},
        )
        context_id = int(reply["executionContextId"])
        self._worlds.put(frame_id, context_id)
        return context_id

    async def _main_world_global(self) -> str:
        reply = await self._send("Runtime.evaluate", {"expression": "globalThis"})
        object_id = (reply.get("result") or {}).get("objectId")
        if not object_id:
            raise Error("could not reach the page's main world")
        return object_id

    async def _run(
        self,
        api: str,
        source: str,
        arg: Any,
        world: str | None,
        frame_id: str,
        this_object: str | None = None,
    ) -> Any:
        """One evaluation, retried once if the frame's world went with a navigation."""
        for attempt in (0, 1):
            try:
                return await self._run_once(api, source, arg, world, frame_id, this_object)
            except ProtocolError as exc:
                if not is_stale_context(exc):
                    raise
                self._worlds.forget(frame_id)
                if attempt or this_object is not None:
                    raise Error(f"{api}: {CONTEXT_DESTROYED}") from None
        raise AssertionError("unreachable")

    async def _run_once(
        self,
        api: str,
        source: str,
        arg: Any,
        world: str | None,
        frame_id: str,
        this_object: str | None,
    ) -> Any:
        session = self._frame(frame_id).session
        common = {"returnByValue": True, "awaitPromise": True, "userGesture": True}
        if this_object is not None:
            arguments = [] if arg is NO_ARG else [call_argument(arg)]
            params: dict = {
                "functionDeclaration": source,
                "arguments": arguments,
                "objectId": this_object,
                **common,
            }
            return decode_result(
                api, await self._send_on(session, "Runtime.callFunctionOn", params)
            )
        # Function or expression is decided by the browser, as Playwright decides it: the
        # source is evaluated once as an expression, and only a function result is called.
        # An IIFE such as ``(() => {...})()`` therefore runs exactly once.
        expression = source.strip().rstrip(";")
        params = {"expression": f"({expression})", "awaitPromise": True, "userGesture": True}
        if world != MAIN:
            params["contextId"] = await self._context_id(frame_id)
        reply = await self._send_on(session, "Runtime.evaluate", params)
        details = reply.get("exceptionDetails") or {}
        if "SyntaxError" in str((details.get("exception") or {}).get("description", "")):
            # Statements, not an expression (``a = 1; b()``): run them as written.
            reply = await self._send_on(
                session, "Runtime.evaluate", {**params, "expression": expression}
            )
        result = reply.get("result") or {}
        if reply.get("exceptionDetails") or "objectId" not in result:
            return decode_result(api, reply)
        if result.get("type") == "function":
            arguments = [] if arg is NO_ARG else [call_argument(arg)]
            call = "function (...args) { return this(...args); }"
        else:
            arguments = []
            call = "function () { return this; }"
        reply = await self._send_on(
            session,
            "Runtime.callFunctionOn",
            {
                "functionDeclaration": call,
                "objectId": result["objectId"],
                "arguments": arguments,
                **common,
            },
        )
        return decode_result(api, reply)

    async def evaluate(
        self, expression: str, arg: Any = NO_ARG, *, world: str | None = None
    ) -> Any:
        """Playwright's ``page.evaluate``; ``world="main"`` reaches the page's own globals."""
        return await self._run("Page.evaluate", expression, arg, world, self.target_id)

    async def title(self) -> str:
        return str(await self.evaluate("document.title") or "")

    # -- elements ---------------------------------------------------------------------

    async def content(self) -> str:
        """The document's HTML, doctype included."""
        return str(
            await self.evaluate(
                "() => (document.doctype ? new XMLSerializer().serializeToString(document.doctype)"
                " : '') + (document.documentElement ? document.documentElement.outerHTML : '')"
            )
            or ""
        )

    async def click(self, selector: str, *, timeout: float | None = None, **kwargs: Any) -> None:
        await self.locator(selector).first.click(timeout=timeout, **kwargs)

    async def input_value(self, selector: str, *, timeout: float | None = None) -> str:
        return await self.locator(selector).first.input_value(timeout=timeout)

    @property
    def main_frame(self) -> NativeFrame:
        return NativeFrame(self, self.main_frame_id)

    @property
    def frames(self) -> list[NativeFrame]:
        """The main frame first, then every other frame this page knows, OOPIFs included."""
        others = [f for f in self._frame_urls if f != self.main_frame_id]
        others += [f for f in self._frame_map._session_of if f not in self._frame_urls]
        return [self.main_frame, *(NativeFrame(self, f) for f in others)]

    def locator(self, selector: str) -> Locator:
        return Locator(self, selector)

    def frame_locator(self, selector: str) -> FrameLocator:
        return FrameLocator(self, (selector,))

    def _ref_for(self, frame_id: str, backend: int, prefix: str) -> str:
        key = (frame_id, backend)
        ref = self._ref_ids.get(key)
        if ref is None:
            self._ref_counts[prefix] = self._ref_counts.get(prefix, 0) + 1
            ref = self._ref_ids[key] = f"{prefix}e{self._ref_counts[prefix]}"
        return ref

    def _frame_prefix(self, frame_id: str) -> str:
        prefix = self._frame_prefixes.get(frame_id)
        if prefix is None:
            prefix = self._frame_prefixes[frame_id] = f"f{len(self._frame_prefixes) + 1}"
        return prefix

    def _ref_target(self, ref: str) -> tuple[FrameRef, int] | None:
        """The frame and node an ``aria-ref`` of the latest snapshot names, or None.

        A ref into a frame that is gone raises, worded as Playwright words it
        (``describe_failure`` reads "aria-ref selector" as a missing element).
        """
        target = self._refs.get(ref)
        if target is None:
            return None
        frame_id, backend = target
        if frame_id != self.main_frame_id and not self._frame_map.knows(frame_id):
            raise Error(f'Error: Invalid frame in aria-ref selector "aria-ref={ref}"')
        return self._frame(frame_id), backend

    async def aria_snapshot(
        self,
        *,
        timeout: float | None = None,
        depth: int | None = None,
        mode: str | None = None,
        boxes: bool = False,
    ) -> str:
        """The whole document's snapshot, as ``Locator.aria_snapshot`` writes it."""
        from .snapshot import aria_snapshot

        return await aria_snapshot(
            self, self._frame(self.main_frame_id), None, refs=mode == "ai", boxes=boxes, depth=depth
        )

    def _release_group(self, group: str) -> None:
        """Drop the remote objects one locator attempt created; nobody waits for it."""
        if self._closed:
            return
        task = asyncio.ensure_future(
            self._context._conn.send(
                "Runtime.releaseObjectGroup", {"objectGroup": group}, session=self._session
            )
        )
        task.add_done_callback(lambda t: t.cancelled() or t.exception())

    # -- capture ----------------------------------------------------------------------

    async def screenshot(
        self, *, full_page: bool = False, path: str | None = None, **_ignored: Any
    ) -> bytes:
        params: dict = {"format": "png", "fromSurface": True}
        if full_page:
            metrics = await self._send("Page.getLayoutMetrics")
            size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
            params["captureBeyondViewport"] = True
            params["clip"] = {
                "x": 0,
                "y": 0,
                "width": size.get("width", 0),
                "height": size.get("height", 0),
                "scale": 1,
            }
        try:
            reply = await self._send("Page.captureScreenshot", params)
        except ProtocolError as exc:
            raise Error(f"Page.screenshot: {exc}") from None
        png = base64.b64decode(reply.get("data", ""))
        if path:
            await asyncio.to_thread(_write, path, png)
        return png

    # -- the tab ----------------------------------------------------------------------

    def is_closed(self) -> bool:
        return self._closed

    async def opener(self) -> NativePage | None:
        if not self._opener_id:
            return None
        page = self._context._page_by_target(self._opener_id)
        return page if page is not None and not page.is_closed() else None

    async def bring_to_front(self) -> None:
        await self._send("Page.bringToFront")

    async def enable_request_filter(self, keep: Callable[[dict], bool]) -> None:
        """Judge this tab's top-level document requests before they leave.

        ``keep`` gets a ``Fetch.requestPaused`` description (``url``,
        ``resourceType``, ``request.method``…) and returns whether the request may
        go. A request it refuses is answered ``204`` — the page stays where it was,
        rather than landing on ``chrome-error://``. (``cdp_guard`` fails its refusals
        with ``ERR_ABORTED`` instead, because Playwright 1.64 strands a tab whose
        navigation got a 204; no Playwright reads this tab, so the 204 is safe here.)
        Sub-resource requests and other frames are let through
        untouched: this is for a caller that needs a different policy from the
        guard (VEGA's ``web_fetch`` pins one origin), not a navigation guard.

        Called with the page's own session, so it sees this tab and the OOPIFs under
        it; each is paused with the same predicate.
        """
        self._request_filter = keep

        def handle(params: dict, session: str) -> None:
            request_id = params.get("requestId")
            if not isinstance(request_id, str):
                return
            try:
                allowed = bool(keep(params))
            except Exception:  # noqa: BLE001 — a filter that breaks must not open the gate
                allowed = False
            if allowed:
                self._fire_async(session, "Fetch.continueRequest", {"requestId": request_id})
            else:
                self._fire_async(
                    session,
                    "Fetch.fulfillRequest",
                    {"requestId": request_id, "responseCode": 204},
                )

        self._context._conn.on("Fetch.requestPaused", handle, session=self._session)
        await self._send("Fetch.enable", _FETCH_TOP_DOCUMENTS)

    def _fire_async(self, session: str, method: str, params: dict) -> None:
        """Send without waiting for the reply: a paused request holds the page."""
        task = asyncio.ensure_future(self._context._conn.send(method, params, session=session))
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    async def expect_download(self, timeout: float | None = None) -> Download:
        """``page.expect_download``: the file the next action on this page offers.

        Fires for a download started by a click, a form send or a script — anything the
        page does after this call. ``timeout`` seconds (default: the page's action
        timeout) until one arrives.
        """
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def on_event(download: Download) -> None:
            if not future.done():
                future.set_result(download)

        self.on("download", on_event)
        try:
            return await asyncio.wait_for(
                future,
                timeout if timeout is not None else self._default_timeout() / 1000,
            )
        finally:
            self.off("download", on_event)

    async def close(self, *, run_before_unload: bool = False, **_ignored: Any) -> None:
        if self._closed:
            return
        try:
            await self._context._browser_send("Target.closeTarget", {"targetId": self.target_id})
        except (ProtocolError, TargetClosedError):
            pass  # already gone: the aim, a closed tab, holds
        with contextlib.suppress(Exception):
            await self._wait(
                lambda: self._closed, asyncio.get_running_loop().time() + 5, "Page.close", []
            )

    def __repr__(self) -> str:  # never the endpoint, only what the user can see
        return f"<NativePage url={self._url!r}>"

    _timeout_ms: float = DEFAULT_TIMEOUT_MS


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)


class NativeFrame:
    """The slice of Playwright's ``Frame`` the gates read: its URL, scripts, its load."""

    def __init__(self, page: NativePage, frame_id: str) -> None:
        self.page = page
        self.id = frame_id

    # Made fresh on every read (``page.main_frame``), so the same frame compares equal by
    # what it names, the way Playwright's one object per frame does by identity.
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, NativeFrame):
            return NotImplemented
        return self.page is other.page and self.id == other.id

    def __hash__(self) -> int:
        return hash((id(self.page), self.id))

    @property
    def url(self) -> str:
        if self.id == self.page.main_frame_id:
            return self.page.url
        return self.page._frame_urls.get(self.id, "")

    async def evaluate(self, expression: str, arg: Any = NO_ARG) -> Any:
        """In the frame's isolated world, as ``Page.evaluate`` runs by default."""
        return await self.page._run("Frame.evaluate", expression, arg, None, self.id)

    async def wait_for_load_state(
        self, state: str = "load", *, timeout: float | None = None
    ) -> None:
        api = "Frame.wait_for_load_state"
        ready = "complete" if state != "domcontentloaded" else "interactive"
        loop = asyncio.get_running_loop()
        budget = (self.page._default_timeout() if timeout is None else float(timeout)) / 1000
        deadline = loop.time() + budget
        while True:
            try:
                current = await self.evaluate("document.readyState")
            except Error:
                current = ""
            if current == "complete" or current == ready:
                return
            if loop.time() >= deadline:
                raise timeout_error(api, budget * 1000, [f'waiting for "{state}"'])
            await asyncio.sleep(0.05)
