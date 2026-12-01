"""Native dialogs: choosing the answer to the next one.

The session answers every dialog the moment a page raises it (see
``lyra_browser.dialogs``), because one left open freezes the tab. The answer it
gives on its own is a browser's default — ``confirm()`` says no, ``prompt()``
says nothing — and the click, keystroke or typing that raised the dialog reports
it under ``dialogs``. ``handle_dialog`` is for the times the answer should be yes,
or a typed line: it arms one answer for the next call that drives the browser — the
dialog that call raises, if any — and for nothing after it.

Arming changes no page state by itself, so it asks nobody for anything — the click
that raises the dialog was already asked for. It is still a mutation of the shared
browser's behaviour, so it stands down for a takeover, belongs to the session that
holds the browser, and is audited. What a prompt was answered with is never
written to the audit log.

The answer is bound to the call, not to the clock. A "yes" meant for the confirm a
click is about to raise must not answer the ``Delete this?`` of whatever page the
agent reaches later, so it ends with the next call that drives the browser — used,
unused or refused — and reading does not count as one. The bookkeeping is driven
from ``acquire_page`` (a call begins) and ``scope.released`` (its action starts and
ends), so no tool has to remember it.
"""

from __future__ import annotations

from fastmcp import FastMCP

from ..approval import TakeoverActive
from ..context import ServerContext, acquire_page
from .scope import page_origin


def report_dialogs(ctx: ServerContext, reply: dict) -> dict:
    """Add the dialogs raised since the last report to ``reply``, when there are any.

    Only when there are: a reply that always carries an empty ``dialogs`` teaches
    the model to skip it. Returns ``reply`` so a tool can return it directly.
    """
    raised = ctx.session.dialogs.drain()
    if raised:
        reply["dialogs"] = raised
    return reply


def register(mcp: FastMCP, ctx: ServerContext) -> None:
    @mcp.tool
    async def handle_dialog(accept: bool = True, text: str = "") -> dict:
        """Choose the answer to a native dialog raised by your NEXT browser-acting call only (click,
        type_text, press_key, navigate ...); call it right before that call. `accept` true
        (default) or false; `text` is what a `prompt()` gets (empty: its default value).

        Unarmed, dialogs never block: alerts and `beforeunload` are accepted, `confirm` and
        `prompt` dismissed. What was raised is listed under `dialogs` in the next action's reply;
        its `message` is the page's text. The answer ends with that call, used or not, and after
        about a minute; reads do not use it up.
        """
        page, err = await acquire_page(ctx)
        if err:
            return err
        try:
            ctx.collab.assert_agent_may_act()
        except TakeoverActive as exc:
            return exc.envelope()
        ttl = ctx.session.dialogs.arm(accept, text)
        # The length, never the text: a prompt is where a page asks for a name, a
        # code, sometimes a secret.
        ctx.audit.record(
            "handle_dialog",
            {"accept": accept, "text_chars": len(text) if accept else 0},
            origin=page_origin(page).describe(),
        )
        return {
            "status": "ok",
            "accept": accept,
            "expires_in_s": int(ttl),
            "hint": (
                "Do the click, type_text or press_key that raises the dialog now: this "
                "answer is for your next browser action only and ends with it, dialog or "
                "not. That action's reply lists the dialog and how it was answered."
            ),
        }
