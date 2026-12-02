"""Collaboration tools: the human-in-the-loop primitives.

These are what make the window *shared* rather than just *visible*: the agent
can spotlight an element, ask the user to perform a step it should not do
itself (passwords, CAPTCHAs, payment), and hand the wheel back and forth.

Every one of them assumes somebody is looking at the screen. In headless mode
nobody is, so they refuse with an ``unattended`` envelope instead of reporting
success for something no human will ever see. Refusing also keeps
``request_takeover`` from deadlocking a headless run: it would otherwise block
every mutation while waiting for a user who cannot exist.
"""

from __future__ import annotations

from fastmcp import FastMCP

from .. import cursor
from ..approval import TakeoverActive
from ..context import ServerContext, acquire_page, claim_session, current_session_key
from ..origin import parse_origin
from ..permission import Capability

# Injected once per call: draws a temporary outline + scrolls the element in view.
_HIGHLIGHT_JS = """
(selector) => {
  const el = document.querySelector(selector);
  if (!el) return false;
  el.scrollIntoView({ block: 'center', behavior: 'smooth' });
  const prev = el.style.outline;
  el.style.outline = '3px solid #ff2d55';
  el.style.outlineOffset = '2px';
  setTimeout(() => { el.style.outline = prev; }, 4000);
  return true;
}
"""


def _unattended(reason: str, hint: str) -> dict:
    """Envelope for a collaboration tool called when no human is watching."""
    return {"status": "unattended", "reason": reason, "hint": hint}


def register(mcp: FastMCP, ctx: ServerContext) -> None:
    @mcp.tool
    async def highlight_element(selector: str) -> dict:
        """Outline an element in the shared window so the user sees what you mean. Headless:
        `unattended`.
        """
        if not ctx.config.attended:
            ctx.audit.record("highlight_element", {"selector": selector}, status="unattended")
            return _unattended(
                "Headless session: nobody can see a highlight.",
                "Describe the element in text instead, or read the page and act directly.",
            )
        page, err = await acquire_page(ctx)
        if err:
            return err
        # This injects a style and scrolls the viewport — it writes to the page,
        # so it waits like every other write while the user holds the session.
        # Pointing at something is not taking the wheel: a step the user was
        # asked to do stays theirs.
        try:
            ctx.collab.assert_agent_may_act(ends_user_turn=False)
        except TakeoverActive as exc:
            return exc.envelope()
        found = await page.evaluate(_HIGHLIGHT_JS, selector)
        status = "ok" if found else "not_found"
        ctx.audit.record("highlight_element", {"selector": selector}, status=status)
        return {"status": status, "selector": selector}

    @mcp.tool
    async def ask_user_to_do(instruction: str, selector: str | None = None) -> dict:
        """Ask the user to do a step you must not: credentials, CAPTCHAs, 2FA, payment. Returns
        `awaiting_user`; relay `instruction`, then watch the page (read_page, get_url,
        screenshot, wait_for) until it is done. Until your next acting call the window is the
        user's and their navigations are theirs; that call takes it back, so do not act before
        the step is done. `selector` highlights the element. Headless: `unattended`, nobody to
        ask.
        """
        if not ctx.config.attended:
            ctx.audit.record(
                "ask_user_to_do",
                {"instruction": instruction, "selector": selector},
                status="unattended",
            )
            return _unattended(
                "Headless session: there is no user at this window to ask.",
                "Do not wait for a human. Either complete the task yourself or stop "
                "and report that this step needs an attended session.",
            )
        page, err = await acquire_page(ctx)
        if err:
            return err
        try:
            ctx.collab.assert_agent_may_act()
        except TakeoverActive as exc:
            return exc.envelope()
        if selector:
            await page.evaluate(_HIGHLIGHT_JS, selector)
        # Last, once every check has passed: from here the window's navigations
        # are the user's (see CollaborationState.user_turn).
        ctx.collab.hand_to_user()
        await cursor.hide(ctx, page)
        ctx.audit.record("ask_user_to_do", {"instruction": instruction, "selector": selector})
        return {
            "status": "awaiting_user",
            "instruction": instruction,
            "selector": selector,
            "hint": (
                "Relay this to the user. Until they finish, only read (read_page, get_url, "
                "screenshot, wait_for): your next acting call takes the window back, and "
                "the page's navigations need your approvals again."
            ),
        }

    @mcp.tool
    async def request_takeover(reason: str) -> dict:
        """Hand the window to the user: your acting tools answer `takeover_active` until they hand
        it back. Headless: refused with `unattended`, nothing changes.
        """
        if not ctx.config.attended:
            ctx.audit.record("request_takeover", {"reason": reason}, status="unattended")
            return _unattended(
                "Headless session: there is no visible window for the user to take over.",
                "Control was NOT handed over and you are not blocked. Continue, or stop "
                "and report that this step needs an attended session.",
            )
        # Claiming the session first: taking over freezes every mutating tool,
        # so a session that does not hold the browser must not be able to do it
        # to the one that does.
        conflict = await claim_session(ctx)
        if conflict is not None:
            return conflict
        # This tool never touches the browser, so it would not meet a lost guard the way
        # every page-taking tool does. A window that was closed has nothing to hand over.
        lost = getattr(ctx.session, "guard_lost", None)
        if lost is not None:
            return lost.envelope()
        if not ctx.consent.person_reachable():
            # Only the person ends a takeover (resume_after_takeover), and this client
            # cannot ask them: handing over now would freeze every acting tool for good.
            ctx.audit.record("request_takeover", {"reason": reason}, status="unattended")
            return _unattended(
                "Nobody could hand the window back: this client cannot ask the user, and "
                f"the consent channel ({ctx.config.consent_channel}) takes no other answer.",
                "Control was NOT handed over. Use ask_user_to_do for a step the user must "
                "do; it ends with your next action.",
            )
        ctx.collab.takeover = True
        ctx.collab.takeover_reason = reason
        # The window is the user's now: the agent's pointer leaves it.
        await cursor.hide_current(ctx)
        ctx.audit.record("request_takeover", {"reason": reason})
        return {
            "status": "takeover_active",
            "reason": reason,
            "hint": "Wait for the user. Call resume_after_takeover when they return control.",
        }

    @mcp.tool
    async def resume_after_takeover(reason: str = "") -> dict:
        """Take control back once the user has handed it over. Asked of the user through the
        consent channel; no earlier approval, trusted site or autonomous mode answers for them.
        """
        page, err = await acquire_page(ctx)
        if err:
            return err
        origin = parse_origin(page.url)
        if ctx.collab.takeover:
            # The person's question alone (``person_only``): the agent's live lease on the
            # site, the trusted lists, bypass mode and the autonomous channel would all let
            # the agent end the person's turn itself. ``confirm=True`` still answers on a
            # client that cannot be asked at all (channel ``legacy``, or ``auto`` without
            # elicitation): there the person hands back in chat, as README documents.
            decision = await ctx.consent.request(
                action="resume_after_takeover",
                origin=origin,
                capability=Capability.INTERACT,
                session=current_session_key(ctx),
                initiator=origin,
                detail=reason or "The user is handing control back.",
                legacy_confirm=True,
                subject=getattr(page, "url", ""),
                person_only=True,
            )
            if not decision:
                held = ctx.collab.takeover_reason or "The user still holds the session."
                if decision.asked:
                    return TakeoverActive(held).envelope()
                # Nobody could be asked: not a "no" from the person, and not a yes either.
                return {
                    "status": "needs_approval",
                    "action": "resume_after_takeover",
                    "reason": f"Only the user can hand the window back. {decision.detail}",
                    "hint": "The window stays the user's and nobody could be asked just "
                    "now. Call resume_after_takeover again once they say they are done; do "
                    "not act on the page until they have answered it.",
                }
        ctx.collab.takeover = False
        ctx.collab.takeover_reason = ""
        ctx.collab.end_user_turn()
        ctx.audit.record("resume_after_takeover", origin=origin.describe())
        return {"status": "ok", "url": page.url, "title": await page.title()}
