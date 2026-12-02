"""Tools a persona uses to report, available only in UAT mode.

Registered by ``lyra_browser.uat.server`` next to the browser tools — never
by ``register_all`` — so an ordinary server has none of them. They write to
the run's recorder; the browser is not involved. None of them spends a step.
"""

from __future__ import annotations

from fastmcp import FastMCP

from ..context import ServerContext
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
