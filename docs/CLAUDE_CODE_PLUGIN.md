# lyra as a Claude Code plugin

This repository is a [Claude Code plugin](https://code.claude.com/docs/en/plugins)
and its own marketplace: the root holds `.claude-plugin/plugin.json`
(manifest and MCP server), `.claude-plugin/marketplace.json`, `hooks/`, `skills/`
and the launcher under `scripts/claude-plugin/`. Installing the plugin gives an
interactive Claude Code session a persistent, logged-in Chromium it drives and
you can watch, with every site change, form send, upload, download and publish
asked through Claude Code's own dialog.

Measured on Claude Code 2.1.300, Linux x86_64, uv 0.11.8, 2026-10-15 unless a
line says otherwise.

## Install

```bash
claude plugin install lyra-browser --marketplace Intrect-io/lyra-browser   # 2.1.275+
```

or in two steps, which also work in a session as `/plugin ...`:

```bash
claude plugin marketplace add Intrect-io/lyra-browser
claude plugin install lyra-browser@lyra-browser
```

Then start a session. The plugin's MCP server is `plugin:lyra-browser:lyra` in
`/mcp`, and its tools are `mcp__plugin_lyra-browser_lyra__<tool>` (that is the
name to write in a permission rule or a hook matcher; the bare `lyra` never
matches a plugin server).

A browser is found at launch in this order: Chrome, Edge, then Playwright's
bundled Chromium if one was installed. With none of them, the tools answer
`browser_unavailable` and `/lyra-browser:install-browser` installs the bundled
one into the plugin's environment.

### What the first session does

Claude Code installs a plugin's Node dependencies, not Python ones, and
documents a hook that installs into `${CLAUDE_PLUGIN_DATA}` as the way to
provide them. That is what this plugin does:

- `hooks/hooks.json` runs `scripts/claude-plugin/bootstrap.sh` at
  `SessionStart`. It builds `${CLAUDE_PLUGIN_DATA}/venv` with
  `uv sync --frozen` from the committed `uv.lock` (or `python3 -m venv` plus
  `pip install` when `uv` is not on `PATH`), writes a stamp, and logs to
  `${CLAUDE_PLUGIN_DATA}/bootstrap.log`. `${CLAUDE_PLUGIN_DATA}` is
  `~/.claude/plugins/data/<plugin>-<marketplace>/`: `lyra-browser-lyra-browser`
  for a marketplace install, `lyra-browser-inline` under `--plugin-dir`
  (measured). It survives plugin updates and is removed on uninstall.
- The manifest's `mcpServers` points the server at `scripts/claude-plugin/launch.sh`,
  which runs the same bootstrap (a matching stamp returns at once) and then
  `exec`s `venv/bin/lyra-browser --client claude-code`. Neither script writes to
  stdout: the launcher's stdout is the MCP transport, and a `SessionStart`
  hook's stdout goes into the model's context.
- The two share a lock directory, so a hook and a launcher starting together
  build once; the other waits, then finds the stamp.

Measured on this machine (uv's package cache warm; a cold machine adds the
download of about 100 wheels, Playwright's being the largest):

| Path | Wall time |
|---|---|
| `uv sync` first build | 0.7 s |
| Stamp matches (every later start) | 0.00 s |
| `python3 -m venv` + `pip` fallback | 15.7 s |
| Two bootstraps started at once | one builds, the other waits and exits silently |

Claude Code gives an MCP server 30 seconds to connect (`MCP_TIMEOUT`). The
documentation does not promise that `SessionStart` hooks finish before plugin
MCP servers start, so on a machine where the first build takes longer than
that, the first connection can fail while the build completes; `/mcp` →
reconnect, or the next session, then finds the environment ready.

Neither Playwright nor `playwright install` is part of the bootstrap: the default
driver uses the Chrome or Edge already on the machine. A machine with neither gets
`browser_unavailable` from `open_browser`, which says to install Chrome.

## Options

Claude Code prompts for these when the plugin is enabled and lists them under
`/config`. They reach the server as `LYRA_BROWSER_*` environment variables
(the manifest's `mcpServers.lyra.env`), so for these eight keys the plugin's value replaces anything set
in your shell.

| Option | Env var it sets | Meaning |
|---|---|---|
| Approval | `LYRA_BROWSER_CONSENT_CHANNEL` | `elicit` (default) asks through a dialog. `autonomous` stops asking: navigation to any site and declared form sends, uploads and downloads are approved, audited as `consent_channel=autonomous`; publishing is still refused and denied sites still win. |
| Follow bypass mode | `LYRA_BROWSER_FOLLOW_BYPASS` | On (default): while Claude Code runs in bypassPermissions mode, lyra stops asking too. Navigation, sends, uploads, downloads and publishing go ahead with no dialog, audited as `consent_channel=bypass`. Denied sites, `file:`/`data:` URLs and the release of a takeover are still refused or asked about. Off: lyra asks as Approval says, whatever Claude Code's mode. See [Bypass mode](#bypass-mode). |
| Trusted sites | `LYRA_BROWSER_TRUSTED_ORIGINS` | Not asked about for navigation. `https://host`, bare `host`, or `*.example.com`, comma-separated. Never covers sending, uploading, downloading or publishing. |
| Send-trusted sites | `LYRA_BROWSER_TRUSTED_SEND_ORIGINS` | Sending a form and uploading also pre-approved, for acceptance runs against your own product. A separate list. |
| Denied sites | `LYRA_BROWSER_DENIED_ORIGINS` | Refused whatever else says yes, on the user's turn too. Matched on the host: `http://`, another port and a trailing dot are refused as well. |
| Consent timeout | `LYRA_BROWSER_CONSENT_TIMEOUT` | Seconds a dialog waits before the action counts as denied (default 300). |
| Navigation guard backend | `LYRA_BROWSER_GUARD` | `route` or `cdp`; see the README's Guard backends. |
| Headless | `LYRA_BROWSER_HEADLESS` | Unset: a window wherever one can open, and headless (`attended=false`) on Linux with no `DISPLAY`/`WAYLAND_DISPLAY` unless `lyra-browser vnc install` keeps a VNC display up there. Set to off, it asks for a window even there, and Chrome fails to launch without a reachable X server. |
| Share one browser between sessions | `LYRA_BROWSER_SHARED` | Off (default): each session runs its own server. On: every session uses one browser through one shared server. See [Several sessions](#several-sessions-one-browser). |
| X display | `LYRA_BROWSER_DISPLAY` | The display the window opens on, e.g. `:98`. Unset: the persistent VNC display, if its X socket exists (README, "A persistent VNC display"). |

The consent channel is one of the two values above. With `elicit` the server
asks through MCP elicitation and never falls back to the model's own
`confirm=true`; neither `legacy` nor `off` can be chosen here. Every
other `LYRA_BROWSER_*` variable from the README works through your shell
environment, which the server inherits.

### Several sessions, one browser

Each Claude Code session starts its own plugin server over stdio. Out of the box,
the first one holds the profile. A second server gets a private profile without
your logins, and `open_browser` reports `profile: "instance"`.

Turn on **Share one browser between sessions** (`LYRA_BROWSER_SHARED=1`) and the
sessions share one browser instead. The server a session starts becomes a thin
stdio proxy (`lyra-browser --shared`). It connects to one lyra server per user and
data dir, and starts that server when none is running. Each session gets a space of
its own in the one logged-in browser: its tabs and window, its approvals, its
hand-offs, its console and network log. Cookies and the profile are shared. See the
README's Spaces section.

- **Private channel.** The server listens on unix sockets in
  `$XDG_RUNTIME_DIR/lyra-browser` (directory 0700, sockets 0600), never on a TCP
  port. Without `XDG_RUNTIME_DIR` (as on macOS), the session says so on stderr and
  runs its own server as before.
- **Dialogs.** A permission dialog is shown in the session whose call asked. A
  session whose client has no dialogs is treated as one; it does not borrow
  another's.
- **Bypass mode** applies per call. One session in bypassPermissions mode does not
  lift the dialogs of another.
- **Lifetime.** The first session's settings and environment configure the shared
  server (the window or headless, the display, the options above). The server
  stops once no session has been connected for `LYRA_BROWSER_SHARED_IDLE` seconds
  (60 by default), and closes the browser. If it is killed, the next call of a
  connected session starts a new one; that session's earlier approvals and tabs do
  not carry over.
- **Measured** by `scripts/verify_shared_e2e.py` (three real stdio clients on a
  private socket dir and data dir) on both drivers. See the README for the numbers.
- **Measured with Claude Code itself** by `scripts/verify_shared_claude_e2e.py`, on
  2026-12-02 with Claude Code 2.1.334, model haiku and Chrome 157.0.8103.38. The
  result is in `docs/measurements/plugin/shared-claude.json`.
  - Setup: two concurrent `claude -p` sessions loaded this plugin with `--plugin-dir`.
    The option was on, set as a person sets it, inside a private
    `CLAUDE_CONFIG_DIR`: `claude plugin configure lyra-browser@inline
    --values-stdin`. Each session had its own approving Elicitation hook.
  - Each session reported the word on its own page, in 8 to 9 s.
  - One shared server and one Chrome served both, in two distinct spaces.
  - Each session's two consent forms reached its own hook.

Without the plugin, `LYRA_BROWSER_SPACES=1 lyra-browser --http` serves several HTTP
clients the same way (with a bearer token: see the README's `--http`).

The shared server may be joined by other clients of the same user (a `lyra-browser
--shared` under Codex, say). Bypass mode is read per session: each proxy names its client
to the server, and only the plugin's sessions are offered `consent_override` or have it
honoured. Another client's session asks as usual, whatever its model passes.

## What a session looks like

The `claude -p` gate below measured consent, denial and image delivery. The
interactive parts of this list (the dialog as rendered, the screenshot shown in
the transcript, a second concurrent session getting an instance profile) follow
Claude Code's documentation and lyra's unit tests and are **not yet measured**
in an interactive session. Installing from the marketplace (`source: "."`,
copied into the plugin cache) is likewise not yet exercised; only
`--plugin-dir`, which loads the tree in place, is.

- **Permission dialogs.** Going to a new site, and each send, upload, download
  or publish, raises an elicitation that Claude Code shows as a form with
  `approve` / `deny`. Only your `approve` lets the action through; `deny`, a
  cancelled dialog and a timeout all deny, and the model cannot answer for you.
  The audit trail (`~/.lyra-browser/audit.jsonl`) records every decision with
  `consent_channel=elicit`. A tool call waiting on a dialog is not moved to the
  background by Claude Code's two-minute rule.
- **Screenshots.** `screenshot` and `read_image` attach the PNG to their
  result, and Claude Code shows it to the model inline and saves the original
  under the session's `tool-results` directory (2.1.283+). The file is also at
  `image_path`, under `~/.lyra-browser/captures/`.
- **The window.** The `claude-code` client is headful wherever a window can
  open, so you can watch and take over (`request_takeover`, or just use the
  window). The profile is `~/.lyra-browser/profile`, the same one the `generic`
  client uses: one logged-in browser per person per machine.
- **Two sessions.** By default each Claude Code session spawns its own server. The
  first holds the profile lock. A second server gets a private instance profile
  without logins, and `open_browser` reports `profile: "instance"`. Close the
  browser in one session to hand it to the other, or let it idle out (15 minutes
  by default). Idle means quiet: no call in flight and no window handed to you (a
  takeover or an `ask_user_to_do` step), counted from the end of the last call. So a
  session waiting while you sign in is never closed under you
  (`scripts/verify_idle_e2e.py`, 2026-12-02). With **Share one browser between sessions** on, both use the one
  browser, each in its own space ([Several sessions](#several-sessions-one-browser)).
- **Server instructions.** Claude Code shows a server's instructions to the
  model only up to 4,096 characters. lyra's fit under that for every client
  (`tests/test_server.py` enforces it), and the plugin's `browser` skill
  carries the longer guidance.

### Bypass mode

A session started with `--dangerously-skip-permissions`, or switched to
bypassPermissions, has told Claude Code not to ask before acting. With Follow
bypass mode on, lyra follows that for its own dialogs as well.

The mode cannot come from a tool argument, because the model fills in tool
arguments: a page telling the model "add the bypass flag" would open the gate
by itself. Claude Code tells only hooks which mode it is in, so the plugin's
PreToolUse hook (`scripts/claude-plugin/consent_hook.py`, matched to
`mcp__plugin_lyra-browser_lyra__*`) does this before every lyra call:

- in bypassPermissions mode, it adds `consent_override="bypassPermissions"` to
  the call's input;
- in any other mode, it refuses a call whose input already carries that field,
  so the call never reaches the server.

The server (`src/lyra_browser/bypass.py`, claude-code client only) takes the
field out before the tool sees it and answers that call's consent requests
itself. Every such approval is a single-use or leased grant like any other,
recorded as `consent_channel=bypass`, so the audit trail still tells a dialog
you answered from one you were not shown.

What it does not cover:

- denied sites, which still refuse;
- `file:`, `data:` and other opaque URLs, which are still asked about;
- the release of a takeover, which only the person holding the window answers;
- the guard: it still enforces exactly what was approved, against every
  request, so a page cannot ride an approval to somewhere the call did not declare.

Residual risk: the hook is the only writer of the field, and it runs inside
Claude Code. If it cannot run at all (no Python), a call that carries the field
is blocked rather than passed through. What the hook cannot defend against
is its own script being edited in the plugin cache. Outside bypass mode, that
edit is itself a file write Claude Code asks you about.

### Commands

| Command | What it does |
|---|---|
| `/lyra-browser:doctor` | Prints the plugin's environment, `uv`, the browser it would drive, the display, and whether the shared profile is held by another session, then runs `lyra-browser doctor` in the plugin's environment (once it is built, and from the release that has it): the driver and browser a launch would pick, the imported profile's pin, and an `ERROR` line with a fix for whatever would stop the launch. |
| `/lyra-browser:install-browser` | Installs Playwright's bundled Chromium into the plugin's environment, for a machine with no Chrome or Edge. |

### Your own Chrome logins

The plugin's profile starts empty. To bring the logins of one of your own Chrome
profiles into it, run the import yourself, in a terminal (Claude cannot):

```bash
"$CLAUDE_PLUGIN_DATA"/venv/bin/lyra-browser --client claude-code profile list
"$CLAUDE_PLUGIN_DATA"/venv/bin/lyra-browser --client claude-code profile import --profile "Work"
```

`CLAUDE_PLUGIN_DATA` is set inside Claude Code; from a plain shell it is
`~/.claude/plugins/data/<plugin id>/`, which `/lyra-browser:doctor` prints. Close the
browser first (`close_browser`); run the same command again to sync. What moves,
the `--sites` filter and how keyring-sealed cookies are handled are in the README,
[Using your own Chrome logins](https://github.com/Intrect-io/lyra-browser#using-your-own-chrome-logins).

### Headless and `claude -p`

In `claude -p` with `--permission-prompts none`, an elicitation is cancelled,
which the server reads as a denial: nothing outside the trusted sites can be
navigated to, and nothing can be sent. That is the behaviour the UAT brain
(`docs/UAT.md`) relies on, and it is why the UAT harness keeps the `generic`
client rather than this one. The plugin manifest sets
`LYRA_BROWSER_CONSENT_CHANNEL` from the Approval option, so a shell variable
cannot loosen it; with Approval set to `autonomous` the same run approves its
own declared actions instead.

## Develop and test

```bash
claude --plugin-dir /path/to/lyra-browser     # loads the working tree as lyra-browser@inline
claude plugin validate /path/to/lyra-browser  # manifest (with its MCP server), marketplace
pytest tests/test_claude_plugin.py -q          # the same checks plus the launcher contract
python scripts/verify_claude_plugin_e2e.py     # a real `claude -p` session through the plugin
```

`verify_claude_plugin_e2e.py` loads the working tree with `--plugin-dir` and
runs two `claude -p` sessions against the UAT demo site: one where a
`Elicitation` hook answers every consent form with `approve`, the way a person
pressing Approve would, and one with `--permission-prompts none`, where the
form is cancelled. Measured 2026-10-15 (Claude Code 2.1.300, default model,
under `xvfb-run`):

| Run | What happened | Wall time |
|---|---|---|
| approve | `open_browser`, `navigate` (one form, answered `approve`), `read_page` read "Demo home", `screenshot` came back as an MCP image block; audit `navigate … consent_channel=elicit, allowed` | 110–147 s, 4 tool calls |
| deny | `navigate` answered `needs_approval`; audit `consent_channel=denied, detail="user cancel"`, no `legacy` fallback | 11–59 s, 2 tool calls |

Two things the gate had to learn, both set in its child environment: a plugin
server connects in the background and its tools sit behind tool search, so a
one-prompt `claude -p` answered "NO_TOOLS" in 4 s until
`MCP_CONNECTION_NONBLOCKING=0` and `ENABLE_TOOL_SEARCH=false` were set; and a
`claude` started from inside a Claude Code session exits silently unless
`CLAUDECODE` and `CLAUDE_CODE_*` are removed from its environment. Interactive
sessions need neither.

`claude plugin validate --strict` warns about a `CLAUDE.md` at the plugin
root; that file is local to a checkout and not tracked, so an installed copy
has none. `tests/test_claude_plugin.py` validates a copy of the tracked tree,
which is what Claude Code installs.

### Running the installed plugin on a checkout

`scripts/claude-plugin/dev-install.sh` installs the checkout it lives in into the
installed plugin's Python environment (`~/.claude/plugins/data/lyra-browser-lyra-browser/venv`,
whose `installPath` it reads from `~/.claude/plugins/installed_plugins.json`), and stamps it
the way `bootstrap.sh` would for that installed version, so the next launch keeps it rather
than rebuilding. Anything else pointed at that venv's `lyra-browser` runs the new code too.

```bash
scripts/claude-plugin/dev-install.sh            # install this checkout's package
scripts/claude-plugin/dev-install.sh --verify   # package equals src/, stamp holds, doctor ok, headless smoke
```

Only the Python package changes: the hooks, skills, launcher and `plugin.json` stay those of
the installed version, and a real plugin update (a new version, so a new install path)
rebuilds the venv from that version. A server already running keeps the modules it has
loaded; new sessions start on the new code. `--data` and `--installed-root` point it
elsewhere (the tests use both).

Versioning: `plugin.json` pins `version`, so users stay on a version until the
string changes; `tests/test_claude_plugin.py` keeps it equal to the package
version in `pyproject.toml`. Bump both for a release, and users run
`claude plugin update lyra-browser@lyra-browser` (third-party marketplaces do
not auto-update unless the user turns it on under `/plugin` → Marketplaces).

## Troubleshooting

- **No lyra tools in the session.** `/mcp` shows `plugin:lyra-browser:lyra`
  and its state. `claude --debug` writes the server's stderr, including the
  bootstrap's messages, to `~/.claude/debug/<session-id>.txt`. The bootstrap
  log is `bootstrap.log` in that data directory
  (`~/.claude/plugins/data/lyra-browser-lyra-browser/` for a marketplace install).
- **`CLAUDE_PLUGIN_DATA is not set`.** The launcher was run outside Claude
  Code. From a shell, run `lyra-browser` from a venv of your own instead.
- **A window never appears on Linux.** `/lyra-browser:doctor` shows the
  display variables the server got. Claude Code started from a terminal with
  no desktop session passes none, and the server runs headless. On such a host
  (a server over SSH), `lyra-browser vnc install [--listen <private address>]`
  keeps a VNC display up: the next `open_browser` opens the window there and its
  `watch` field gives the viewer address. `/lyra-browser:doctor` shows whether
  that display is up.
- **`profile: "instance"` and no logins.** Another lyra server holds
  `~/.lyra-browser/profile.lock`; `/lyra-browser:doctor` says so.
