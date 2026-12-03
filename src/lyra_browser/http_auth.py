"""A bearer token in front of ``lyra-browser --http``.

The server drives the person's logged-in browser, and whoever opens an MCP session
answers its own consent prompts. On a TCP port, even loopback, that is every local
process and every other user of the host; on ``0.0.0.0`` it is the network. So
``--http`` requires ``Authorization: Bearer <token>`` on every request unless the
operator says otherwise for a loopback-only server (``--no-auth``). The token is
``LYRA_BROWSER_HTTP_TOKEN``, or one generated at start and printed to stderr.

``/healthz`` stays open: it says only "up", and a container platform pings it before it
routes anything (Cloudflare's ``pingEndpoint``).
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
from typing import Any

TOKEN_ENV = "LYRA_BROWSER_HTTP_TOKEN"
OPEN_PATHS = frozenset({"/healthz"})
_MIN_TOKEN_CHARS = 16


def is_loopback(host: str) -> bool:
    """Whether ``host`` binds the loopback interface only (``localhost`` included)."""
    name = (host or "").strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def resolve_token(env: dict[str, str]) -> tuple[str, bool]:
    """The token to require, and whether it was generated here (so it must be shown)."""
    given = (env.get(TOKEN_ENV) or "").strip()
    if given:
        if len(given) < _MIN_TOKEN_CHARS:
            raise ValueError(f"{TOKEN_ENV} is shorter than {_MIN_TOKEN_CHARS} characters")
        return given, False
    return secrets.token_urlsafe(32), True


class BearerAuth:
    """ASGI middleware: refuse any HTTP request without the token, before the app sees it."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._token = token.encode()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        header = b""
        for name, value in scope.get("headers") or []:
            if name.lower() == b"authorization":
                header = value
                break
        scheme, _, given = header.partition(b" ")
        if scheme.lower() == b"bearer" and hmac.compare_digest(given.strip(), self._token):
            await self.app(scope, receive, send)
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"www-authenticate", b'Bearer realm="lyra-browser"'),
                    (b"content-type", b"text/plain"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"Unauthorized"})
