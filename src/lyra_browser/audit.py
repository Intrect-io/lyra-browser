"""Append-only audit trail.

Every tool invocation is recorded as one JSON line so a user can review exactly
what the agent did in their browser. This is a hard requirement for a tool that
acts inside a session sharing the user's logins.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .private import open_private_append, private_dir

# The run_steps batch the current call is a step of, if any: ``{"id", "index"}``.
_BATCH: ContextVar[dict | None] = ContextVar("lyra_audit_batch", default=None)


@contextlib.contextmanager
def in_batch(batch_id: str, index: int) -> Iterator[None]:
    """Mark every audit entry written inside as step ``index`` of batch ``batch_id``."""
    token = _BATCH.set({"id": batch_id, "index": index})
    try:
        yield
    finally:
        _BATCH.reset(token)


class AuditLog:
    def __init__(self, path: Path, *, mirror_stderr: bool = False) -> None:
        self._path = path
        # Each record is also written, unprefixed, as one JSON line on stderr —
        # for hosts whose disk is ephemeral but whose stderr is collected.
        self._mirror_stderr = mirror_stderr
        # The space a row belongs to (see spaces.Space.tag); set by ServerContext.
        self.space_tag: Callable[[], str | None] | None = None

    def record(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        status: str = "ok",
        detail: str | None = None,
        origin: str | None = None,
        initiator: str | None = None,
    ) -> None:
        """Append a single audit entry. Best-effort: never raises into a tool call.

        ``origin`` is where the action points and ``initiator`` is where it came
        from. Reconstructing an incident needs both: a request to a bank is
        ordinary from the bank's own page and alarming from anywhere else.
        """
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "tool": tool,
            "args": _redact(args or {}),
            "status": status,
            "detail": detail,
        }
        # Only present when known, so existing entries keep their shape.
        if origin is not None:
            entry["origin"] = origin
        if initiator is not None:
            entry["initiator"] = initiator
        if (batch := _BATCH.get()) is not None:
            entry["batch"] = dict(batch)
        # A row that names its own space (the guard's verdict, attributed by the tab the
        # request came from) is that space's. The caller's space is only the fallback: the
        # guard runs in a task whose context is that of whoever started the browser.
        own = args.get("space") if isinstance(args, dict) else None
        if isinstance(own, str) and own:
            entry["space"] = own
        elif self.space_tag is not None and (space := self.space_tag()) is not None:
            entry["space"] = space
        line = json.dumps(entry, ensure_ascii=False)
        try:
            private_dir(self._path.parent)
            with open_private_append(self._path) as fh:
                fh.write(line + "\n")
        except OSError:
            # Auditing must not break the agent loop; surfacing happens elsewhere.
            pass
        if self._mirror_stderr:
            try:
                print(line, file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass


# Argument keys whose values should never hit the on-disk log verbatim.
# ``post_data`` is here because the enforcement layer sees raw form bodies, and
# that is exactly where a submitted password lives.
_SENSITIVE_KEYS = {"password", "secret", "token", "value", "post_data"}


def _redact(args: dict[str, Any]) -> dict[str, Any]:
    """Redact values that may carry credentials typed into form fields.

    At any depth: ``run_steps`` carries each step's own arguments in a list, and a value
    typed in a step is as private as one typed in its own call.
    """
    out: dict[str, Any] = {}
    for key, val in args.items():
        if key.lower() in _SENSITIVE_KEYS and isinstance(val, str):
            out[key] = f"<redacted:{len(val)} chars>"
        else:
            out[key] = _redact_nested(val)
    return out


def _redact_nested(val: Any) -> Any:
    if isinstance(val, dict):
        return _redact(val)
    if isinstance(val, list | tuple):
        return [_redact_nested(item) for item in val]
    return val
