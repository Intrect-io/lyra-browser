"""Navigation tools: open the window and move between pages."""

from __future__ import annotations

from fastmcp import FastMCP

from ..approval import TakeoverActive
from ..challenge import abandon_hint, hint_for, load_solver, observe, run_solver
from ..context import (
    ServerContext,
    acquire_page,
    claim_session,
    current_session_key,
    release_ownership,
    tab_info_of,
)
from ..downloads import EVENT_WAIT_S
from ..enforcement import refused_by_guard, refused_envelope, wait_unless_refused
from ..origin import loggable_url, parse_origin
from ..permission import Capability
from ..profile_import import read_sidecar
from ..profile_onboard import offer_first_run, sync_on_open
from .pending import PendingNavigation, timed_out
from .scope import page_origin, released, require

# How long a navigation waits, by Playwright's own names. ``domcontentloaded``
# stays the default: the document is parsed and usable, and a site that holds a
# connection open forever (analytics, long-poll) never reaches ``networkidle``.
# A page that draws itself after loading is ``wait_for``'s job, not this one's.
_WAIT_UNTIL = ("domcontentloaded", "load", "networkidle", "commit")

# How long navigate waits for ``wait_until``. The default is the driver's own (30 s); a
# caller that knows a site is slow may wait longer, never without end.
NAVIGATE_TIMEOUT_MS = 30_000
MAX_NAVIGATE_TIMEOUT_MS = 120_000

_ARRIVED_HINT = (
    "The page arrived but had not reached wait_until={wait!r} after {ms}ms; what has loaded "
    "can be read now. wait_for waits for something specific."
)


def _bad_wait_until(wait_until: str) -> dict | None:
    """The error envelope for a ``wait_until`` the driver would reject, or None.

    Checked before anything else happens, so a typo costs no approval prompt, no
    grant and no page load.
    """
    if wait_until in _WAIT_UNTIL:
        return None
    return {
        "status": "error",
        "reason": f"wait_until must be one of: {', '.join(_WAIT_UNTIL)}.",
        "given": wait_until,
    }


def _response_facts(response) -> dict:
    """What the server said about the document a navigation landed on.

    ``goto`` used to be awaited and dropped, so a 404, a 500 and a PDF all came
    back as a bare ``ok``. ``content_type`` is the media type alone, lower-cased:
    its parameters (``charset``, ``boundary``) are not what a caller branches on.
    Both are ``None`` when there is no HTTP response to read — ``about:blank``,
    ``data:``, a history step the browser served without asking the server.
    """
    if response is None:
        return {"http_status": None, "content_type": None}
    raw = next((v for k, v in response.headers.items() if k.lower() == "content-type"), "")
    return {
        "http_status": response.status or None,
        "content_type": raw.split(";", 1)[0].strip().lower() or None,
    }


def _download_started(exc: Exception) -> bool:
    """Whether a navigation error is the browser turning the URL into a download.

    The driver reports it as an error rather than a response and its text is the
    only thing to go on. It is not a failure: the tab stays where it was.
    """
    return "Download is starting" in str(exc)


def _scopes(leaving: bool, download: bool) -> list[Capability]:
    """Being on the site is always needed; saving a file only when declared."""
    scopes = [Capability.NAVIGATE if leaving else Capability.INTERACT]
    if download:
        scopes.append(Capability.DOWNLOAD)
    return scopes


_UNSEEN_HINT = (
    "The browser said a download was starting, but none was reported to this server, so "
    "it wrote no file to the download dir. The tab stayed where it was."
)
_CANNOT_DECLARE_HINT = (
    "A file download started and was cancelled: nothing was saved. To download it, "
    "call navigate with the file's URL and download=true."
)
_NOT_A_FILE_HINT = (
    "download=true was declared, but that URL loaded as a page (see content_type), "
    "not a file, so there was nothing to download. The permission was released."
)


async def _download_result(watch, page, requested: str = "", *, can_declare: bool = True) -> dict:
    """The reply for a navigation the browser turned into a file download.

    The driver reports that as an error, and the tab stays where it was. What
    became of the file is the watch's to say: ``download`` when the call declared
    it and was allowed, ``download_blocked`` when it was cancelled for want of a
    permission. ``go_back`` and ``reload_page`` cannot declare one, so their hint
    points at ``navigate``.
    """
    await watch.settle(coming=True)
    result: dict = {"status": "ok", "url": page.url}
    if requested:
        result["requested_url"] = requested
    watch.apply(result)
    if result["status"] == "ok" and "download" not in result:
        # The driver said one was starting and the browser never reported it.
        result["status"] = "download_started"
        result["hint"] = _UNSEEN_HINT
    elif result["status"] == "download_blocked" and not can_declare:
        result["hint"] = _CANNOT_DECLARE_HINT
    return result


async def _refused_redirect(ctx: ServerContext, since: int) -> str:
    """Where a redirect refused while this call ran was sending the browser, or ``""``.

    A server that answers before the guard's cancellation lands (loopback, a LAN) lets
    the load finish, so the driver reports success for a navigation the guard refused.
    Asked once the cancellation has had its say, this is how the call finds out.
    """
    return await ctx.guard.refused_redirect_since(since) if ctx.guard else ""


def register(mcp: FastMCP, ctx: ServerContext) -> None:
    @mcp.tool
    async def open_browser() -> dict:
        """Launch (or focus) the browser window shared with the user. No browser installed:
        `browser_unavailable`, relay it. `attended` says whether anyone can see the window;
        `profile_import` and `profile_sync` report what the operator set up, not something to
        answer or retry.
        """
        # Before the launch: an import needs the profile lock a live browser holds.
        conflict = await claim_session(ctx)
        if conflict is not None:
            return conflict
        onboarded = await offer_first_run(ctx)
        synced = await sync_on_open(ctx)
        page, err = await acquire_page(ctx)
        if err:
            return err
        browser = ctx.session.active_channel or "chromium"
        # Opening the browser starts over. Grants outlive a tool call by design
        # — that is what stops every click being re-asked — but they must not
        # outlive the task that earned them, and this is the boundary the agent
        # itself marks. Clearing only ever asks the user more, never less.
        ctx.perms.revoke_all(current_session_key(ctx))
        ctx.audit.record("open_browser", detail=browser)
        result = {
            "status": "ok",
            "url": page.url,
            "tab_count": tab_info_of(ctx)["tab_count"],
            "browser": browser,
            "driver": getattr(ctx.session, "active_driver", None),
            "attended": ctx.config.attended,
            "profile": getattr(ctx.session, "profile_mode", "shared"),
        }
        notes = []
        watch = ctx.config.watch
        if watch:
            result["watch"] = watch
            notes.append(
                "The window is on a VNC display this host keeps up for the user: they "
                f"watch and take over by connecting a VNC viewer to {watch['vnc']}, with "
                "the password `lyra-browser vnc install` printed for them (never ask for "
                "it or repeat it). Tell them that address when you need their eyes or hands."
            )
        lost = getattr(ctx.session, "display_lost", None)
        if lost:
            result["display_lost"] = lost
            notes.append(
                f"The persistent display {lost} is not up, so this session is headless. "
                "The user can check it with `lyra-browser vnc status`."
            )
        if onboarded is not None:
            result["profile_import"] = onboarded
            if onboarded["status"] == "failed":
                notes.append(
                    "The user chose to import a browser profile and the import could not "
                    "run (profile_import.reason); this window has lyra's own, empty profile."
                )
        if synced is not None:
            result["profile_sync"] = synced
        imported = read_sidecar(ctx.config) if result["profile"] == "shared" else None
        if imported:
            result["imported_from"] = {
                key: imported.get(key)
                for key in ("browser", "profile", "name", "imported_at", "sites")
            }
            notes.append(
                "This profile carries logins the user imported from their own browser "
                f"profile {imported.get('name') or imported.get('profile')!r}: on those "
                "sites you act as them."
            )
        if result["profile"] == "instance":
            notes.append(
                "Another lyra-browser server holds the saved profile, so this window "
                "is a private, empty one: no saved logins in this instance. Log in "
                "again here, or have the other session release the browser."
            )
        if not ctx.config.attended:
            notes.append(
                "Headless: no window is shown, so the user cannot see this session "
                "or take it over. Collaboration tools are unavailable — do not wait "
                "for a human."
            )
        if notes:
            result["note"] = " ".join(notes)
        return result

    @mcp.tool
    async def close_browser(reason: str = "") -> dict:
        """Close the shared window and drop every approval it earned: how a session ends, letting
        the next one claim the browser.
        """
        # Claim first, exactly as acquire_page does. Closing is a way to end a
        # turn, not a way around whose turn it is: without this a non-owner
        # could shut the holder's window and drop the grants it was using.
        conflict = await claim_session(ctx)
        if conflict is not None:
            return conflict
        try:
            ctx.collab.assert_agent_may_act()
        except TakeoverActive as exc:
            return exc.envelope()
        if not ctx.session.live:
            # `live`, not `started`: mid-launch the window is on its way and
            # reporting "was not open" would skip the revocation and leave one
            # standing that nobody believes in.
            #
            # Still release. Claiming happens above, so an already-closed browser
            # would otherwise leave this caller owning a window that does not
            # exist, told the close had succeeded.
            await release_ownership(ctx, close=False)
            return {"status": "ok", "note": "The browser was not open."}
        await release_ownership(ctx, close=True)
        ctx.audit.record("close_browser", detail=reason or None)
        return {"status": "ok"}

    @mcp.tool
    async def navigate(
        url: str,
        reason: str = "",
        confirm: bool = False,
        wait_until: str = "domcontentloaded",
        download: bool = False,
        timeout_ms: int = NAVIGATE_TIMEOUT_MS,
    ) -> dict:
        """Go to `url`. Another site needs its approval, asked during this call; `file:`, `data:`
        and `javascript:` URLs are asked every time. `ok` means the navigation happened: check
        `http_status` and `content_type`.

        `wait_until`: `domcontentloaded` (default), `load`, `commit` or `networkidle`; a page
        that draws itself late needs wait_for. A URL that turns out to be a download is saved
        only with `download=true` (else `download_blocked`). `timeout_ms` (default 30000, max
        120000): a server that never answers gives `timeout` with `pending_url`; the load is
        stopped and the tab stays on its page.
        """
        if (invalid := _bad_wait_until(wait_until)) is not None:
            return invalid
        budget = max(1, min(timeout_ms, MAX_NAVIGATE_TIMEOUT_MS))
        page, err = await acquire_page(ctx)
        if err:
            return err
        target = parse_origin(url)
        current = parse_origin(page.url)
        # The trail keeps where, not what the URL carried: a reset token, user:pass@.
        logged = loggable_url(url)
        audit_kw = {"origin": target.describe(), "initiator": current.describe()}
        try:
            ctx.collab.assert_agent_may_act()
        except TakeoverActive as exc:
            return exc.envelope()
        leaving = not target.same_site_as(current)
        denied, bought = await require(
            ctx,
            "navigate",
            target=target,
            capabilities=_scopes(leaving, download),
            initiator=current,
            reason=reason,
            confirm=confirm,
            subject=url,
        )
        if denied:
            ctx.audit.record("navigate", {"url": logged}, status="needs_approval", **audit_kw)
            return denied
        async with released(ctx, bought):
            refused_before = ctx.guard.refusals if ctx.guard else 0
            watch = ctx.downloads.watch(bought, declared=download, start_budget_s=EVENT_WAIT_S)
            pending = PendingNavigation(page).start()
            async with watch:
                try:
                    response = await wait_unless_refused(
                        ctx.guard,
                        page.goto(url, wait_until=wait_until, timeout=budget),
                        refused_before,
                    )
                except Exception as exc:  # noqa: BLE001
                    turned_away = ctx.guard is not None and ctx.guard.refusals > refused_before
                    if not (turned_away and refused_by_guard(exc)):
                        if _download_started(exc):
                            ctx.audit.record(
                                "navigate", {"url": logged}, status="download_started", **audit_kw
                            )
                            return await _download_result(watch, page, url)
                        if timed_out(exc):
                            result = {"status": "timeout", "url": page.url}
                            if not await pending.stop_into(
                                ctx, result, tool="navigate", timeout_ms=budget, asked=url
                            ):
                                result["hint"] = _ARRIVED_HINT.format(wait=wait_until, ms=budget)
                            ctx.audit.record(
                                "navigate", {"url": logged}, status="timeout", **audit_kw
                            )
                            return result
                        # Not ours: a site that went away, a real error.
                        raise
                    ctx.audit.record("navigate", status="blocked_by_policy")
                    return refused_envelope(page.url, redirected_to=ctx.guard.refused_hop)
                finally:
                    pending.stop()
            if hop := await _refused_redirect(ctx, refused_before):
                ctx.audit.record("navigate", status="blocked_by_policy")
                return refused_envelope(page.url, redirected_to=hop)
            ctx.audit.record("navigate", {"url": logged}, **audit_kw)
            result = {
                "status": "ok",
                "url": page.url,
                "title": await page.title(),
                **_response_facts(response),
            }
            if download:
                # Declared, and the URL was a page: there is no file to wait for.
                result["status"] = "download_not_started"
                result["hint"] = _NOT_A_FILE_HINT
            elif found := await observe(page, result["http_status"]):
                # The page answered, but it is a bot check, not the page asked for.
                await _met_challenge(ctx, page, found, result, audit_kw)
            return result

    @mcp.tool
    async def go_back(
        reason: str = "", confirm: bool = False, wait_until: str = "domcontentloaded"
    ) -> dict:
        """Go back one history entry. It asks only for the current site; where it lands is judged
        when it happens. Reports `http_status` and `content_type` like navigate (null when
        restored from cache).
        """
        if (invalid := _bad_wait_until(wait_until)) is not None:
            return invalid
        page, err = await acquire_page(ctx)
        if err:
            return err
        current = parse_origin(page.url)
        try:
            ctx.collab.assert_agent_may_act()
        except TakeoverActive as exc:
            return exc.envelope()
        denied, bought = await require(
            ctx,
            "go_back",
            target=current,
            capabilities=[Capability.INTERACT],
            initiator=current,
            reason=reason,
            confirm=confirm,
        )
        if denied:
            return denied
        async with released(ctx, bought):
            refused_before = ctx.guard.refusals if ctx.guard else 0
            async with ctx.downloads.watch() as watch:
                try:
                    response = await wait_unless_refused(
                        ctx.guard, page.go_back(wait_until=wait_until), refused_before
                    )
                except Exception as exc:  # noqa: BLE001
                    turned_away = ctx.guard is not None and ctx.guard.refusals > refused_before
                    if not (turned_away and refused_by_guard(exc)):
                        if _download_started(exc) or await watch.began_after_abort(exc):
                            ctx.audit.record(
                                "go_back", status="download_started", origin=current.describe()
                            )
                            return await _download_result(watch, page, can_declare=False)
                        # Not ours: a site that went away, a real error.
                        raise
                    ctx.audit.record("go_back", status="blocked_by_policy")
                    return refused_envelope(page.url, redirected_to=ctx.guard.refused_hop)
            if hop := await _refused_redirect(ctx, refused_before):
                ctx.audit.record("go_back", status="blocked_by_policy")
                return refused_envelope(page.url, redirected_to=hop)
            ctx.audit.record("go_back", origin=current.describe())
            return {"status": "ok", "url": page.url, **_response_facts(response)}

    @mcp.tool
    async def reload_page(
        reason: str = "", confirm: bool = False, wait_until: str = "domcontentloaded"
    ) -> dict:
        """Reload the current page. Reports `http_status` and `content_type` like navigate."""
        if (invalid := _bad_wait_until(wait_until)) is not None:
            return invalid
        page, err = await acquire_page(ctx)
        if err:
            return err
        current = parse_origin(page.url)
        try:
            ctx.collab.assert_agent_may_act()
        except TakeoverActive as exc:
            return exc.envelope()
        denied, bought = await require(
            ctx,
            "reload_page",
            target=current,
            capabilities=[Capability.INTERACT],
            initiator=current,
            reason=reason,
            confirm=confirm,
        )
        if denied:
            return denied
        async with released(ctx, bought):
            refused_before = ctx.guard.refusals if ctx.guard else 0
            async with ctx.downloads.watch() as watch:
                try:
                    response = await wait_unless_refused(
                        ctx.guard, page.reload(wait_until=wait_until), refused_before
                    )
                except Exception as exc:  # noqa: BLE001
                    turned_away = ctx.guard is not None and ctx.guard.refusals > refused_before
                    if not (turned_away and refused_by_guard(exc)):
                        if _download_started(exc) or await watch.began_after_abort(exc):
                            ctx.audit.record(
                                "reload_page", status="download_started", origin=current.describe()
                            )
                            return await _download_result(watch, page, can_declare=False)
                        # Not ours: a site that went away, a real error.
                        raise
                    ctx.audit.record("reload_page", status="blocked_by_policy")
                    return refused_envelope(page.url, redirected_to=ctx.guard.refused_hop)
            if hop := await _refused_redirect(ctx, refused_before):
                ctx.audit.record("reload_page", status="blocked_by_policy")
                return refused_envelope(page.url, redirected_to=hop)
            ctx.audit.record("reload_page", origin=current.describe())
            return {"status": "ok", "url": page.url, **_response_facts(response)}


async def _met_challenge(ctx, page, found, result: dict, audit_kw: dict) -> None:
    """Fill ``result`` for a page that is a bot check: name it, count it, hand it to the
    operator's solver when there is one and nobody is watching, give up on it once the
    same check has stopped the agent ``challenge_max_attempts`` times."""
    from ..challenge import INTERACTIVE

    origin = page_origin(page).describe()
    attempts = ctx.challenges.record(origin, found)
    limit = ctx.config.challenge_max_attempts
    result["challenge"] = found.as_dict()
    result["attempts"], result["max_attempts"] = attempts, limit
    ctx.audit.record(
        "challenge_seen",
        {"vendor": found.vendor, "kind": found.kind, "attempt": attempts},
        status=found.kind,
        **audit_kw,
    )
    if attempts >= limit:
        result["status"] = "challenge_abandoned"
        result["hint"] = abandon_hint(found, attempts)
        ctx.audit.record("challenge_abandoned", {"vendor": found.vendor}, **audit_kw)
        return
    if ctx.config.captcha_solver and found.kind == INTERACTIVE and not ctx.config.attended:
        info = {**found.as_dict(), "url": page.url, "attempt": attempts}
        try:
            solver = load_solver(ctx.config.captcha_solver)
        except Exception as exc:  # noqa: BLE001 - a missing solver is reported
            said = f"error: {type(exc).__name__}: {exc}"[:200]
        else:
            said = await run_solver(solver, info, page)
        result["solver"] = said
        cleared = await observe(page)
        ctx.audit.record(
            "challenge_solver",
            {"vendor": found.vendor, "said": said, "cleared": cleared is None},
            **audit_kw,
        )
        if cleared is None:
            ctx.challenges.clear(origin, found)
            result["status"] = "ok"
            result["challenge_solved"] = found.vendor
            result["url"], result["title"] = page.url, await page.title()
            return
    result["status"] = "challenge"
    result["hint"] = hint_for(found, ctx.config.attended)
