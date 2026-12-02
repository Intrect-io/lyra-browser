"""``--shared``: the owner-only channel, the keys, the capability pass-through, the CLI.

The real thing (stdio clients, a server, kill -9) is scripts/verify_shared_e2e.py.
"""

from __future__ import annotations

import os
import socket
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lyra_browser import shared
from lyra_browser.config import Config
from lyra_browser.shared import SharedUnavailable, answers, paths_for, runtime_dir


def _cfg(data_dir: Path) -> Config:
    cfg = Config(data_dir=data_dir)
    return cfg


def test_the_socket_dir_is_private_and_made_so(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    path = runtime_dir()
    assert path == tmp_path / "lyra-browser"
    assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_a_socket_dir_others_can_open_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    (tmp_path / "lyra-browser").mkdir(mode=0o755)
    os.chmod(tmp_path / "lyra-browser", 0o755)
    with pytest.raises(SharedUnavailable, match="only this user"):
        runtime_dir()


def test_without_a_runtime_dir_there_is_no_shared_server(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with pytest.raises(SharedUnavailable, match="XDG_RUNTIME_DIR"):
        runtime_dir()


def test_each_data_dir_has_its_own_server(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    one, two = paths_for(_cfg(tmp_path / "a")), paths_for(_cfg(tmp_path / "b"))
    assert one.sock != two.sock and one.life != two.life and one.lock != two.lock
    assert one.sock.name.startswith("shared-") and one.sock.suffix == ".sock"
    assert paths_for(_cfg(tmp_path / "a")) == one
    # Unix socket paths are short (108 bytes); this keeps well inside it.
    assert len(one.sock.name) < 32


def test_sockets_are_owner_only_and_a_stale_one_does_not_answer(tmp_path):
    path = tmp_path / "s.sock"
    listening = shared._bind(path)
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert answers(path)
    finally:
        listening.close()
    assert path.exists(), "a closed (killed) server leaves its socket file"
    assert not answers(path)
    shared._bind(path).close()  # binding again replaces the stale file


@pytest.mark.parametrize(
    ("declared", "lacking"),
    [
        ({"elicitation": object(), "sampling": object(), "roots": object()}, ()),
        ({"sampling": object(), "roots": object()}, ("elicitation_handler",)),
        ({}, ("elicitation_handler", "sampling_handler", "roots")),
    ],
)
async def test_upstream_declares_only_what_the_client_declared(
    tmp_path, monkeypatch, declared, lacking
):
    import fastmcp.server.dependencies as deps

    capabilities = SimpleNamespace(
        **{k: declared.get(k) for k in ("elicitation", "sampling", "roots")}
    )
    session = SimpleNamespace(client_params=SimpleNamespace(capabilities=capabilities))
    monkeypatch.setattr(deps, "get_context", lambda: SimpleNamespace(session=session))
    upstream = shared._Upstream(shared.Paths(tmp_path, *(tmp_path / n for n in "slko")))
    seen = []
    monkeypatch.setattr(
        upstream,
        "_template",
        lambda off: seen.append(off) or SimpleNamespace(new_stateful=lambda: "client"),
    )
    assert await upstream() == "client"
    assert seen == [lacking]


async def test_a_server_that_could_not_be_replaced_answers_with_the_reason(tmp_path, monkeypatch):
    import fastmcp.server.dependencies as deps

    monkeypatch.setattr(deps, "get_context", lambda: SimpleNamespace(session=None))
    upstream = shared._Upstream(shared.Paths(tmp_path, *(tmp_path / n for n in "slko")))
    upstream.broken = "no XDG_RUNTIME_DIR"
    with pytest.raises(SharedUnavailable, match="could not be restarted: no XDG_RUNTIME_DIR"):
        await upstream()


def test_the_launcher_says_why_and_serves_alone_without_a_runtime_dir(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert shared.run_launcher(_cfg(tmp_path), []) is False
    assert "--shared is not available" in capsys.readouterr().err


def test_the_server_is_started_with_the_sessions_own_flags():
    from lyra_browser.__main__ import _server_argv, build_parser

    args = build_parser().parse_args(["--shared", "--client", "claude-code", "--headless"])
    assert _server_argv(args) == ["--client", "claude-code", "--headless"]
    args = build_parser().parse_args(["--no-headless"])
    assert _server_argv(args) == ["--no-headless"]


@pytest.mark.parametrize(
    ("argv", "env", "launched"),
    [
        (["--shared"], "", True),
        ([], "1", True),
        ([], "true", True),
        ([], "", False),
        ([], "false", False),
        (["--shared", "--http"], "", False),  # --http serves HTTP as before
    ],
)
def test_shared_is_chosen_by_flag_or_env(monkeypatch, argv, env, launched):
    from lyra_browser import __main__ as cli

    calls = []
    monkeypatch.setattr(sys, "argv", ["lyra-browser", *argv])
    monkeypatch.setenv("LYRA_BROWSER_SHARED", env)
    monkeypatch.setattr(shared, "run_launcher", lambda cfg, argv: calls.append(argv) or True)

    class _Server:
        def run(self, **_kwargs):
            calls.append("alone")

    monkeypatch.setattr(cli, "build_server", lambda cfg: _Server())
    cli.main()
    assert (calls and calls[0] != "alone") is launched, calls


def test_a_launcher_that_cannot_share_falls_back_to_serving_alone(monkeypatch):
    from lyra_browser import __main__ as cli

    calls = []
    monkeypatch.setattr(sys, "argv", ["lyra-browser", "--shared"])
    monkeypatch.setattr(shared, "run_launcher", lambda cfg, argv: False)

    class _Server:
        def run(self, **_kwargs):
            calls.append("alone")

    monkeypatch.setattr(cli, "build_server", lambda cfg: _Server())
    cli.main()
    assert calls == ["alone"]


def test_unix_sockets_are_available_here():
    # The channel is a unix socket; a platform without them never reaches it.
    assert hasattr(socket, "AF_UNIX")
