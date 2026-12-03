"""CLI entry point: ``lyra-browser`` launches the MCP server over stdio.

VEGA (mcp.json) and Hermes (config.yaml ``mcp_servers``) spawn this as a stdio
MCP server. Pass ``--http`` to instead serve over Streamable HTTP for
remote/dev use. ``lyra-browser profile ...`` imports the logins of the person's own
browser profile instead of serving (see profile_cli.py), ``lyra-browser doctor``
reports what a launch would use and what would stop it (see doctor.py), and
``lyra-browser vnc ...`` keeps a VNC display up for a host with no screen (see vnc_cli.py).
``--shared`` (or ``LYRA_BROWSER_SHARED=1``) makes this process a stdio proxy to one
per-user server that every session shares, in a space of its own (see shared.py).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import CLIENTS, Config
from .server import build_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lyra-browser", description=__doc__)
    parser.add_argument("--http", action="store_true", help="Serve over HTTP instead of stdio.")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP host (with --http).")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (with --http).")
    parser.add_argument(
        "--no-auth",
        action="store_true",
        help=(
            "With --http on a loopback host only: serve without the bearer token. Any "
            "local process (any user) can then drive the browser. Otherwise the token is "
            "LYRA_BROWSER_HTTP_TOKEN, or one generated and printed to stderr."
        ),
    )
    parser.add_argument(
        "--headless",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Run without a visible window. Nobody can watch or take over, so the "
            "collaboration tools refuse with 'unattended'. Omit to follow "
            "LYRA_BROWSER_HEADLESS, else the client's default (headless for "
            "hermes, and on Linux with no display)."
        ),
    )
    parser.add_argument(
        "--client",
        choices=sorted(CLIENTS),
        default=None,
        help=(
            "The agent harness spawning this server. Picks where the profile and "
            "captures live and whether a window is expected. Omit to follow "
            "LYRA_BROWSER_CLIENT, else detect (VEGA_DATA_DIR -> vega, "
            "HERMES_HOME -> hermes)."
        ),
    )
    parser.add_argument(
        "--shared",
        action="store_true",
        default=None,
        help=(
            "Share one browser with every other session of this user and data dir: "
            "proxy this stdio session to a per-user server (spaces on), starting it if "
            "none runs. Omit to follow LYRA_BROWSER_SHARED. See shared.py."
        ),
    )
    # Internal: the per-user server --shared starts. Not for people.
    parser.add_argument("--shared-server", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--uat-run",
        type=Path,
        default=None,
        metavar="RUN_JSON",
        help=(
            "Serve one UAT persona run over stdio: the run.json that `lyra-uat run` "
            "wrote. Configuration comes from that file, not from the environment or "
            "the other flags. Used by harness brains (Claude Code, Codex)."
        ),
    )
    return parser


def config_from_args(args: argparse.Namespace) -> Config:
    """Build the runtime config: environment first, explicit flags on top.

    A flag beats the environment so a developer can force either mode without
    editing the VEGA install's mcp.json env block.
    """
    cfg = Config.from_env(client=args.client)
    if args.headless is not None:
        cfg.headless = args.headless
    return cfg


def _env_on(name: str) -> bool:
    import os

    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _server_argv(args: argparse.Namespace) -> list[str]:
    """The flags the shared server is started with: this session's own."""
    argv: list[str] = []
    if args.client:
        argv += ["--client", args.client]
    if args.headless is not None:
        argv.append("--headless" if args.headless else "--no-headless")
    return argv


def main() -> None:
    argv = sys.argv[1:]
    # The Claude Code plugin's launcher puts `--client claude-code` before whatever
    # it is given, so `profile` may come second.
    lead = argv[:2] if argv[:1] == ["--client"] else []
    if argv[len(lead) : len(lead) + 1] == ["profile"]:
        from .profile_cli import main as profile_main

        raise SystemExit(profile_main([*argv[len(lead) + 1 :], *lead]))
    if argv[len(lead) : len(lead) + 1] == ["doctor"]:
        from .doctor import main as doctor_main

        raise SystemExit(doctor_main([*argv[len(lead) + 1 :], *lead]))
    if argv[len(lead) : len(lead) + 1] == ["vnc"]:
        from .vnc_cli import main as vnc_main

        raise SystemExit(vnc_main([*lead, *argv[len(lead) + 1 :]]))
    args = build_parser().parse_args()
    if args.uat_run is not None:
        from .uat.server import serve_stdio

        serve_stdio(args.uat_run)
        return
    if args.shared_server:
        from .shared import serve

        serve(config_from_args(args))
        return
    shared = args.shared if args.shared is not None else _env_on("LYRA_BROWSER_SHARED")
    if shared and not args.http:
        from .shared import run_launcher

        if run_launcher(config_from_args(args), _server_argv(args)):
            return
    if args.http:
        auth = _http_auth(args)
    mcp = build_server(config_from_args(args))
    if args.http:
        mcp.run(transport="http", host=args.host, port=args.port, middleware=auth)
    else:
        mcp.run()


def _http_auth(args: argparse.Namespace) -> list:
    """The middleware ``--http`` serves behind: a bearer token, unless ``--no-auth`` on
    loopback. Exits with a message for ``--no-auth`` on any other address."""
    import os

    from starlette.middleware import Middleware

    from .http_auth import TOKEN_ENV, BearerAuth, is_loopback, resolve_token

    if args.no_auth:
        if not is_loopback(args.host):
            raise SystemExit(
                f"lyra-browser: --no-auth serves only a loopback host, not {args.host!r}: "
                f"anyone who reaches it would drive this browser. Set {TOKEN_ENV} instead."
            )
        print(
            "lyra-browser: --http without auth: any local process can drive this browser.",
            file=sys.stderr,
        )
        return []
    try:
        token, generated = resolve_token(dict(os.environ))
    except ValueError as exc:
        raise SystemExit(f"lyra-browser: {exc}") from exc
    if generated:
        print(
            f"lyra-browser: HTTP requires 'Authorization: Bearer {token}' "
            f"(generated now; set {TOKEN_ENV} to choose it)",
            file=sys.stderr,
        )
    return [Middleware(BearerAuth, token=token)]


if __name__ == "__main__":
    main()
