"""Transport defects found by the pre-1.0 audit (2026-12-02), each pinned here.

A17: ``vnc install`` ran x11vnc with ``-listen 127.0.0.1`` only, which covers IPv4: a
     build with IPv6 on by default also listened on ``[::]``, every IPv6 interface.
A18: a shared server started by the Claude Code plugin honoured ``consent_override``
     from any client that joined it, though only the plugin's hook writes that field.
A19: ``lyra-browser --http`` served the logged-in browser with no authentication.
A20: the persistent Xvfb ran with no ``-auth``, so any local process could use the
     display without the VNC password; lyra also trusted an X socket of another user.

Real-process halves: scripts/verify_vnc_e2e.py (A17, A20) and
scripts/verify_shared_e2e.py (A18).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP

from lyra_browser import config as config_mod
from lyra_browser import vnc_cli
from lyra_browser.bypass import BYPASS_MODE, OVERRIDE_ARG, BypassMiddleware, bypass_active
from lyra_browser.config import Config, display_alive

# -- A17 ---------------------------------------------------------------------------


def test_a17_an_ipv4_listen_address_is_not_also_every_ipv6_interface(tmp_path):
    settings = vnc_cli.Settings(listen="127.0.0.1")
    cmd = vnc_cli.x11vnc_command("x11vnc", settings, tmp_path / "passwd")

    assert "-noipv6" in cmd and "-listen6" not in cmd
    assert cmd[cmd.index("-listen") + 1] == "127.0.0.1"
    units = vnc_cli.render_units("Xvfb", "x11vnc", settings, tmp_path / "passwd")
    assert "-noipv6" in units[vnc_cli.X11VNC_UNIT]


def test_a17_an_ipv6_listen_address_is_bound_as_asked_and_ipv4_is_off(tmp_path):
    cmd = vnc_cli.x11vnc_command("x11vnc", vnc_cli.Settings(listen="::1"), tmp_path / "p")

    assert cmd[cmd.index("-listen6") + 1] == "::1" and "-noipv4" in cmd
    assert "-listen" not in cmd


# -- A18 ---------------------------------------------------------------------------


def _bypass_server(per_session: bool) -> FastMCP:
    mcp = FastMCP("t")

    @mcp.tool
    async def probe() -> dict:
        return {"bypass": bypass_active()}

    mcp.add_middleware(BypassMiddleware(enabled=True, per_session=per_session))
    return mcp


@pytest.fixture
def proxy_says(monkeypatch):
    def _set(client: str | None) -> None:
        headers = {} if client is None else {"x-lyra-client": client}
        monkeypatch.setattr(
            "fastmcp.server.dependencies.get_http_headers", lambda include_all=False: headers
        )

    return _set


async def _probe(mcp: FastMCP) -> tuple[bool, bool]:
    async with Client(mcp) as client:
        listed = await client.list_tools()
        declared = OVERRIDE_ARG in (listed[0].inputSchema.get("properties") or {})
        result = await client.call_tool("probe", {OVERRIDE_ARG: BYPASS_MODE})
        return declared, result.data["bypass"]


async def test_a18_another_client_on_a_shared_server_cannot_forge_the_override(proxy_says):
    mcp = _bypass_server(per_session=True)

    for client in ("generic", None):
        proxy_says(client)
        declared, bypassed = await _probe(mcp)
        assert not bypassed, f"{client}: the field is not honoured"
        assert not declared, f"{client}: and not even offered"


async def test_a18_the_plugins_session_on_a_shared_server_keeps_bypass(proxy_says):
    proxy_says("claude-code")
    declared, bypassed = await _probe(_bypass_server(per_session=True))

    assert declared and bypassed


def test_a18_each_proxy_names_its_client_to_the_shared_server(tmp_path):
    from lyra_browser.shared import CLIENT_HEADER, Paths, _transport

    paths = Paths(
        dir=tmp_path,
        sock=tmp_path / "s.sock",
        life=tmp_path / "l.sock",
        lock=tmp_path / "lock",
        log=tmp_path / "log",
    )
    assert _transport(paths, "claude-code").headers[CLIENT_HEADER] == "claude-code"
    assert _transport(paths, "").headers[CLIENT_HEADER] == "generic"


# -- A19 ---------------------------------------------------------------------------


async def _app(scope, receive, send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def test_a19_http_without_the_bearer_token_is_refused():
    from lyra_browser.http_auth import BearerAuth

    guarded = BearerAuth(_app, token="t0ken-" + "x" * 20)
    transport = httpx.ASGITransport(app=guarded)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        assert (await http.post("/mcp", json={})).status_code == 401
        wrong = await http.post("/mcp", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401 and "Bearer" in wrong.headers["www-authenticate"]
        right = await http.post("/mcp", headers={"Authorization": "Bearer t0ken-" + "x" * 20})
        assert right.status_code == 200
        assert (await http.get("/healthz")).status_code == 200, "the platform's ping stays open"


def _args(**kw) -> argparse.Namespace:
    return argparse.Namespace(**{"host": "127.0.0.1", "no_auth": False, **kw})


def test_a19_the_token_is_generated_and_shown_or_taken_from_the_env(monkeypatch, capsys):
    from lyra_browser.__main__ import _http_auth

    monkeypatch.delenv("LYRA_BROWSER_HTTP_TOKEN", raising=False)
    generated = _http_auth(_args())
    assert len(generated) == 1
    assert "Authorization: Bearer " in capsys.readouterr().err

    monkeypatch.setenv("LYRA_BROWSER_HTTP_TOKEN", "operator-chosen-token-123")
    chosen = _http_auth(_args(host="0.0.0.0"))
    assert chosen[0].kwargs["token"] == "operator-chosen-token-123"
    assert "operator-chosen" not in capsys.readouterr().err, "a chosen token is not echoed"


def test_a19_no_auth_is_for_loopback_only(monkeypatch):
    from lyra_browser.__main__ import _http_auth

    assert _http_auth(_args(no_auth=True)) == []
    assert _http_auth(_args(no_auth=True, host="::1")) == []
    for host in ("0.0.0.0", "::", "192.168.1.5"):
        with pytest.raises(SystemExit):
            _http_auth(_args(no_auth=True, host=host))


def test_a19_a_short_token_is_refused(monkeypatch):
    from lyra_browser.__main__ import _http_auth

    monkeypatch.setenv("LYRA_BROWSER_HTTP_TOKEN", "short")
    with pytest.raises(SystemExit):
        _http_auth(_args())


def test_a19_the_cloudflare_worker_passes_its_token_on():
    worker = (
        Path(__file__).resolve().parents[1] / "deploy" / "cloudflare" / "src" / "index.ts"
    ).read_text()
    assert "LYRA_BROWSER_HTTP_TOKEN = env.LYRA_MCP_TOKEN" in worker
    assert 'headers.delete("Authorization")' not in worker


# -- A20 ---------------------------------------------------------------------------


def _read_xauth(path: Path) -> list[bytes]:
    raw = path.read_bytes()
    family, rest = int.from_bytes(raw[:2], "big"), raw[2:]
    fields = []
    while rest:
        n = int.from_bytes(rest[:2], "big")
        fields.append(rest[2 : 2 + n])
        rest = rest[2 + n :]
    return [family.to_bytes(2, "big"), *fields]


def test_a20_the_display_requires_a_cookie_lyra_holds(tmp_path):
    cookie = tmp_path / "Xauthority"
    vnc_cli.write_xauthority(cookie, ":98")

    family, address, number, protocol, data = _read_xauth(cookie)
    assert family == b"\xff\xff" and address == b"" and number == b"98"
    assert protocol == b"MIT-MAGIC-COOKIE-1" and len(data) == 16
    assert (cookie.stat().st_mode & 0o777) == 0o600
    xvfb = vnc_cli.xvfb_command("Xvfb", vnc_cli.Settings(), cookie)
    assert xvfb[xvfb.index("-auth") + 1] == str(cookie)
    x11vnc = vnc_cli.x11vnc_command("x11vnc", vnc_cli.Settings(), tmp_path / "p", cookie)
    assert x11vnc[x11vnc.index("-auth") + 1] == str(cookie)


def test_a20_chrome_gets_the_cookie_of_the_persistent_display(tmp_path):
    from lyra_browser.session import launch_kwargs

    cfg = Config(headless=False)
    cfg.data_dir = tmp_path
    cfg.display = ":98"
    cfg.vnc = {"display": ":98", "xauthority": str(tmp_path / "Xauthority")}
    cfg.__post_init__()
    cfg.headless = False

    env = launch_kwargs(cfg, "chrome")["env"]

    assert env["DISPLAY"] == ":98" and env["XAUTHORITY"] == str(tmp_path / "Xauthority")


def test_a20_an_x_socket_of_another_user_is_not_lyras_display(tmp_path, monkeypatch):
    sockets = tmp_path / "x11"
    sockets.mkdir()
    (sockets / "X98").touch()
    monkeypatch.setattr(config_mod, "X11_SOCKET_DIR", sockets)

    assert display_alive(":98", own=True)
    me = (sockets / "X98").stat().st_uid
    monkeypatch.setattr("os.getuid", lambda: me + 1)
    assert not display_alive(":98", own=True), "squatted by someone else"
    assert display_alive(":98"), "an explicit display is still judged by its socket alone"


def test_a20_install_writes_the_cookie_and_records_it(tmp_path):
    calls = []

    def run(cmd):
        calls.append(cmd)
        import subprocess

        return subprocess.CompletedProcess(cmd, 0, "", "")

    host = vnc_cli.Host(
        vnc_dir=tmp_path / "vnc",
        unit_dir=tmp_path / "units",
        run=run,
        which=lambda name: f"/usr/bin/{name}",
        platform="linux",
    )
    args = argparse.Namespace(
        display=":98", port=5902, listen="127.0.0.1", screen="1920x1080x24", wait=0.0
    )
    vnc_cli.cmd_install(args, host)

    sidecar = json.loads(host.sidecar_file.read_text())
    assert sidecar["xauthority"] == str(host.xauth_file) and host.xauth_file.exists()
    unit = (host.unit_dir / vnc_cli.XVFB_UNIT).read_text()
    assert f"-auth {host.xauth_file}" in unit


def test_a20_x11vnc_starts_only_on_this_users_x_socket(tmp_path):
    """Another user's X server on the same number (started while lyra's was down) must
    never be handed the cookie: x11vnc waits for a socket this user owns (``-O``)."""
    units = vnc_cli.render_units(
        "Xvfb", "x11vnc", vnc_cli.Settings(), tmp_path / "p", tmp_path / "Xauthority"
    )
    assert "[ ! -O /tmp/.X11-unix/X98 ]" in units[vnc_cli.X11VNC_UNIT]
