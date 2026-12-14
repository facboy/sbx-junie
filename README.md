# sbx-junie

My fork(ish) of https://github.com/docker/sbx-kits-contrib/tree/main/junie using **Sandbox Kit v3** (`schemaVersion: "3"`).

Uses your host `junie` or Google Antigravity (`agy`) install without baking agent CLIs into the base image, shares host `uv`/`pnpm`/`fnm`/Playwright caches via overlays, and bridges open JetBrains IDEs (including their built-in MCP server) into the sandbox.

The repository is split into four v3 kits:

- [`kit/`](kit/README.md) (`kind: workload`) — the shared Playwright-enabled base workload built from [`kit/kit.dockerfile`](kit/kit.dockerfile) on top of `docker/sandbox-templates:shell-docker`, carrying browser system libraries, `fonts-dejavu-core`, an in-sandbox Docker engine (`dockerd@1`), and `/usr/local/bin/sbx-entrypoint`.
- [`common-mixin/`](common-mixin/README.md) (`kind: mixin`) — stages the shared helper scripts (`agent-init.sh`, `jb-ide-relay.sh`, `jb-ide-relay-endpoint.py`) under `/usr/local/share/agent-sbx/`.
- [`junie-mixin/`](junie-mixin/README.md) (`kind: mixin`) — overlays `JUNIE_SKIP_UPDATE_CHECK=1`, Junie credentials/network policy, IDE relay hooks, and the Junie PTY input-sequence filter onto `kit/` (with `common-mixin/`) or any other v3 base workload.
- [`antigravity-mixin/`](antigravity-mixin/README.md) (`kind: mixin`) — overlays `AGY_CLI_DISABLE_AUTO_UPDATE=1`, `BROWSER=xdg-open`, Google/Antigravity credentials/network policy, Gemini/MCP gateway hooks, and the IDE MCP relay onto `kit/` (with `common-mixin/`) or any other v3 base workload.

## Prerequisites

- `junie` on the host at `~/.local/bin/junie` and/or Antigravity `agy` at `~/.local/bin/agy` — the sandbox runs those host binaries rather than installing or updating its own.
- `sbx`, and `bindfs` for the read-only views of `~/.junie` and `~/.gemini`.
- `python3` for both relay halves and Antigravity's config hooks; the daemon reads its config with the stdlib `tomllib`, so 3.11 is its floor.
- An API key (`JUNIE_API_KEY`, `GEMINI_API_KEY`, or another BYOK provider key declared in [`junie-mixin/junie-mixin.yaml`](junie-mixin/junie-mixin.yaml)), or `sbx` proxy-managed Google OAuth for Antigravity (`~/.gemini/antigravity-cli/antigravity-oauth-token-unified`).

## Setup

Run once, from this directory:

```console
./setup-agent-sbx.sh
```

It exposes `~/.junie` as a read-only bindfs view under
`${XDG_CONFIG_HOME:-~/.config}/agent-sbx/junie_ro/_junie` and, when `~/.gemini` exists on the host,
exposes `~/.gemini` as a read-only bindfs view under
`${XDG_CONFIG_HOME:-~/.config}/agent-sbx/gemini_ro/_gemini`. Re-running it is a no-op. A host without
`bindfs` stops here with a message naming it, before anything is created; `agent-sbx.sh` refuses
an empty view, so an unfinished setup is reported rather than mounted.

It also turns SSH agent forwarding off. The setting is daemon-level, so a kit cannot refuse it:
the runtime forwards your agent into every sandbox it starts, and the v2 spec has no `sshAgent`
field. An agent that signs is your identity wherever your keys are trusted, so anything the
sandbox runs inherits a push — a dependency's `postinstall`, a test harness, a command a prompt
talked the agent into. Junie needs no SSH here, since its credentials reach the providers over
HTTPS through the proxy. The step runs only while `sbx` reports the setting on, and restarts the
daemon, since a sandbox that already exists keeps the agent it was started with. It prints the
`sbx settings set ssh.agentForwardingEnabled true` that turns the setting back on for every
sandbox the daemon serves; `AGENT_SBX_KEEP_SSH_AGENT=1` skips the step.

It also turns clipboard text copy on, so a copy made in a sandbox reaches your clipboard. A sandbox
has no X or Wayland server, so the runtime supplies `wl-copy`, `xclip` and `xsel` as shims that
post the text to the host bridge: a distro package of any of them would find no display, and
`/usr/local/bin` comes first on `PATH`, so the shim is the one that runs. The host gates the
write, and with `clipboard.textCopy` off the bridge answers `403` and Junie reports that the copy
failed, hinting at those packages even though the tool it ran is present. The step runs only while
`sbx` reports the setting off, and prints `sbx settings set clipboard.textCopy false`;
`AGENT_SBX_NO_CLIPBOARD=1` skips it. Reads are not gated, so a sandbox pastes from your clipboard
already.

`agent-sbx.sh` sets up each project's Junie home at the start of every run — the three read-only
links and this project's host sessions — without prompting, so it works unattended and a session
recorded after the first run is picked up by the next. Only the sessions `~/.junie/sessions/index.jsonl`
maps to this project are linked: the view holds every project's transcripts, so linking all of them
would put another project's history in this sandbox.

## Building the base image

```console
./build-image.sh
```

It builds [`kit/kit.yaml`](kit/kit.yaml) (and its companion [`kit/kit.dockerfile`](kit/kit.dockerfile))
via `docker buildx build` into `ghcr.io/facboy/agent-sbx:latest`. `IMAGE=me/junie-sbx:test` tags
it otherwise, and any argument reaches `docker buildx build` — `./build-image.sh --no-cache` after a
base bump, or `--build-arg PLAYWRIGHT_VERSION=<release>` to move the pinned release.

`agent-sbx.sh` defaults `--base-kit` to `ghcr.io/facboy/agent-sbx:latest` while keeping the local
mixins (`./common-mixin` plus `./junie-mixin` or `./antigravity-mixin`); pass `--base-kit ./kit` to build the base
workload locally from source. GitHub Actions rebuilds and pushes `ghcr.io/facboy/agent-sbx:latest`
on `kit/` pushes and on daily checks when `docker/sandbox-templates:shell-docker` or `apt` packages
update, and opens a PR when a new Playwright release is published to npm.

Local `sbx run ./kit --kit ./common-mixin --kit ./junie-mixin` builds source-form v3 kits on demand when pointed at
directories, so updating `junie` or `agy` on the host never requires rebuilding the base image.

## Run

With the project the sandbox should hold as the current directory:

```console
cd ~/git/some-project
~/git/sbx-junie/agent-sbx.sh                # Junie (default)
~/git/sbx-junie/agent-sbx.sh --agent agy    # Google Antigravity
```

Options and environment overrides:

- `--agent <junie|antigravity|agy>` (or `AGENT_SBX_AGENT`) — selects which agent mixin to compose
  (`junie-mixin` or `antigravity-mixin`) and sets `SBX_AGENT` for the entrypoint dispatcher.
- `--base-kit <kit>` (or `AGENT_SBX_BASE_KIT`) — composes the chosen mixin onto any v3 base workload
  instead of `ghcr.io/facboy/agent-sbx:latest` (for example `./kit` or `docker/sbx-kit-shell:1.0.4`).
- `--name <name>` (or `AGENT_SBX_NAME`) — sets the `sbx` sandbox name (defaults to
  `<agent>-<project>`, with characters outside `[A-Za-z0-9.-]` replaced by `-`, so `junie` and
  `antigravity` sandboxes in the same directory do not collide).

The script assumes this repo is cloned at `~/git/sbx-junie`, and takes the current directory as the
sandbox's project — the directory itself is the writable workspace mount, and its name and the
digest of its path name the per-project state directory.

- For **Junie** (default), it runs the CLI with `--provider ollama --model deepseek-v4.1-flash:cloud`.
  `AGENT_SBX_PROVIDER` and `AGENT_SBX_MODEL` override either, and `AGENT_SBX_PROVIDER=` passes no
  provider at all, which is how the kit's credentials — a `JUNIE_API_KEY`, or a BYOK key the proxy
  injects — get used instead of a local Ollama. `AGENT_SBX_MODEL=` likewise passes no model.
- For **Antigravity** (`--agent agy`), no default `--provider` or `--model` is pinned unless
  `AGENT_SBX_PROVIDER` / `AGENT_SBX_MODEL` are set. Each project gets a writable `_gemini/` home
  under `sbx-state/<name>-<digest>/_gemini` (passed via `GEMINI_HOME` and `ANTIGRAVITY_GEMINI_DIR`),
  linking `AGENTS.md`, `docs/`, and `tools/` from `~/.junie` plus `AGENTS.md`, `GEMINI.md`,
  `installation_id`, `skills/`, `rules/`, `plugins/`, and `hooks/`
  read-only from `~/.gemini`, and seeding `antigravity-cli/settings.json` and
  `config/mcp_config.json` on first run (while `sbx` provides proxy-managed OAuth via
  `antigravity-cli/antigravity-oauth-token-unified`).

The host paths it passes:

- `~/.junie/instances` read-only, which is what tells the sandbox which projects the host has open
  ([Connecting to an IDE on the host](#connecting-to-an-ide-on-the-host)),
- the read-only view of `~/.junie` (and `~/.gemini` for Antigravity, when present),
- `~/.local/share/junie` (for Junie) and `~/.local/bin`, where the host's CLIs live,
- the host's uv and pnpm trees, read-only, and a writable overlay over each cache
  and the pnpm store ([Your uv and pnpm environments](#your-uv-and-pnpm-environments)), each of
  which a project can leave out with a switch.

A project adds more of its own through `.sbx/config.toml`
([Mounting more of the host](#mounting-more-of-the-host)).

Auth goes through the sandbox proxy. The credentials each mixin declares are described in
[`kit/README.md`](kit/README.md#how-auth-works), [`junie-mixin/README.md`](junie-mixin/README.md),
and [`antigravity-mixin/README.md`](antigravity-mixin/README.md).

## Your uv and pnpm environments

The sandbox gets your uv and pnpm trees at their host paths, read-only, so its own `uv` and `pnpm`
resolve the interpreters, tools and store you already have. Because a venv records its interpreter
by absolute path, and pnpm keys its store to a version and a location, these are reached by
environment variable rather than by copying them somewhere else:

- `~/.local/share/uv` read-only, with `UV_PYTHON_INSTALL_DIR` and `UV_TOOL_DIR` pointing into it, so
  `uv venv` reuses your interpreters instead of downloading, and a project's existing `.venv`
  resolves again. `~/.local/share/fnm` rides along read-only and `agent-init.sh` links its node,
  since the pnpm that matches your store needs the node it was built for.
- `~/.cache/uv` and the pnpm store under `~/.local/share/pnpm` are mounted through a per-project
  overlay: your copies are the read-only lower layer, and everything the sandbox writes goes to an
  upper layer under `${XDG_CONFIG_HOME:-~/.config}/agent-sbx/sbx-state/<name>-<digest>/overlays`,
  never to the host trees. That is what lets `uv` and `pnpm` reuse a cache instead of
  re-downloading.
  `pnpm`'s store and cache paths reach it through a `~/.npmrc` that `agent-init.sh` writes.
- `~/.cache/ms-playwright` is overlaid the same way, for the same reason: `npx playwright install`
  writes there, so the sandbox needs somewhere to put a browser without touching your cache.
  `PLAYWRIGHT_BROWSERS_PATH` names the merged tree. The libraries those browsers link are the
  image's job, not this one ([Browser libraries](#browser-libraries)).

Overlays are created on the host, since a sandbox cannot mount. They need either `fuse-overlayfs`
or passwordless `sudo`; without one of those, `agent-sbx.sh` says so and mounts the cache trees
read-only. `fuse-overlayfs` can also exit successfully without mounting anything, so the script
checks that the merge really is an overlay before mounting it writable: a tree with no overlay is
mounted `:ro` and named on stderr, which makes a cold `uv` or `pnpm` write fail visibly instead of
landing in your host cache.

## Browser libraries

The sandbox runs the browsers from your Playwright cache, but the libraries they link are not yours to
supply: the base image carries almost none of them, and `chrome` exits with
`error while loading shared libraries: libglib-2.0.so.0`. They are installed into the image instead,
by [`kit/kit.dockerfile`](kit/kit.dockerfile), which runs Playwright's own `install-deps` for the pinned
release so the package names follow the distro rather than a list kept by hand.

That covers Chromium, Firefox and WebKit, and brings in what they read at run time rather than link: the
DRI drivers headless WebKit renders through, without which it aborts with
`Could not create EGL display: no supported platform available`, and the fonts fontconfig
enumerates, without which text measures as zero-width.

`fonts-dejavu-core` is installed beside that set rather than left to it. The base image ships no
fonts at all, and the resolver's own choices leave the generic `monospace` family resolving to a
font without the box-drawing and block glyphs a terminal UI draws; with DejaVu it resolves there,
and the TUI's borders render as lines instead of fallback boxes.

### Consequences

- The image is what makes the browsers work, so a sandbox on a bare template has none of this and
  cannot load `libglib-2.0.so.0`.
- The dependency set tracks the Playwright release the image was built for (`PLAYWRIGHT_VERSION` in
  the Dockerfile). A host on a newer release works while that release needs nothing extra; one whose
  browsers start failing on a missing soname means the image is behind and wants a rebuild.
- Only WebKit is distro-pinned tightly enough to matter. Playwright picks the 26.04 bundle from
  `1.61` on, and that is the one this base can run; a project pinned below it installs the 24.04
  WebKit, which links `libicu*.so.74` and `libxml2.so.2` against a base shipping ICU 78 and
  `libxml2.so.16`, and ICU embeds its major version in every symbol name, so the older link cannot be
  satisfied. `npx playwright install --force webkit` on the host at `1.61` or later replaces it: the
  revision is unchanged between those bundles, so a plain install sees the directory complete and
  leaves it alone.
- Nothing about the library path can break from inside a running sandbox: there is no mount to go
  stale.

### Switching a tree off

A project that does not want either tree sets two booleans in `.sbx/config.toml` at the project
root:

```toml
uv = true
pnpm = false
```

Both default to on, so a project with no file gets both trees. `pnpm = false` drops the
pnpm tree, its store and cache, and with them the host's node and fnm tree and the Playwright
browsers under `~/.cache/ms-playwright`: the pnpm that matches your store needs the node it was
built on, and the browsers it drives are the rest of that tool chain. `uv = false` drops the uv
tree, its cache and its tools, and leaves pnpm alone. A tree left off is never mounted, so it is
absent from the sandbox rather than present and unused, and its cache and store stay the host's
alone.

`AGENT_SBX_UV=0` and `AGENT_SBX_PNPM=0` override the file for one run, taking precedence over it.
A value that is neither `true` nor `false` stops the run and names it: a typo would otherwise read
as on, which is the default.

## Mounting more of the host

The same file adds host paths to the mounts the script passes:

```toml
mounts = ["~/data", "~/datasets:ro"]
```

They are appended to the script's own mounts, at their host paths, and a trailing `:ro` makes one
read-only as it does on the command line. `~/` is expanded, since TOML has no shell to do it, and a
relative entry resolves against the project directory. A path under the project needs nothing: it is
already the workspace.

An entry naming a path outside the project is mounted only after you approve it once, because the
file naming it is one the agent can edit. An unapproved entry stops the run and prints the command
that grants it:

```console
AGENT_SBX_APPROVE_MOUNTS=~/datasets ~/git/sbx-junie/agent-sbx.sh
```

That run records the path against the project, under
`${XDG_CONFIG_HOME:-~/.config}/agent-sbx/mount-approvals`, which the sandbox never mounts, so later
runs need no variable and the agent cannot grant itself anything. Approvals are per project, and a
symlink is approved as the path it resolves to. That record and the relay secrets are never
mountable, and neither is any directory holding them, whatever is approved.

A `mounts` value that is not a list of strings, or an entry naming a path the host does not have,
stops the run as well: `sbx` rejects a mount it cannot find, and reaching that refusal costs the
rest of the startup. An entry that is only `:ro` stops the run too, naming the missing path before
the marker. Since a trailing `:ro` always means read-only, a directory whose own name ends in one
cannot be mounted; an entry naming only such a directory stops the run rather than mounting the
path the marker leaves behind.

[`sbx.example.toml`](sbx.example.toml) holds every setting, commented, as a starting point: copy it
to `<project>/.sbx/config.toml`.

## Connecting to an IDE on the host

Junie can drive a JetBrains IDE you already have open, using it for symbol-aware search, code
inspections, test workflows, and the IDE's own MCP servers. The two relays that make this work, the
mirror of the IDE's built-in MCP server, and the spec's `localhost:27183` entry are described in:
[`kit/README.md`](kit/README.md#relay-architecture); the host steps are below.

Start the daemon before the sandbox:

```console
python3 bin/jb-ide-relayd &
```

It needs no arguments; `--port` and `--instances` override the fixed port and the
`~/.junie/instances` directory it reads, `--secrets` points at another directory of per-project
secrets, and `--config` points at another allowlist file, which
[MCP tools](#connecting-to-an-ide-on-the-host) covers. The sandbox-side relay is a no-op until
it is up.

A sandbox reaches only its own project's IDE. `agent-sbx.sh` writes one secret per project under
`${XDG_CONFIG_HOME:-~/.config}/agent-sbx/relay-secrets`, readable only by you, and hands it to the
sandbox; the daemon splices a connection only when the secret matches the project the digest
resolves to. Loopback is shared with every other local process, so without that check any process on
the host — another user, another sandbox — could name another project's digest and reach that
project's IDE. A daemon with no records relays nothing, and says so at startup.

The daemon refuses to start while a record, or the directory holding them, is reachable beyond its
owner — `chmod 600` on the records and `chmod 700` on the directory, which is what `agent-sbx.sh` and
`setup-agent-sbx.sh` write. A secret another local user can read is not a credential, and starting
anyway would keep a reach you believe is denied. Loosening a record while the daemon runs revokes its
access on the next connection, without a restart. A refused start exits 78, as does a config file
that will not load, so a supervisor can tell a setting it must not retry from a fault; the sample
unit names 78 in `RestartPreventExitStatus` and leaves `Restart=on-failure` to the rest.

It is a foreground process, so it can be left in a terminal or put under whatever supervisor you
already use. `systemd/user/jb-ide-relayd.service` is a sample user unit for it: copy that file
into `~/.config/systemd/user/`, edit the path in `ExecStart` if your clone is not at
`~/git/sbx-junie`, then

```console
systemctl --user daemon-reload
systemctl --user enable --now jb-ide-relayd
```

A user unit needs no root and starts the daemon at login. For it to start at boot instead, before
any login, allow the user manager to run without one: `sudo loginctl enable-linger "$USER"`. Check
that it is listening with `systemctl --user status jb-ide-relayd` —
`listening on 127.0.0.1:27183` in its log is what the sandbox-side relay needs.

`~/.junie/instances` may be empty on a host that has never opened a project in a JetBrains IDE with
JetBrains AI Assistant installed: the directory exists only once that plugin has run. Junie ships
inside it rather than as a plugin of its own, so searching the IDE's plugin list for "Junie" finds
nothing. The relay is a no-op until the directory is populated.

Then start the sandbox and check the connection from inside:

```console
> /ide
```

A `Connected` state names the IDE, its project, and the plugin version. `Missing` means JetBrains AI
Assistant is not installed in the IDE you have open; `Unsupported` means the IDE is older than
`2026.1`, which is Junie's floor for this integration (see upstream's
[JetBrains IDE integration](https://junie.jetbrains.com/docs/junie-cli-jetbrains-ide-integration.html)).
`AuthRequired`, shown as `Unauthorized`, means the plugin refused the token in the instance file the
relay published — that file named a different IDE from the one the relay routes to. The relay
rebuilds the file from the host's instance files on every pass, so it recovers on its own, without a
sandbox restart.

The IDE's project must be the same project the sandbox has mounted, and the CLI must run from that
project or a child directory — Junie matches the two on path, so a sandbox holding the repository at
a different path selects nothing. Run the sandbox from the project directory itself, as
`agent-sbx.sh` does, rather than copying the project in under another path.

The daemon reads the host's instance files itself, so the mount exists only to tell the sandbox
which projects are open. It holds no state of its own, and killing it costs no more than the sandbox
endpoints failing to connect.

An IDE's own MCP tools ride the same relay: the CLI dials the IDE's built-in MCP port itself, and
the sandbox-side endpoint binds that port so the dial lands on the relay. That server reports as
connected rather than failed in `/mcp`, and the startup MCP setup notice goes away. For Antigravity
(`--agent agy`), `jb-ide-relay.sh` automatically registers or updates the mirror as
`mcpServers.jetbrains-ide` (`http://localhost:<port>/stream`) in `~/.gemini/config/mcp_config.json`,
preserving `mcp-gateway` and clearing the entry when no IDE or relay daemon is active. The sandbox relay
holds a mirror only while the daemon reports the IDE's port, and frees it when the IDE goes away or
names no built-in server, so a port the IDE gave up is not held open.

Those tools reach the host, so the daemon allowlists them rather than passing the IDE's list
through: a tool the allowlist does not name is removed from `tools/list` and refused before the IDE
sees the call, which is what keeps a tool a later IDE build adds from arriving unreviewed. Every
shape a call arrives in is read — a batch member by member, a notification like a request, a
chunked body after its framing is removed — and a body that will not parse is answered with an
error rather than forwarded. The reply side is parsed too: the daemon drops the client's
`Accept-Encoding`, since it cannot open a compressed body, and a reply it still cannot read ends
the session rather than reaching the CLI unfiltered. The session's `GET /stream` stays open for
the life of the session, so it is forwarded chunk by chunk and the replies asked for on that
connection are filtered as they arrive instead of being swallowed by the stream. A refusal raised
while the stream's body is still in flight waits for the terminator and is written then, since a
connection carries one response at a time and one written mid-body would be read as part of it.
Nothing that runs project-controlled code on the host is named, and nothing that addresses host
state the sandbox could then reach through it, because the project is shared with the host
writable and so is the payload: `build_project` runs its build tooling, `lint_files` and
`reformat_file` its configured linters and formatters, `execute_run_configuration` a run point the
sandbox writes into the project as an executable script, and `execute_sql_query` a statement
against a configured database;
`execute_terminal_command` runs a shell command outright. A Jupyter kernel is the same shape over a
longer reach — it holds live objects, and `configure_python_interpreter` names an interpreter path
the sandbox can write — so `run_notebook_cell`, `execute_code_on_kernel`, `interrupt_notebook` and
`kill_notebook` are withheld too. The notebook *file* tools stay: `create_notebook`,
`edit_notebook`, `read_notebook`, `read_notebook_cell` and `get_notebook_state` touch `.ipynb` files
without executing anything, which is the reach `apply_patch` already has. A build belongs in the
sandbox's own Docker engine, which the kit's base image carries, rather than on the host.

That server is one process for every project the IDE has open, not one per project, so a call names
the project it addresses in `projectPath`. The daemon checks that argument on every call and resolves
the call's own paths against it, so another project open in the same IDE is refused rather than
reached: see [the path gate](kit/README.md#the-path-gate).

Edit the list in a config file rather than in the unit's `ExecStart`, at
`${XDG_CONFIG_HOME:-~/.config}/agent-sbx/relayd.toml` — the same root `setup-agent-sbx.sh` puts its
read-only view and per-project state under. It is TOML — the stdlib `tomllib` reads it, so the
daemon needs no dependency beyond `python3` 3.11 — and it names the tools as patterns:

```toml
allow_tools = ["apply_patch", "get_*", "read_*"]
```

A file that is absent leaves the built-in list in force. `--config PATH` and
`$JB_IDE_RELAYD_CONFIG` point somewhere else, and `--allow-tool NAME` (an exact name, or a name
ending in `*`) overrides the file. `--no-tool-filter` relays the IDE's list unfiltered. An
`allow_tools` list that is empty is not unfiltered — it names no tool, so every call is refused. A
file that will not parse stops the daemon at startup, and one that will not parse on a reload leaves
the list already in force.

Every entry is a grant to run something on the host, so adding one back widens the boundary the
defaults draw — `build_project`, `execute_terminal_command` and the notebook runners are withheld
for that reason, not because they are unused.

`SIGHUP` re-reads the file, so a change does not drop the connections a running sandbox holds:
`systemctl --user reload jb-ide-relayd` under the sample unit, or `kill -HUP` on the daemon's pid.
The list in force is named in the log at startup and at each reload, with the source it came from.

The two halves speak a versioned protocol, and the sandbox publishes nothing against a daemon older
than it needs — a daemon that does not know a preamble closes the connection silently, which reads as
a dead IDE. So restart the daemon after pulling a change to it:

```console
systemctl --user restart jb-ide-relayd
```

The sandbox's watcher picks the work up within a tick, without restarting the sandbox.

### WSL2 Native Mode

When PyCharm or GoLand runs on Windows against a WSL2 project (`//wsl.localhost/<distro>/...`)
with `networkingMode=mirrored` in `.wslconfig`, `jb-ide-relayd` stays inside WSL2 and reads
Windows IDE instance metadata and `pair_socket` tokens through
[`win-bridge/`](win-bridge/main.go). Neither `[automount]` nor `[interop]` needs to be enabled
in WSL2.

1. In the Windows IDE, open **Registry...** (`Ctrl+Shift+A`) and enable `junie.ide.rpc.server.optIn`,
   then restart the IDE with your WSL2 project open.
2. Build the windowless Windows binary from WSL2 (or download `jb-ide-win-bridge.exe` and
   `SHA256SUMS` from the rolling `win-bridge-latest` GitHub release, rebuilt by GitHub Actions on
   `win-bridge/` changes and weekly Go updates):

   ```console
   ./win-bridge/build.sh
   ```

3. Run `jb-ide-win-bridge.exe` on Windows (for example via Task Scheduler at logon). On first run
   it creates `%USERPROFILE%\.config\agent-sbx\win-bridge.secret`.
4. Copy that 64-character hex secret into WSL2 at
   `${XDG_CONFIG_HOME:-~/.config}/agent-sbx/win-bridge.secret` (`chmod 600`) and enable the bridge
   in `${XDG_CONFIG_HOME:-~/.config}/agent-sbx/relayd.toml`:

   ```toml
   win_bridge_addr = "127.0.0.1:27184"
   wsl_distro = "Ubuntu" # required under systemd --user, which does not inherit $WSL_DISTRO_NAME
   ```

   (`wsl_distro` defaults to `$WSL_DISTRO_NAME` when unset, and `win_bridge_secret_file` defaults to
   `${XDG_CONFIG_HOME:-~/.config}/agent-sbx/win-bridge.secret`.)
5. Restart `jb-ide-relayd` and approve the pairing dialog in the Windows IDE when it first connects;
   the built-in MCP mirror appears after pairing is approved.

To update the Go toolchain version for the Windows binary, bump the `go` directive in
[`win-bridge/go.mod`](win-bridge/go.mod) and re-run `./win-bridge/build.sh` (with a newer local
Go install or `GOTOOLCHAIN=auto`).

## Tests

The daemon's parsers and allowlist, the byte splice both relay halves carry, the endpoint's
bind, the terminal filter's splitting, `agent-sbx.sh`'s handling of `mounts` entries, and
`setup-agent-sbx.sh`'s clipboard step are covered by `tests/`. Run them in parallel with
`pytest-xdist`:

```console
uv run pytest
```

Without `uv`, `python3` alone runs the same suite serially (`-B` keeps the run from writing
`tests/__pycache__`; bytecode beside the script files would land in the tree the mixins copy into
the sandbox):

```console
python3 -B -m unittest discover -s tests
```

The MCP cases drive `splice_mcp` over socket pairs with a fake IDE, so a withheld call is
shown never to reach it, and the splice cases run the same scenarios over the daemon's copy
and the endpoint's.

## Customization

Junie's instructions come from the host's Junie home, which is mounted read-only: edit
`~/.junie/AGENTS.md` on the host, and the next sandbox start picks it up.

Inside the sandbox, `~/.junie` is the CLI's own directory, not the Junie home: the CLI resolves its
instance files from `user.home/.junie/instances` and never consults `JUNIE_HOME`, so `agent-init.sh`
links `AGENTS.md`, `docs/` and `tools/` beside that `instances/` rather than moving the directory.
That is what makes the read-only view reachable at the paths a tool expects — including
`~/.junie/tools/check_doc_prose.py`.

## Cleanup

Stop the host daemon when you are done with the IDE connection — it is a plain foreground process, so
`Ctrl-C` in its terminal, or `kill` its pid; with `systemd/user/jb-ide-relayd.service`,
`systemctl --user disable --now jb-ide-relayd` also keeps it from starting at the next login.
Ending the sandbox leaves it running, and it holds only a listening socket.

Each project gets one directory under `${XDG_CONFIG_HOME:-~/.config}/agent-sbx/sbx-state/`, named
`<name>-<digest>`: the project directory's own name and the digest of its path, which is the digest
the relay secret is filed under too. Two checkouts whose directories share a name are two projects,
and their sessions and caches stay apart. `_junie/` (or `_gemini/` for Antigravity) is the agent
home the sandbox writes to, and `overlays/` holds the writable uv and pnpm layers. Remove that
directory to drop the state for a project you have finished with. A directory named for the project alone, from before the digest was
added, is renamed to the new name on the first run that finds it, so its sessions carry over; one
with an overlay still mounted under it is left where it is, and says so.

Delete a project's file under `${XDG_CONFIG_HOME:-~/.config}/agent-sbx/relay-secrets` to revoke that
sandbox's access to the host's IDEs; a later run provisions a fresh secret.
