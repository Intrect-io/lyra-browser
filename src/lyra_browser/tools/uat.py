"""Tools a persona uses to report, available only in UAT mode.

Registered by ``lyra_browser.uat.server`` next to the browser tools — never
by ``register_all`` — so an ordinary server has none of them. They write to
the run's recorder; the browser is not involved. None of them spends a step.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..context import ServerContext
from ..origin import parse_origin
from ..uat.asserts import evaluate_once
from ..uat.recorder import RunRecorder

SEVERITIES = ("blocker", "major", "minor")
OUTCOMES = ("reached_goal", "partial", "blocked")
VERDICTS = ("FIXED", "STILL_THERE", "COULD_NOT_CHECK")

_FINISHED = {"status": "finished", "reason": "finish was already called; the run is over."}


def _choice(value: str, allowed: tuple[str, ...], field: str) -> dict | None:
    if value in allowed:
        return None
    return {"status": "error", "reason": f"{field} must be one of {list(allowed)}", "given": value}


# The origin of the frame the element lives in. Evaluated in that frame (where the
# locator resolved it), and read through names its scripts cannot redefine: ``document``
# on the window, ``location`` on the document and ``origin`` on the location are all
# [LegacyUnforgeable] (own, non-configurable), and a global ``let document`` cannot shadow
# a non-configurable global. ``el.ownerDocument`` would not do: it is an ordinary
# accessor the frame can redefine. The element must belong to that document, too, which
# ``contains`` (a plain method, so only a guard against a moved node) is asked; an
# about:srcdoc or sandboxed frame answers "null", which matches no credential.
_FIELD_ORIGIN_JS = (
    "el => (Node.prototype.contains.call(document, el) ? document.location.origin : '')"
)


async def _field_origin(page: Any, selector: str) -> str:
    """Where the field ``selector`` names lives, as ``scheme://host[:port]``; "" if unknown."""
    try:
        raw = await page.locator(selector).first.evaluate(_FIELD_ORIGIN_JS)
    except Exception:  # noqa: BLE001 - not found, detached, a frame gone: unknown
        return ""
    origin = parse_origin(raw if isinstance(raw, str) else "")
    return "" if origin.is_opaque else origin.describe()


def register(mcp: FastMCP, ctx: ServerContext, recorder: RunRecorder) -> None:
    @mcp.tool
    async def report_finding(
        severity: str,
        url: str,
        step: int,
        expected: str,
        actual: str,
        evidence: list[str] | None = None,
    ) -> dict:
        """Record a finding the moment you see it: where the persona could not continue, was misled,
        or saw something false. `severity`: `blocker`, `major` or `minor`; `url` and `step` (from
        your trace) say where; `expected` vs `actual`; `evidence`: screenshot paths or quoted
        text. Taste is not a finding. Returns its `id`.
        """
        if recorder.finished:
            return _FINISHED
        if (bad := _choice(severity, SEVERITIES, "severity")) is not None:
            return bad
        if not actual.strip():
            return {"status": "error", "reason": "actual must say what happened."}
        finding_id = recorder.add_finding(
            severity=severity,
            url=url,
            step=step,
            expected=expected,
            actual=actual,
            evidence=[str(e) for e in (evidence or []) if str(e).strip()],
        )
        ctx.audit.record("report_finding", {"id": finding_id, "severity": severity, "url": url})
        return {"status": "ok", "id": finding_id, "findings": recorder.finding_count}

    @mcp.tool
    async def verdict(finding_id: str, status: str, evidence: str = "") -> dict:
        """Judge a finding your brief lists: `FIXED`, `STILL_THERE` or `COULD_NOT_CHECK`, with
        `evidence` (what you saw, or why you could not get there). A later call replaces the
        earlier one.
        """
        if recorder.finished:
            return _FINISHED
        if (bad := _choice(status, VERDICTS, "status")) is not None:
            return bad
        if recorder.prior_finding_ids and finding_id not in recorder.prior_finding_ids:
            return {
                "status": "error",
                "reason": "unknown finding_id",
                "known": sorted(recorder.prior_finding_ids),
            }
        recorder.add_verdict(finding_id=finding_id, status=status, evidence=evidence)
        ctx.audit.record("verdict", {"finding_id": finding_id, "status": status})
        return {
            "status": "ok",
            "verdicts": len(recorder.verdicts),
            "missing": recorder.missing_verdicts(),
        }

    @mcp.tool
    async def note(text: str) -> dict:
        """Leave a short observation in the trace that is not a finding: a decision and why, a
        doubt.
        """
        if recorder.finished:
            return _FINISHED
        recorder.add_note(text)
        return {"status": "ok"}

    @mcp.tool
    async def finish(
        outcome: str,
        summary: str,
        what_worked: list[str] | None = None,
        purchase_path: list[str] | None = None,
    ) -> dict:
        """End the run, once, as your last act. `outcome`: `reached_goal`, `partial` or `blocked`;
        `summary`: two to five sentences; `what_worked`; `purchase_path` only if the brief asks.
        Report findings before this. Afterwards every tool answers `finished`.
        """
        if recorder.finished:
            return _FINISHED
        if (bad := _choice(outcome, OUTCOMES, "outcome")) is not None:
            return bad
        if not summary.strip():
            return {"status": "error", "reason": "summary must not be empty."}
        # The page the persona finished on is the page the spec's assertions judge.
        await evaluate_once(ctx, recorder)
        recorder.set_finish(
            outcome=outcome,
            summary=summary,
            what_worked=[str(w) for w in (what_worked or []) if str(w).strip()],
            purchase_path=[str(p) for p in (purchase_path or []) if str(p).strip()],
        )
        ctx.audit.record("finish", {"outcome": outcome, **recorder.summary()})
        return {
            "status": "ok",
            "outcome": outcome,
            "steps_used": recorder.steps_used,
            "step_budget": recorder.step_budget,
            "findings": recorder.finding_count,
            "verdicts": len(recorder.verdicts),
            "missing_verdicts": recorder.missing_verdicts(),
        }


def register_credentials(mcp: FastMCP, ctx: ServerContext, store, typer: dict) -> None:
    """``fill_credential``: registered only when the spec names credentials.

    ``typer["type_text"]`` is the raw ``type_text`` body, set once the server has listed
    its tools; typing through it keeps every gate of ``type_text`` (actionability,
    consent for ``submit``, the navigation guard, audit redaction)."""
    from ..uat.credentials import fill_envelope
    from .scope import page_origin

    @mcp.tool
    async def fill_credential(
        name: str,
        field: str,
        selector: str,
        submit: bool = False,
        reason: str = "",
        confirm: bool = False,
    ) -> dict:
        """Type one part of a stored login into ``selector`` without seeing it.

        ``name`` is a credential your brief lists. ``field`` is ``username``,
        ``password`` or ``totp`` (the current one-time code, computed now). It is typed
        only on the credential's own site: anywhere else the answer is ``wrong_origin``
        and nothing is typed. ``submit=true`` presses Enter afterwards and asks to send
        the form, as ``type_text`` does. The value never appears in your results, the
        trace or the report; what you get back is whether it was typed.
        """
        found, refused = fill_envelope(store, name, field)
        if refused is not None:
            ctx.audit.record("fill_credential", {"name": name, "field": field}, status="refused")
            return refused
        cred, value = found
        try:
            page = await ctx.session.page(revive=False)
            here = page_origin(page).describe()
        except Exception as exc:  # noqa: BLE001 - no page is an answer, not a crash
            return {"status": "error", "reason": f"no page: {type(exc).__name__}"}
        if here != cred.origin:
            ctx.audit.record(
                "fill_credential", {"name": name, "field": field}, status="wrong_origin"
            )
            return {
                "status": "wrong_origin",
                "credential": name,
                "field": field,
                "page_origin": here,
                "credential_origin": cred.origin,
                "hint": "Only type a credential on its own site. Navigate there first.",
            }
        # The top page is not enough: a field can live in an iframe of another site (an ad,
        # a widget, embedded content), and typing there hands the password to that site.
        field_origin = await _field_origin(page, selector)
        if field_origin != cred.origin:
            ctx.audit.record(
                "fill_credential",
                {"name": name, "field": field, "selector": selector},
                status="wrong_origin",
            )
            return {
                "status": "wrong_origin",
                "credential": name,
                "field": field,
                "page_origin": here,
                "field_origin": field_origin or "(unknown)",
                "credential_origin": cred.origin,
                "hint": "That field is not on the credential's own site (it is in a frame of "
                "another site, or could not be found). Nothing was typed.",
            }
        result = await typer["type_text"](
            selector=selector, value=value, submit=submit, reason=reason, confirm=confirm
        )
        status = result.get("status") if isinstance(result, dict) else "error"
        ctx.audit.record(
            "fill_credential",
            {"name": name, "field": field, "selector": selector, "submit": submit},
            status=status,
        )
        return {**(result if isinstance(result, dict) else {}), "credential": name, "field": field}
