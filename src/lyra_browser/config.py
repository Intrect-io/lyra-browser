"""Configuration for the lyra-browser MCP server.

Paths default into the data dir of whichever agent harness spawned the server
(VEGA or Hermes) so the browser profile, audit trail and captures sit where
that client can use them. Every value can be overridden by env vars, which is
how a client passes per-install settings through its MCP server config.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .origin import Origin, parse_origin
from .private import private_dir

# Which agent harness is on the other end of the wire. It decides defaults
# only — where data and captures go, whether a window is expected, and how
# captures reach the model — never how permissions are judged.
CLIENTS = frozenset({"vega", "hermes", "generic", "remote", "claude-code"})


def _env(name: str, default: str | None = None) -> str | None:
    """Read ``LYRA_BROWSER_*``, falling back to the pre-rename ``VEGA_BROWSER_*``.

    The browser used to be called vega-browser; installs that still export the
    old names keep working. The new name wins when both are set.
    """
    value = os.environ.get(name)
    if value is None and name.startswith("LYRA_BROWSER_"):
        value = os.environ.get("VEGA_BROWSER_" + name.removeprefix("LYRA_BROWSER_"))
    return default if value is None else value


def _home_data_dir() -> Path:
    """``~/.lyra-browser``, or the old ``~/.vega-browser`` while only that exists."""
    new = Path.home() / ".lyra-browser"
    old = Path.home() / ".vega-browser"
    return old if old.exists() and not new.exists() else new


def _detect_client() -> str:
    """Name the client from the environment it gave us.

    Order: LYRA_BROWSER_CLIENT > VEGA_DATA_DIR (vega) > HERMES_HOME (hermes) >
    generic. Hermes passes its stdio servers a whitelisted environment without
    HERMES_HOME, so a Hermes install usually says so explicitly (``--client
    hermes``); detection is the convenience, not the contract. ``claude-code``
    is never detected: the Claude Code plugin passes ``--client claude-code``,
    and a ``claude -p`` harness (the UAT brain) stays ``generic`` on purpose.
    """
    explicit = (_env("LYRA_BROWSER_CLIENT") or "").strip().lower()
    if explicit in CLIENTS:
        return explicit
    if os.environ.get("VEGA_DATA_DIR"):
        return "vega"
    if os.environ.get("HERMES_HOME"):
        return "hermes"
    return "generic"


def _hermes_home() -> Path:
    """Hermes' home dir, resolved the way Hermes resolves it."""
    explicit = os.environ.get("HERMES_HOME", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "hermes"
    return Path.home() / ".hermes"


def _default_data_dir(client: str = "generic") -> Path:
    """Resolve the base data dir for ``client``.

    Order: LYRA_BROWSER_DATA_DIR > VEGA_DATA_DIR/browser (vega) >
    HERMES_HOME/browser (hermes) > ~/.lyra-browser.

    One dir per client is deliberate: the profile holds real logins and
    Chromium locks it, so two harnesses sharing one would have the second
    launch fail while the first is open. ``claude-code`` shares ``generic``'s
    dir on purpose: both are a person at this machine, and the profile lock
    hands a second server an instance profile rather than failing it.
    """
    explicit = _env("LYRA_BROWSER_DATA_DIR")
    if explicit:
        return Path(explicit).expanduser()
    vega = os.environ.get("VEGA_DATA_DIR")
    if client == "vega" and vega:
        return Path(vega).expanduser() / "browser"
    if client == "hermes":
        return _hermes_home() / "browser"
    return _home_data_dir()


def _default_capture_dir(data_dir: Path, client: str = "generic") -> Path:
    """Where screenshots and element captures are written.

    Order: LYRA_BROWSER_CAPTURE_DIR > VEGA_DATA_DIR/uploads/browser (vega) >
    HERMES_HOME/cache/browser (hermes) > <data_dir>/captures.

    The middle two are deliberate coupling, one per client. VEGA only attaches
    an image to a model turn when the file sits under its own uploads root
    (``pipeline/image_history.py``). Hermes lets the model look at a local file
    through ``vision_analyze``, and under a sandboxed terminal backend reads
    host paths only inside ``$HERMES_HOME/cache`` and its siblings
    (``tools/image_source.py``). A capture written anywhere else is a file the
    model never sees.
    """
    explicit = _env("LYRA_BROWSER_CAPTURE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    vega = os.environ.get("VEGA_DATA_DIR")
    if client == "vega" and vega:
        return Path(vega).expanduser() / "uploads" / "browser"
    if client == "hermes":
        return _hermes_home() / "cache" / "browser"
    return data_dir / "captures"


def _default_download_dir(data_dir: Path) -> Path:
    """Where files the agent asked to download are saved.

    Order: LYRA_BROWSER_DOWNLOAD_DIR > <data_dir>/downloads. Unlike captures, no
    client has a place its model reads from by default, so this follows the data
    dir — which is already per client.
    """
    explicit = _env("LYRA_BROWSER_DOWNLOAD_DIR")
    if explicit:
        return Path(explicit).expanduser()
    return data_dir / "downloads"


def _has_display() -> bool:
    """Whether a headful window could open here.

    Only Linux can tell from the environment: a desktop session exports
    DISPLAY or WAYLAND_DISPLAY, and a client that strips them (Hermes keeps a
    whitelist) or a server without one leaves neither. macOS and Windows open
    windows without either variable.
    """
    if not sys.platform.startswith("linux"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


# Where X servers put their sockets. A module constant so tests can point it at a
# directory of their own instead of the host's.
X11_SOCKET_DIR = Path("/tmp/.X11-unix")
# Clients that are a person at this machine: on a host with no display of its own
# they are the ones a persistent VNC display (``lyra-browser vnc install``) is for.
# Hermes and remote reach their user elsewhere and stay headless.
_PERSISTENT_DISPLAY_CLIENTS = frozenset({"generic", "claude-code"})
VNC_SIDECAR_NAME = "vnc.json"


def vnc_dir() -> Path:
    """Where ``lyra-browser vnc install`` keeps the password file and the sidecar.

    Host-wide, not per client: one display serves every harness on this machine.
    ``LYRA_BROWSER_VNC_DIR`` > ``$XDG_CONFIG_HOME/lyra-browser/vnc`` >
    ``~/.config/lyra-browser/vnc``.
    """
    explicit = _env("LYRA_BROWSER_VNC_DIR")
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "lyra-browser" / "vnc"


def read_vnc_sidecar(directory: Path | None = None) -> dict | None:
    """What ``vnc install`` recorded (display, port, listen, screen), or None."""
    try:
        data = json.loads(((directory or vnc_dir()) / VNC_SIDECAR_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("display"), str) else None


def display_number(display: str) -> int | None:
    """``":98"`` / ``":98.0"`` -> 98; a remote or malformed display -> None."""
    m = re.fullmatch(r":(\d+)(?:\.\d+)?", display.strip())
    return int(m.group(1)) if m else None


def display_alive(display: str, *, own: bool = False) -> bool:
    """Whether a local X server answers on ``display``, judged by its socket.

    The socket is what Chrome connects to, and checking it costs a stat: the
    server must not start (or wait on) anything to find out. ``own``: the socket must
    also belong to this user. The persistent display is lyra's own Xvfb; one another
    user started on the same number while it was down would be handed the logged-in
    browser (audit A20).
    """
    number = display_number(display)
    if number is None:
        return False
    try:
        st = (X11_SOCKET_DIR / f"X{number}").stat()
    except OSError:
        return False
    return not own or not hasattr(os, "getuid") or st.st_uid == os.getuid()


def _inherited_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _persistent_display(client: str) -> tuple[str | None, dict | None]:
    """The VNC display to open the window on, and what ``vnc install`` recorded.

    Only where a person at this machine is the client and the process has no
    display of its own: an inherited DISPLAY is a desktop someone is looking at.
    A sidecar whose X server is not up is ignored (headless, as before).
    """
    if not sys.platform.startswith("linux") or client not in _PERSISTENT_DISPLAY_CLIENTS:
        return None, None
    if _inherited_display():
        return None, None
    sidecar = read_vnc_sidecar()
    if sidecar is None or not display_alive(sidecar["display"], own=True):
        return None, None
    return sidecar["display"], sidecar


def _default_headless(client: str) -> bool:
    """Headless unless someone could be at the window.

    Hermes answers through chat — CLI, Telegram, Slack — not at the browser,
    and does not hand its servers a display, so its default is headless. A
    remote client reaches a server nobody sits in front of, so it is headless
    too. A Linux process with no display cannot open a window at all;
    launching headful there is a crash, headless is a working session that
    reports ``attended=false``. ``generic`` and ``claude-code`` are a person at
    this machine, so they get a window wherever one can open.
    """
    return client in ("hermes", "remote") or not _has_display()


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(value) if value else default
    except ValueError:
        return default


def _as_viewport(value: str | None, default: tuple[int, int]) -> tuple[int, int]:
    """``WIDTHxHEIGHT`` (``390x844``); anything else, or a side outside 200..4000, is the default.

    A viewport is how a layout is judged at phone and tablet width, so a typo must not
    silently launch at some other size: the default is the size the tests expect.
    """
    match = re.fullmatch(r"\s*(\d{3,4})\s*[xX]\s*(\d{3,4})\s*", value or "")
    if not match:
        return default
    width, height = int(match.group(1)), int(match.group(2))
    if not (200 <= width <= 4000 and 200 <= height <= 4000):
        return default
    return width, height


def _as_float(value: str | None, default: float) -> float:
    """Parse a numeric env var, falling back rather than crashing the server."""
    try:
        return float(value) if value else default
    except ValueError:
        return default


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_optional_bool(value: str | None) -> bool | None:
    """Like ``_as_bool``, but unset (or blank) stays None: "not decided"."""
    if value is None or not value.strip():
        return None
    return _as_bool(value, default=False)


# Fields whose value has to be one of a fixed set. An unreadable value is not a
# third behaviour: `enforcement_mode` once fell into one that refused traffic but
# never spent a grant, and an unreadable `consent_channel` lands on the weakest
# one there is. Anything unrecognised goes back to the declared default.
_CHOICES: dict[str, frozenset[str]] = {
    "enforcement_mode": frozenset({"observe", "enforce"}),
    "consent_channel": frozenset({"auto", "elicit", "legacy", "off", "autonomous"}),
    "driver": frozenset({"auto", "patchright", "playwright", "native"}),
    "guard_backend": frozenset({"route", "cdp"}),
}


# --------------------------------------------------------------------------
# Trusted origins — sites the operator has pre-approved
# --------------------------------------------------------------------------

# One DNS label: ASCII letters, digits and inner hyphens. ASCII only, on purpose:
# a lookalike in another script must not be spellable here (an IDN is written in
# the punycode form a browser reports anyway).
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# ``[scheme://]host[:port][/]`` and nothing else. Userinfo, path, query and
# fragment are refused rather than interpreted: an entry that a URL parser could
# read two ways (``https://kvraudio.com@evil.io``) is not a site anyone meant.
_ENTRY = re.compile(r"(?:(?P<scheme>https?)://)?(?P<host>[a-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?/?")
_LIST_SEPARATOR = re.compile(r"[,\s]+")


def _is_hostname(host: str) -> bool:
    """A dotted ASCII name (an IPv4 literal passes): every label well formed, none empty."""
    return len(host) <= 253 and all(_LABEL.fullmatch(label) for label in host.split("."))


def _exact_origin(entry: str) -> Origin | None:
    """``https://host[:port]`` as written; a bare ``host`` is ``https://host``."""
    found = _ENTRY.fullmatch(entry)
    if found is None or not _is_hostname(found["host"]):
        return None
    scheme, port = found["scheme"], found["port"]
    if scheme is None:
        if port is not None:
            # "localhost:3000" leaves http-or-https open; a port takes the full form.
            return None
        scheme = "https"
    number = int(port) if port is not None else None
    if number is not None and not 0 < number < 65536:
        return None
    # Through parse_origin, so an entry and a page URL are normalised by the same
    # code (a default port folds away) and can only differ in what they say.
    origin = parse_origin(f"{scheme}://{found['host']}" + (f":{number}" if number else ""))
    return None if origin.is_opaque else origin


def _wildcard_suffix(entry: str) -> str | None:
    """``*.example.com`` -> ``example.com``, or None when it would trust too much.

    Two labels at least (``*.com`` is every .com site), and a last label that
    starts with a letter: a TLD is never numeric, which is what refuses
    ``*.127.0.0.1`` and every other IP-shaped base. Whether a two-label base is
    itself a public suffix (``*.co.uk``, ``*.github.io``) is a list this module
    does not carry; the operator has to know that.
    """
    if not entry.startswith("*."):
        return None
    base = entry[2:]
    if not _is_hostname(base) or "." not in base or not base.rpartition(".")[2][0].isalpha():
        return None
    return base


@dataclass(frozen=True, slots=True)
class TrustedOrigins:
    """Sites the operator has pre-approved. Build with ``parse_trusted_origins``."""

    origins: tuple[Origin, ...] = ()
    """Whole origins: a full-origin entry, or a bare host read as ``https://host``."""
    suffixes: tuple[str, ...] = ()
    """``example.com`` for ``*.example.com``: https on the default port, at any depth
    below it, and never ``example.com`` itself."""

    @property
    def entries(self) -> tuple[str, ...]:
        """The list in canonical text form. Parsing it back gives an equal list."""
        exact = (origin.describe() for origin in self.origins)
        return (*exact, *(f"*.{suffix}" for suffix in self.suffixes))

    def entry_for(self, origin: Origin) -> str | None:
        """The entry that vouches for ``origin``, or None.

        Compares ``(scheme, host, port)`` fields and never a string prefix:
        prefixes are how ``kvraudio.com.evil.io`` and ``kvraudio.com@evil.io``
        get through.
        """
        if origin.is_opaque:
            return None
        # Exactly as spelt: a trusted list errs toward asking, so `kvraudio.com.` (the
        # same host fully qualified) is asked about. The deny list is matched the other
        # way (``host_entry_for``).
        if origin in self.origins:
            return origin.describe()
        if origin.scheme == "https" and origin.port is None:
            return self._suffix_for(origin.host)
        return None

    def host_entry_for(self, origin: Origin) -> str | None:
        """The entry naming ``origin``'s host on any scheme and port, or None. For a deny list.

        A list of sites to refuse has to hold however the site is reached: ``http://`` as
        well as ``https://`` (the upgrade from one to the other is a hop the guard lets
        through unjudged), another port, a trailing dot. An entry with an explicit port
        still names that port alone.
        """
        if origin.is_opaque:
            return None
        # `bank.example.` is the same host fully qualified: the browser resolves and
        # serves it as `bank.example`, so a deny list must not tell the two apart.
        host = origin.host.rstrip(".")
        for entry in self.origins:
            if entry.host == host and (entry.port is None or entry.port == origin.port):
                return entry.describe()
        return self._suffix_for(host)

    def _suffix_for(self, host: str) -> str | None:
        for suffix in self.suffixes:
            head = host.removesuffix("." + suffix)
            # Something real must stand in front of the dot: `*.example.com`
            # is not `example.com`, nor `.example.com`, nor `a..example.com`.
            if head != host and _is_hostname(head):
                return f"*.{suffix}"
        return None


def parse_trusted_origins(raw: str | Iterable[str] | None) -> TrustedOrigins:
    """Read the operator's list of trusted sites; whatever it cannot vouch for is dropped.

    ``raw`` is the env text, or a sequence of such texts; either way entries are
    separated by commas and/or whitespace. Three forms are understood, and nothing else:

    * ``https://www.kvraudio.com``, ``http://localhost:3000`` — exactly that
      scheme, host and port (a default port is the same as none).
    * ``kvraudio.com`` — ``https`` only, that host only: not its subdomains, not http.
    * ``*.example.com`` — ``https`` only, any subdomain of ``example.com`` on the
      default port, but not ``example.com`` itself.

    Everything else is dropped without a word, because a list that refuses to
    load locks the operator out over a typo while a list that guesses opens a
    hole: empty and garbage entries, non-ASCII text, userinfo, paths, queries, a
    port on a bare host, IPv6 literals, any scheme but http(s) (``file:``,
    ``data:``, ``about:``, ``blob:`` name no site), a lone ``*``, single-label
    wildcards (``*.com``) and wildcards on an IP literal. Hosts are lowercased.
    """
    if raw is None:
        texts: Iterable[str] = ()
    elif isinstance(raw, str):
        texts = (raw,)
    else:
        texts = (item for item in raw if isinstance(item, str))
    origins: dict[Origin, None] = {}  # insertion-ordered and de-duplicated
    suffixes: dict[str, None] = {}
    for token in (token for text in texts for token in _LIST_SEPARATOR.split(text)):
        if not token.isascii():
            # Checked before lower(): the Kelvin sign lowercases to a plain "k".
            continue
        entry = token.lower()
        if (suffix := _wildcard_suffix(entry)) is not None:
            suffixes[suffix] = None
        elif (origin := _exact_origin(entry)) is not None:
            origins[origin] = None
    return TrustedOrigins(tuple(origins), tuple(suffixes))


@dataclass(slots=True)
class Config:
    """Runtime configuration, populated from env with sane local-first defaults."""

    # The agent harness serving as MCP client — see CLIENTS. Resolved first
    # because the paths and the headless default below derive from it.
    client: str = field(default_factory=_detect_client)
    # None until __post_init__ resolves it for ``client``.
    data_dir: Path | None = None
    # Persistent Chromium profile dir — keeps logins/cookies between runs.
    profile_dir: Path = field(init=False)
    audit_path: Path = field(init=False)
    # Where captures land — derived like profile_dir, see _default_capture_dir.
    capture_dir: Path = field(init=False)
    # Where save_deliverable writes. None: ``<data_dir>/deliverables``.
    deliverables_dir: Path | None = None
    # How many capture files to keep. Every screenshot is a new file, so an
    # agent that looks at the page on every turn would otherwise fill the disk
    # over a long session. Oldest go first; 0 disables pruning.
    capture_keep: int = 200
    # Captures larger than this on their long edge are downscaled (``0``: never), and
    # report the ``scale`` that maps their pixels back to CSS pixels (marks.py).
    capture_max_edge: int = 1568
    # A screenshot first waits, at most this long, for the page to stop changing
    # (evidence.wait_stable). ``0``: capture at once.
    capture_settle_ms: int = 1000
    # Action replies carry ``visual_change`` from before/after thumbnails (evidence.py).
    evidence: bool = True

    # Where downloads land — derived like capture_dir, see _default_download_dir.
    download_dir: Path = field(init=False)
    # How many saved downloads to keep there. Only files this server saved are
    # ever deleted, however this dir was chosen: an operator may point it at a
    # folder that holds other things. Oldest go first; 0 keeps every one.
    download_keep: int = 200
    # The largest file that is kept, in bytes. A bigger one is deleted and
    # reported rather than saved. 0 lifts the limit.
    download_max_bytes: int = 200 * 1024 * 1024
    # How long a call that asked for a download waits for the file once it has
    # started, before it is cancelled. A download that never starts is a shorter
    # wait — the call's own timeout.
    download_timeout_s: float = 120.0
    # How long a call that did NOT ask for a download keeps listening after it
    # acts, so one the page starts is reported as blocked instead of passing for a
    # plain success. Measured: the browser's download event lands within ~20ms of
    # the click returning, hence 100ms. The same window is how long a click, a key press
    # and a typed Enter go on listening for a navigation the guard refuses or a tab the
    # page opens (tools/aftermath.py); hover and plain typing linger at most 40ms of it.
    # 0 turns listening after an action off.
    download_settle_s: float = 0.1

    # Browser window. None means "decide for this client and host" (see
    # _default_headless): headful where someone can watch, headless where
    # nobody can. An explicit True/False always wins.
    headless: bool | None = None
    # The X display the window opens on when it is not the inherited one. Set
    # explicitly (LYRA_BROWSER_DISPLAY), or resolved from a persistent VNC display
    # that ``lyra-browser vnc install`` set up (see _persistent_display). None:
    # whatever display the process inherited, if any.
    display: str | None = None
    # What ``vnc install`` recorded about that display (port, listen address), so
    # open_browser can tell the agent where the user watches. Never a password.
    vnc: dict | None = None
    # Mirror every audit record to stderr as well as audit.jsonl. A container's
    # disk is gone when it sleeps; its stderr is collected by the platform.
    audit_stderr: bool = False
    # Explicit channel override (e.g. "chrome", "msedge"). When unset, the session
    # tries the user's installed browsers in order — see browser_candidates().
    channel: str | None = None
    # Allow falling back to Playwright's bundled Chromium. That binary only exists
    # after `playwright install chromium`, which an end user with only VEGA.app has
    # NOT run — so for them this fallback is a no-op and they rely on system Chrome.
    allow_bundled_fallback: bool = True
    viewport_width: int = 1280
    viewport_height: int = 800
    # Route the browser through this proxy (e.g. "socks5://host:1080"), for UAT runs
    # that must not share the operator's egress IP: per-IP rate limits, quotas and
    # IP-based analytics exclusion all key on it. None means a direct connection.
    proxy: str | None = None

    # Human-in-the-loop. When True, risk-gated actions require an explicit
    # confirm=True before they execute.
    require_approval: bool = True

    # How consent is obtained:
    #   "elicit" — ask over MCP. The answer arrives from the client, so the model
    #              cannot forge it. Requires a client that implements elicitation.
    #   "legacy" — honour confirm=True. That is the model's own assertion, not a
    #              person's, and it is recorded as such. Default because VEGA does
    #              not implement elicitation yet and the alternative is denying
    #              every gated action.
    #   "off"    — do not ask.
    #   "autonomous" — nobody is there to ask, so answer: every site may be navigated to and
    #              interacted with, and a declared SUBMIT / UPLOAD / DOWNLOAD is approved
    #              (single-use, audited as ``autonomous``). PUBLISH, opaque origins
    #              (file:, data:, javascript:) and ``denied_origins`` are still refused.
    consent_channel: str = "auto"
    # Claude Code client only: when Claude Code runs in bypassPermissions mode, answer
    # consent requests without asking (audited as ``bypass``). The mode reaches the
    # server through the plugin's PreToolUse hook, never from a tool argument the
    # model sets (see bypass.py). ``denied_origins``, opaque origins and a takeover
    # still win.
    follow_bypass: bool = True
    # The virtual cursor (cursor.py): a pointer drawn with the DevTools overlay that
    # travels to each pointer action's target, the real mouse moving along the same
    # path. ``LYRA_BROWSER_CURSOR=off`` removes both. ``cursor_ms`` is the travel time.
    cursor: bool = True
    cursor_ms: int = 300
    # The first open_browser on an empty lyra profile offers the user's own browser
    # profiles to import, by elicitation (profile_onboard.py). Asked only where a person
    # answers: never under ``autonomous``, ``legacy``, ``off`` or bypass. UAT turns it off.
    first_run_import: bool = True
    # Opt-in: each open_browser re-imports the profile the user imported, when its files
    # changed since (same browser, profile and sites; ``LYRA_BROWSER_PROFILE_SYNC=1``).
    profile_sync: bool = False
    # How long an unanswered prompt holds its tool call before it becomes a
    # denial. Five minutes suits a person at a screen; a gateway nobody is
    # watching wants it short (docs/HERMES_INTEGRATION.md).
    consent_timeout_s: float = 300.0
    # How many times the same bot check (vendor at an origin) may stop the agent before
    # navigate answers ``challenge_abandoned`` instead of ``challenge``.
    challenge_max_attempts: int = 3
    # ``"module:function"`` of an operator-installed solver an interactive bot check is
    # handed to when nobody is attending. None: checks are named and handed over only.
    captcha_solver: str | None = None
    # Sites the operator has pre-approved for NAVIGATE (and the INTERACT it
    # implies), so one they always use is not asked about again. Entry forms:
    # see parse_trusted_origins. An answer, not a consent channel, and never a
    # single-use scope. Normalised in __post_init__: unreadable entries are gone.
    trusted_origins: tuple[str, ...] = ()
    # Sites where the operator has also pre-approved *sending*: SUBMIT (a non-idempotent
    # request sent from that origin) and UPLOAD (a local file handed to its page), for
    # acceptance runs against one's own product. A separate list on purpose:
    # ``trusted_origins`` never answers a single-use scope, and a site listed there must
    # not become send-trusted by being roaming-trusted. Same entry forms. Never PUBLISH or
    # DOWNLOAD, and each approval stays single-use.
    trusted_send_origins: tuple[str, ...] = ()
    # Sites that are refused whatever else says yes: the trusted lists, a live grant and the
    # ``autonomous`` channel all step aside. Same entry forms. Empty by default.
    denied_origins: tuple[str, ...] = ()
    # How long a grant stays usable. Effects that cannot be undone ignore this
    # and are single-use regardless (see permission.py).
    grant_ttl_s: float = 600.0
    # How long a finished action's unused one-shot scope survives. Not zero: a
    # click's navigation can leave just after the call returns, and reclaiming
    # before then refuses the submission the user approved.
    scope_release_grace_s: float = 2.0
    # How long a holder may go quiet before another session may claim the
    # browser. Closing is owner-only, so without a timeout a client that drops
    # with its window open locks the server for the life of the process. The
    # handoff closes the window, so this is long enough that a person watching
    # one the agent is not currently driving does not lose it.
    owner_idle_timeout_s: float = 900.0
    spaces: bool = False
    """Serve several MCP sessions at once, each in its own space (its tabs, grants and
    captures) of the one browser. Opt-in: ``LYRA_BROWSER_SPACES=1``. Off, the browser
    serves one session at a time (``session_conflict``). See spaces.py."""
    steps_reply: str = "compact"
    """How ``run_steps`` reports the steps that ran before the last: ``compact`` (status
    and the few fields needed to go on) or ``full`` (each tool's whole reply, as before
    2026-12). ``LYRA_BROWSER_STEPS_REPLY``; anything but ``full`` is compact. See
    tools/steps.py."""
    # "enforce" blocks navigations that no grant covers; "observe" only records
    # what it would have blocked, which is how a change to this layer gets
    # measured for false positives before it is switched on.
    # Downloads follow the same switch (downloads.py): enforce cancels one that no
    # grant covers, observe saves it anyway and records it as `would_block`.
    #
    # Note that observe is deliberately more permissive than enforce in one way:
    # it does not spend single-use grants, so an approved submission stays usable
    # and a later undeclared one can slip past the observation. It measures false
    # positives accurately; it under-reports what enforce would catch.
    enforcement_mode: str = "enforce"
    # Which driver launches the browser. "patchright" is a drop-in fork of Playwright
    # that does not send Runtime.enable — the one CDP call Kasada refuses on — and
    # "auto" takes it when installed. "native" needs no Playwright at all — Chrome over
    # raw DevTools (lyra_browser.native) — and is what `auto` takes when a browser is
    # installed, always with the cdp guard. See session.load_driver.
    driver: str = "auto"
    # Where the navigation guard sits. "route" is Playwright's context.route: it sees
    # the first request of a redirect chain only, and Playwright's cache-disable that
    # comes with it is what DataDome (etsy.com) refuses. "cdp" judges documents only,
    # redirect hops included, from a second DevTools connection over a loopback
    # debugging port (cdp_guard.py); that port is an open service, see README.md
    # "Debugging port". With "cdp" the session closes the window if the guard is lost.
    guard_backend: str = "route"
    # Native driver only: keep Chrome's renderer sandbox on. Playwright always launches
    # with --no-sandbox; the native driver does not, because this browser holds real
    # logins. A container that cannot sandbox (no user namespaces) turns it off.
    sandbox: bool = True

    def __post_init__(self) -> None:
        if self.client not in CLIENTS:
            self.client = _detect_client()
        if self.data_dir is None:
            self.data_dir = _default_data_dir(self.client)
        if self.display is None and self.vnc is None:
            self.display, self.vnc = _persistent_display(self.client)
        elif self.display is not None and self.vnc is None:
            sidecar = read_vnc_sidecar()
            if sidecar is not None and sidecar.get("display") == self.display:
                self.vnc = sidecar
        if self.headless is None:
            self.headless = _default_headless(self.client) and not (
                self.display and self.client not in ("hermes", "remote")
            )
        self.profile_dir = self.data_dir / "profile"
        self.audit_path = self.data_dir / "audit.jsonl"
        self.capture_dir = _default_capture_dir(self.data_dir, self.client)
        self.download_dir = _default_download_dir(self.data_dir)
        for name, allowed in _CHOICES.items():
            if getattr(self, name) not in allowed:
                setattr(self, name, type(self).__dataclass_fields__[name].default)
        # The native driver has no context.route: its guard is the cdp sidecar, the
        # stricter of the two (every redirect hop), so asking for native asks for that.
        if self.driver == "native":
            self.guard_backend = "cdp"
        # Spaces judge a request by the target it came from; only the cdp sidecar knows
        # that for a popup's first request (Playwright hands the route no frame for it,
        # measured 2026-12-02), so spaces take the cdp guard on every driver.
        if self.spaces:
            self.guard_backend = "cdp"
        # Turning approval off is an explicit instruction not to ask anyone.
        if not self.require_approval:
            self.consent_channel = "off"
        # Keep only what could be read as a site; the text left is canonical.
        self.trusted_origins = parse_trusted_origins(self.trusted_origins).entries
        self.trusted_send_origins = parse_trusted_origins(self.trusted_send_origins).entries
        self.denied_origins = parse_trusted_origins(self.denied_origins).entries

    def origin_denied(self, origin: Origin) -> str | None:
        """The ``denied_origins`` entry that matches ``origin``, or None.

        Matched on the host (``TrustedOrigins.host_entry_for``): a denied site stays
        denied over ``http``, on another port and spelt with a trailing dot.
        """
        if not self.denied_origins:
            return None
        return parse_trusted_origins(self.denied_origins).host_entry_for(origin)

    @property
    def attended(self) -> bool:
        """Whether a human can actually see (and grab) the window we drive.

        Headless is not merely "no window" — it means nobody is watching, so the
        collaboration primitives (highlight, ask-the-user, takeover) have no one
        to talk to and must say so instead of pretending they worked.
        """
        return not self.headless

    @property
    def watch(self) -> dict | None:
        """Where the user watches a window on a persistent VNC display, or None.

        The address only: the password stays in the file ``vnc install`` wrote,
        and never reaches the model.
        """
        if self.headless or not self.display or not self.vnc:
            return None
        listen, port = self.vnc.get("listen"), self.vnc.get("port")
        if not listen or not port:
            return None
        host = f"[{listen}]" if ":" in str(listen) else str(listen)
        return {"vnc": f"{host}:{port}", "display": self.display}

    @classmethod
    def from_env(cls, client: str | None = None) -> Config:
        """Build from the environment. ``client`` (the ``--client`` flag) beats
        detection; paths and the headless default follow whichever wins."""
        return cls(
            client=client if client in CLIENTS else _detect_client(),
            headless=_as_optional_bool(_env("LYRA_BROWSER_HEADLESS")),
            display=_env("LYRA_BROWSER_DISPLAY") or None,
            viewport_width=_as_viewport(
                _env("LYRA_BROWSER_VIEWPORT"),
                (
                    cls.__dataclass_fields__["viewport_width"].default,
                    cls.__dataclass_fields__["viewport_height"].default,
                ),
            )[0],
            viewport_height=_as_viewport(
                _env("LYRA_BROWSER_VIEWPORT"),
                (
                    cls.__dataclass_fields__["viewport_width"].default,
                    cls.__dataclass_fields__["viewport_height"].default,
                ),
            )[1],
            channel=_env("LYRA_BROWSER_CHANNEL") or None,
            proxy=_env("LYRA_BROWSER_PROXY") or None,
            allow_bundled_fallback=_as_bool(_env("LYRA_BROWSER_ALLOW_BUNDLED"), default=True),
            audit_stderr=_as_bool(_env("LYRA_BROWSER_AUDIT_STDERR"), default=False),
            require_approval=_as_bool(_env("LYRA_BROWSER_REQUIRE_APPROVAL"), default=True),
            consent_channel=(
                _env("LYRA_BROWSER_CONSENT_CHANNEL")
                or cls.__dataclass_fields__["consent_channel"].default
            ),
            # Blank counts as unset: a plugin install that predates the option
            # substitutes an empty string, and that must not read as "off".
            follow_bypass=_as_optional_bool(_env("LYRA_BROWSER_FOLLOW_BYPASS")) is not False,
            consent_timeout_s=_as_float(_env("LYRA_BROWSER_CONSENT_TIMEOUT"), default=300.0),
            challenge_max_attempts=max(
                1, _as_int(_env("LYRA_BROWSER_CHALLENGE_MAX_ATTEMPTS"), default=3)
            ),
            captcha_solver=_env("LYRA_BROWSER_CAPTCHA_SOLVER") or None,
            trusted_origins=parse_trusted_origins(_env("LYRA_BROWSER_TRUSTED_ORIGINS")).entries,
            trusted_send_origins=parse_trusted_origins(
                _env("LYRA_BROWSER_TRUSTED_SEND_ORIGINS")
            ).entries,
            denied_origins=parse_trusted_origins(_env("LYRA_BROWSER_DENIED_ORIGINS")).entries,
            grant_ttl_s=_as_float(_env("LYRA_BROWSER_GRANT_TTL"), default=600.0),
            scope_release_grace_s=_as_float(
                _env("LYRA_BROWSER_RELEASE_GRACE"),
                default=cls.__dataclass_fields__["scope_release_grace_s"].default,
            ),
            owner_idle_timeout_s=_as_float(
                _env("LYRA_BROWSER_OWNER_IDLE_TIMEOUT"),
                default=cls.__dataclass_fields__["owner_idle_timeout_s"].default,
            ),
            # Read the field default rather than repeating it: this line said
            # "observe" while the field said "enforce", so the server everyone runs
            # had its only enforcement layer switched off while the docs, the tests
            # and the class all claimed otherwise.
            enforcement_mode=(
                _env("LYRA_BROWSER_ENFORCEMENT")
                or cls.__dataclass_fields__["enforcement_mode"].default
            ),
            driver=(_env("LYRA_BROWSER_DRIVER") or cls.__dataclass_fields__["driver"].default),
            guard_backend=(
                _env("LYRA_BROWSER_GUARD") or cls.__dataclass_fields__["guard_backend"].default
            ),
            sandbox=_as_bool(_env("LYRA_BROWSER_SANDBOX"), default=True),
            spaces=_as_bool(_env("LYRA_BROWSER_SPACES"), default=False),
            steps_reply=(
                "full"
                if (_env("LYRA_BROWSER_STEPS_REPLY") or "").strip().lower() == "full"
                else "compact"
            ),
            cursor=_as_optional_bool(_env("LYRA_BROWSER_CURSOR")) is not False,
            first_run_import=_as_optional_bool(_env("LYRA_BROWSER_FIRST_RUN_IMPORT")) is not False,
            profile_sync=_as_optional_bool(_env("LYRA_BROWSER_PROFILE_SYNC")) is True,
            cursor_ms=_as_int(
                _env("LYRA_BROWSER_CURSOR_MS"),
                default=cls.__dataclass_fields__["cursor_ms"].default,
            ),
            capture_max_edge=_as_int(
                _env("LYRA_BROWSER_CAPTURE_MAX_EDGE"),
                default=cls.__dataclass_fields__["capture_max_edge"].default,
            ),
            capture_settle_ms=_as_int(
                _env("LYRA_BROWSER_CAPTURE_SETTLE_MS"),
                default=cls.__dataclass_fields__["capture_settle_ms"].default,
            ),
            evidence=_as_optional_bool(_env("LYRA_BROWSER_EVIDENCE")) is not False,
            capture_keep=_as_int(
                _env("LYRA_BROWSER_CAPTURE_KEEP"),
                default=cls.__dataclass_fields__["capture_keep"].default,
            ),
            download_keep=_as_int(
                _env("LYRA_BROWSER_DOWNLOAD_KEEP"),
                default=cls.__dataclass_fields__["download_keep"].default,
            ),
            download_max_bytes=_as_int(
                _env("LYRA_BROWSER_DOWNLOAD_MAX_BYTES"),
                default=cls.__dataclass_fields__["download_max_bytes"].default,
            ),
            download_timeout_s=_as_float(
                _env("LYRA_BROWSER_DOWNLOAD_TIMEOUT"),
                default=cls.__dataclass_fields__["download_timeout_s"].default,
            ),
        )

    @property
    def instances_dir(self) -> Path:
        """Where a server that finds the profile taken keeps its private one.

        A sibling of ``data_dir`` (``<data_dir>-instances/<pid>/profile``), not a
        child: the profile and everything beside it stay one tree to back up or
        wipe. The Hermes wrapper uses the same name when it steps aside first.
        """
        return self.data_dir.with_name(self.data_dir.name + "-instances")

    def browser_candidates(self) -> list[str | None]:
        """Ordered launch targets. ``None`` means Playwright's bundled Chromium.

        Default order reuses an already-installed browser (no ~150MB download),
        which is what an end user with only VEGA.app needs. An explicit channel
        override is tried first; the bundled fallback is appended only when allowed.
        """
        candidates: list[str | None] = [self.channel] if self.channel else ["chrome", "msedge"]
        if self.allow_bundled_fallback:
            candidates.append(None)
        return candidates

    def ensure_dirs(self) -> None:
        # Owner-only (private.py): what lands here came from the person's browser.
        private_dir(self.data_dir, close_existing=True)
        private_dir(self.profile_dir)
        private_dir(self.capture_dir)
