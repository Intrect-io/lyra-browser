"""Keep known secret values out of what a run writes and what a model reads.

The audit already redacts the arguments that carry typed values. A secret can still come
back another way: a page that echoes a field, a captured POST body, a tool result that
quotes the form. A ``Scrubber`` holds the values that must never appear (a password, a
TOTP seed) and replaces them, as they are and as a form or URL encodes them, wherever
text is written or returned. Values shorter than four characters are not held: replacing
them would mangle ordinary text and they protect nothing.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, quote_plus

MARK = "<secret>"
MIN_LEN = 4


# What a browser leaves unencoded. Python's ``quote`` keeps ``~`` and encodes ``*``; a
# form post (WHATWG application/x-www-form-urlencoded) does the opposite, and
# ``encodeURIComponent`` keeps both and ``!'()`` too. A needle in the wrong one misses.
_FORM_SAFE = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789*-._")
_URI_COMPONENT_SAFE = _FORM_SAFE | frozenset(b"!~'()")


def _percent(secret: str, safe: frozenset[int], space: str) -> str:
    out = []
    for byte in secret.encode("utf-8"):
        if byte in safe:
            out.append(chr(byte))
        elif byte == 0x20:
            out.append(space)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def spellings(secret: str) -> set[str]:
    """Every way ``secret`` is written where a run keeps it.

    As it is; URL-encoded the way Python, a browser form and ``encodeURIComponent`` each do
    it, in either hex case; and each of those JSON-escaped once or twice (a JSON body that
    is itself stored in a JSON line), with and without ASCII escapes.
    """
    encoded = {
        secret,
        quote(secret, safe=""),
        quote_plus(secret),
        _percent(secret, _FORM_SAFE, "+"),
        _percent(secret, _URI_COMPONENT_SAFE, "%20"),
    }
    encoded |= {_lower_hex(form) for form in encoded}
    forms = set(encoded)
    for form in encoded:
        for ascii_only in (True, False):
            once = json.dumps(form, ensure_ascii=ascii_only)[1:-1]
            twice = json.dumps(once, ensure_ascii=ascii_only)[1:-1]
            forms |= {once, twice}
    return {form for form in forms if form}


def _lower_hex(form: str) -> str:
    """``%2A`` as ``%2a``: both are the same byte, and some encoders write the second."""
    parts = form.split("%")
    return parts[0] + "".join("%" + p[:2].lower() + p[2:] for p in parts[1:])


class Scrubber:
    def __init__(self, secrets: list[str] | tuple[str, ...] = ()) -> None:
        self._needles: list[str] = []
        for secret in secrets:
            self.add(secret)

    def add(self, secret: str) -> None:
        if not secret or len(secret) < MIN_LEN:
            return
        for form in spellings(secret):
            if form not in self._needles:
                self._needles.append(form)
        self._needles.sort(key=len, reverse=True)

    def __bool__(self) -> bool:
        return bool(self._needles)

    def text(self, value: str) -> str:
        for needle in self._needles:
            if needle in value:
                value = value.replace(needle, MARK)
        return value

    def data(self, value: Any) -> Any:
        """A JSON-shaped value with every string scrubbed."""
        if not self._needles:
            return value
        return json.loads(self.text(json.dumps(value, ensure_ascii=False, default=str)))
