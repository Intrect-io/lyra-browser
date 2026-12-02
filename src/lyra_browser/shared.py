"""One browser for several stdio sessions: ``lyra-browser --shared``.

Claude Code starts one MCP server per session, over stdio. Each used to launch its own
browser on the one profile, and the second got a private ``instance`` profile without
the person's logins. With ``--shared`` (``LYRA_BROWSER_SHARED=1`` for the plugin's
launcher) the process a client starts is only a thin stdio proxy. It connects to one
lyra server per user and data dir, with spaces on (see spaces.py), and starts that
server when none is running. Each session is then a space of its own in the one
logged-in browser.

The channel is owner-only. The server listens on unix sockets in
``$XDG_RUNTIME_DIR/lyra-browser`` (directory 0700, sockets 0600), never on a TCP port.
A port, even on loopback, would hand the person's logged-in browser to any local
process; stdio never did. Where that directory cannot be had (no ``XDG_RUNTIME_DIR``,
as on macOS, or a directory someone else owns), the launcher says so on stderr and
serves its session alone, as without ``--shared``.

Two sockets:

- ``shared-<key>.sock``: Streamable HTTP, the MCP traffic. ``<key>`` is a hash of the
  data dir, so servers for different data dirs never meet.
- ``shared-<key>.life``: a lifeline. Each proxy keeps one connection open for as long as
  it lives, and the kernel closes it however the proxy ends. The server counts them and
  exits once none has been open for ``LYRA_BROWSER_SHARED_IDLE`` seconds (default 60).
  An HTTP stream would not do: an idle session's stream can time out and reconnect, and
  the server must not read that gap as the session gone.

The proxy forwards each session's consent dialogs (MCP elicitation) to that session.
It declares to the server only the capabilities its own client declared. A client
without elicitation must not look like one that has it, and the other way round. Over-
declaring would send a consent request where nobody can answer it. Under-declaring
would put the session on the ``legacy`` channel, where the model's own ``confirm``
counts. Roots and sampling are passed through the same way.

Starting and stopping go through one lock (``shared-<key>.lock``, ``flock``). A
launcher that finds no server takes the lock, looks again, removes a stale socket (from
a server that was killed), starts the server and waits for it to answer. A server that
is idling out takes the same lock to unlink its sockets and stop its browser. So a
launcher never meets a server halfway gone, and two never start one each.

When a proxy's server goes away under it (killed, crashed), its lifeline ends. The
proxy starts a new server the same way and drops its old upstream session, so its next
call opens a new space in the new browser. A space's grants do not outlive the browser
they were given in.

The first session's flags and environment configure the server for everyone who joins
it: the client, headless or not, the display, the data dir.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import os
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config

SHARED_ENV = "LYRA_BROWSER_SHARED"
IDLE_ENV = "LYRA_BROWSER_SHARED_IDLE"
DEFAULT_IDLE_S = 60.0
# How long a launcher waits for the server it started to answer. Claude Code gives a
# server 30 s to start (MCP_TIMEOUT); the server itself opens no browser until asked.
START_BUDGET_S = 20.0
# Requests can wait on a person: a consent dialog waits up to consent_timeout_s (300 s by
# default). Nothing on the way may give up first, or the action would happen upstream
# while the session was told it failed.
READ_TIMEOUT_S = 3600.0
_URL = "http://localhost/mcp"


class SharedUnavailable(RuntimeError):
    """The shared server cannot be used here; the message says why."""


@dataclass(frozen=True)
class Paths:
    dir: Path
    sock: Path
    life: Path
    lock: Path
    log: Path


def runtime_dir() -> Path:
    """``$XDG_RUNTIME_DIR/lyra-browser``, made 0700 and checked to be ours alone."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base:
        raise SharedUnavailable(
            "XDG_RUNTIME_DIR is not set, so there is no private place for the socket"
        )
    path = Path(base) / "lyra-browser"
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise SharedUnavailable(f"{path} is not a directory only this user can open")
    return path


def paths_for(cfg: Config) -> Paths:
    directory = runtime_dir()
    key = hashlib.sha256(str(Path(cfg.data_dir).resolve()).encode()).hexdigest()[:12]
    stem = directory / f"shared-{key}"
    return Paths(
        dir=directory,
        sock=stem.with_suffix(".sock"),
        life=stem.with_suffix(".life"),
        lock=stem.with_suffix(".lock"),
        log=stem.with_suffix(".log"),
    )


@contextlib.contextmanager
def _locked(paths: Paths) -> Iterator[None]:
    fd = os.open(paths.lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def answers(path: Path) -> bool:
    """Whether a server is listening on ``path``. A stale socket file refuses."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(2.0)
    try:
        probe.connect(str(path))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def _bind(path: Path) -> socket.socket:
    """A listening unix socket only this user can connect to. Called under the lock."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        sock.bind(str(path))
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    sock.listen(64)
    return sock


# --- the server -----------------------------------------------------------------------


def serve(cfg: Config, idle_s: float | None = None) -> None:
    """Run the shared server until no proxy has held a lifeline for ``idle_s``."""
    if idle_s is None:
        idle_s = _idle_from_env()
    asyncio.run(_serve(cfg, paths_for(cfg), idle_s))


def _idle_from_env() -> float:
    try:
        return max(0.5, float(os.environ.get(IDLE_ENV) or DEFAULT_IDLE_S))
    except ValueError:
        return DEFAULT_IDLE_S


async def _serve(cfg: Config, paths: Paths, idle_s: float) -> None:
    from .server import build_server_with_context

    cfg.spaces = True
    cfg.__post_init__()  # spaces take the cdp guard
    mcp, ctx = build_server_with_context(cfg, shared=True)
    held = 0
    quiet_since = time.monotonic()

    async def lifeline(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal held, quiet_since
        held += 1
        try:
            while await reader.read(256):
                pass
        except OSError:
            pass
        finally:
            held -= 1
            if held == 0:
                quiet_since = time.monotonic()
            writer.close()

    http_sock = _bind(paths.sock)
    life_server = await asyncio.start_unix_server(lifeline, sock=_bind(paths.life))
    serving = asyncio.create_task(
        mcp.run_http_async(
            transport="http",
            sockets=[http_sock],
            show_banner=False,
            log_level="warning",
        )
    )
    print(f"lyra-browser shared server: pid {os.getpid()}, {paths.sock}", file=sys.stderr)
    try:
        while not serving.done():
            await asyncio.sleep(0.25)
            if held == 0 and time.monotonic() - quiet_since > idle_s:
                break
    finally:
        # Under the lock, so a launcher never finds this server half gone: it either
        # still answers, or its sockets and its browser are gone.
        with _locked(paths):
            life_server.close()
            for path in (paths.sock, paths.life):
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
            with contextlib.suppress(Exception):
                await ctx.session.stop()
        serving.cancel()
        with contextlib.suppress(BaseException):
            await serving
    print("lyra-browser shared server: no session left, exiting", file=sys.stderr)


# --- the launcher ---------------------------------------------------------------------


def ensure_server(paths: Paths, server_argv: list[str]) -> None:
    """Make sure a shared server answers on ``paths.sock``; start one if not."""
    if answers(paths.sock):
        return
    with _locked(paths):
        if answers(paths.sock):
            return
        for path in (paths.sock, paths.life):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        log_fd = os.open(paths.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            # Its own stdio: this process's stdout is the MCP transport. A new session,
            # so it outlives the launcher that started it.
            process = subprocess.Popen(  # noqa: S603 — our own interpreter and module
                [sys.executable, "-m", "lyra_browser", *server_argv, "--shared-server"],
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
                start_new_session=True,
                env={**os.environ, "LYRA_BROWSER_SPACES": "1"},
            )
        finally:
            os.close(log_fd)
        deadline = time.monotonic() + START_BUDGET_S
        while time.monotonic() < deadline:
            if answers(paths.sock) and answers(paths.life):
                return
            if process.poll() is not None:
                break
            time.sleep(0.05)
        raise SharedUnavailable(
            f"the shared server did not start (exit {process.poll()}); see {paths.log}"
        )


# The header a proxy names its client in. The shared server serves every client of this
# user and data dir at once, so what is true of one (the Claude Code plugin's hook writes
# ``consent_override``) must be read per session, not from the server's own flags.
CLIENT_HEADER = "x-lyra-client"


def _transport(paths: Paths, client: str = "") -> Any:
    import httpx
    from fastmcp.client.transports import StreamableHttpTransport

    def client_factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["timeout"] = httpx.Timeout(READ_TIMEOUT_S, connect=10.0)
        return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(paths.sock)), **kwargs)

    return StreamableHttpTransport(
        _URL,
        headers={CLIENT_HEADER: client or "generic"},
        httpx_client_factory=client_factory,
        sse_read_timeout=READ_TIMEOUT_S,
    )


class _Upstream:
    """The proxy's client factory: one server session per stdio session, declaring
    exactly what that session's client declared (module docstring)."""

    _CAPABILITIES = (
        ("elicitation", "elicitation_handler"),
        ("sampling", "sampling_handler"),
        ("roots", "roots"),
    )

    def __init__(self, paths: Paths, client: str = "") -> None:
        self._paths = paths
        self._client = client
        self._templates: dict[tuple[str, ...], Any] = {}
        # Cleared while the server is being replaced (``_run_proxy``'s watcher): a call
        # that comes meanwhile waits for the new one instead of meeting a missing socket.
        self.ready = asyncio.Event()
        self.ready.set()
        # Why the server could not be replaced, while that is so.
        self.broken = ""

    def _template(self, lacking: tuple[str, ...]) -> Any:
        from fastmcp.server.providers.proxy import StatefulProxyClient

        template = self._templates.get(lacking)
        if template is None:
            off = {handler: None for handler in lacking}
            template = StatefulProxyClient(
                _transport(self._paths, self._client), timeout=READ_TIMEOUT_S, **off
            )
            self._templates[lacking] = template
        return template

    async def __call__(self) -> Any:
        from fastmcp.server.dependencies import get_context

        session = get_context().session
        await self.ready.wait()
        if self.broken:
            raise SharedUnavailable(
                f"the shared server is gone and could not be restarted: {self.broken}"
            )
        params = getattr(session, "client_params", None)
        declared = getattr(params, "capabilities", None)
        lacking = tuple(
            handler
            for capability, handler in self._CAPABILITIES
            if getattr(declared, capability, None) is None
        )
        return self._template(lacking).new_stateful()

    async def forget(self) -> None:
        """Drop every upstream session: their server is gone."""
        for template in self._templates.values():
            with contextlib.suppress(Exception):
                await template.clear()


def _hold_lifeline(paths: Paths) -> socket.socket:
    life = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    life.connect(str(paths.life))
    life.setblocking(False)
    return life


async def _instructions(paths: Paths, client: str = "") -> str:
    from fastmcp import Client

    async with Client(_transport(paths, client), timeout=30) as probe:
        result = probe.initialize_result
        return (result.instructions if result is not None else "") or ""


async def _run_proxy(paths: Paths, server_argv: list[str], client: str = "") -> None:
    from fastmcp.server.providers.proxy import FastMCPProxy

    upstream = _Upstream(paths, client)
    life = _hold_lifeline(paths)
    proxy = FastMCPProxy(
        client_factory=upstream,
        name="lyra-browser",
        instructions=await _instructions(paths, client),
    )

    async def watch() -> None:
        nonlocal life
        loop = asyncio.get_running_loop()
        while True:
            try:
                data = await loop.sock_recv(life, 1)
            except OSError:
                data = b""
            if data:
                continue
            life.close()
            # The server went away under this session: start (or find) a new one. Calls
            # meanwhile wait; the old upstream sessions, of a browser that is gone, go.
            upstream.ready.clear()
            print("lyra-browser: the shared server went away; starting a new one", file=sys.stderr)
            await upstream.forget()
            while True:
                try:
                    await asyncio.to_thread(ensure_server, paths, server_argv)
                    life = _hold_lifeline(paths)
                except (SharedUnavailable, OSError) as exc:
                    # Calls get this reason instead of hanging; keep trying.
                    upstream.broken = str(exc) or type(exc).__name__
                    upstream.ready.set()
                    await asyncio.sleep(5)
                    upstream.ready.clear()
                    continue
                upstream.broken = ""
                upstream.ready.set()
                break

    watcher = asyncio.create_task(watch())
    try:
        await proxy.run_stdio_async(show_banner=False)
    finally:
        watcher.cancel()
        with contextlib.suppress(BaseException):
            await watcher
        life.close()


def run_launcher(cfg: Config, server_argv: list[str]) -> bool:
    """Proxy this stdio session to the shared server. False: shared is not available
    here (the reason is on stderr), and the caller serves the session alone."""
    try:
        paths = paths_for(cfg)
        ensure_server(paths, server_argv)
    except SharedUnavailable as exc:
        print(
            f"lyra-browser: --shared is not available: {exc}; serving this session alone",
            file=sys.stderr,
        )
        return False
    asyncio.run(_run_proxy(paths, server_argv, cfg.client))
    return True
