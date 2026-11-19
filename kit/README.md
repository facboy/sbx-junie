# junie

A standalone sandbox kit for [Junie](https://junie.jetbrains.com/), the AI coding agent by JetBrains.
This fork runs Junie from the host's own install rather than installing one into the sandbox, so the
base image is left plain and the kit takes on the wiring: the spec's `permissions`, `credentials`,
and `environment`, and the sandbox half of the IDE relay. The CLI itself comes from the host mount,
which `junie-init.sh` links into the agent's home at startup; the mount is the root README's job.

## Prerequisites

- A [Junie](https://junie.jetbrains.com/) account and API key (or an API key from a supported LLM provider for BYOK).
- Environment variables like `JUNIE_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY`, or
  `OPENROUTER_API_KEY` exported on your host.

## Choosing a key

Junie is LLM-agnostic. You can provide your `JUNIE_API_KEY` or use Bring Your Own Key (BYOK) from providers like
Anthropic, OpenAI, Google, xAI, or OpenRouter.

To use Junie with your **JetBrains AI subscription** in a headless environment (like Docker Sandbox), it is recommended
to use a `JUNIE_API_KEY`. You can generate one at [junie.jetbrains.com/cli](https://junie.jetbrains.com/cli).

The kit is configured to use the sandbox proxy for secure authentication. Secrets stay on the host and are injected by
the proxy on outbound requests.

## Usage

This fork is run through the root scripts — `setup-junie-sbx.sh` once, then `junie-sbx.sh` per
project; see the [root README](../README.md#run). The kit directory is what `junie-sbx.sh` passes to
`sbx`.

Upstream's kit is the other way in: `docker.io/sbx/junie-kit`, or
`git+https://github.com/docker/sbx-kits-contrib.git#dir=junie`. Both install Junie into their own
image, and so lack the host-install model and the IDE relay below.

## Relay architecture

Junie reaches an IDE through `~/.junie/instances/*.json` — a file JetBrains AI Assistant writes,
holding the project it has open and the loopback port it listens on. Junie ships inside that plugin
rather than as one of its own, and the CLI resolves it by marketplace ID 26104, so the IDE's plugin
list holds nothing named "Junie". The CLI then dials `127.0.0.1:<port>`, which inside a sandbox is
the sandbox's own loopback where no IDE runs, so the kit bridges the two with a pair of relays.

That directory does not follow `JUNIE_HOME`: the CLI resolves it from the `junie.instances.dir`
system property if set, and otherwise from `user.home` (a JVM property, not `$HOME`), never from
Junie Home. A sandbox given a custom `JUNIE_HOME` still reads `/home/agent/.junie/instances`, which
is why `junie-ide-relay.sh` publishes there and takes `JUNIE_IDE_INSTANCES_DIR` for the property's
override. Set that variable — don't move `JUNIE_HOME` — to relocate the files.

- **On the host**, `bin/junie-ide-relayd` — at the root of this repo, since nothing in it ships
  inside the kit — listens on one fixed loopback port (`27183`) and splices each incoming connection
  to the IDE that the connection names.
- **In the sandbox**, `junie-ide-relay.sh` runs at every sandbox start. It opens a loopback
  endpoint for the project the sandbox holds, forwards it to that one host port, and writes an
  instance file naming the endpoint's port and pid — Junie only accepts an endpoint whose pid is a
  live process in the sandbox. A second copy runs as a watcher and repeats that pass, so an IDE you
  open on the host *after* the sandbox started appears without restarting anything. The watcher
  records its pid so a later start finds it rather than adding a second, and confirms that pid by its
  `--watch` command line rather than by the pid alone, since a pid outlives its process; it removes
  the file as it exits, including on `SIGTERM`, so a stopped watcher leaves nothing for the next
  start to read.

The two are joined by a one-line preamble: the sandbox endpoint opens each connection with the
project's digest and the secret `junie-sbx.sh` provisioned for that project, and the host daemon
answers by resolving that digest against the host's instance files — after checking the secret
against the project the digest resolves to. The IDE's own ephemeral port is therefore never dialled
from the sandbox and never appears in the allowlist — the relay only ever dials the daemon's fixed
port. That is what `localhost:27183` in `permissions.network.allow` grants, and an IDE that
restarts on a new port keeps working because the daemon re-resolves the port on every connection.

It is not the only host port the sandbox reaches. The runtime grants the host's model server at
`11434` as well, so a pinned `ollama` provider can answer, and that grant is not this kit's: any
process in the sandbox can dial it. Both ports are fixed, so the surface is two named ports rather
than every host port, and `localhost:27183` in `permissions.network.allow` names only one of them.

Loopback is shared with every other local process, so the port alone is no boundary: the secret is,
and it is per project. A connection naming another project's digest — including another sandbox's —
is refused at the daemon rather than spliced to that project's IDE, and a local process with no
secret reaches nothing at all. Records live under
`${XDG_CONFIG_HOME:-~/.config}/junie-sbx/relay-secrets`, one JSON file per project naming its path
and secret, readable only by their owner; the daemon re-reads them on every connection, so a project
provisioned after the daemon started needs no restart. A host with no records relays nothing, and
`junie-sbx.sh` writes one for the project it is about to run — reusing an existing secret, since a
new one would leave a running sandbox unable to relay.

A secret is only a credential while it is yours alone. The daemon therefore refuses to start while a
record, or the directory holding them, is reachable beyond its owner, naming the `chmod` that fixes
it; it fails closed rather than starting, since a daemon that ran anyway would keep a reach you
believe is denied. Loosening a record under a running daemon revokes that project's access on the
next connection, and closing it again restores it, because the records are re-read per connection.

Only the project the sandbox holds is published, because an IDE can have several projects open and
writes an instance file for each. Junie selects an IDE by project path, so an instance file for any
other project would offer it an IDE with a different project open.

The token in that published file is taken from whichever file the daemon resolves the project to,
so the two always name the same IDE. With the project open in two IDEs there is one file each, and
the daemon resolves each digest to the newest of them; publishing from any other would hand the CLI
a token that IDE does not know, which the plugin answers as `Invalid or missing token` and the CLI
reports as `AuthRequired`/`Unauthorized`.

### The plugin's pair socket

An instance file from schema 3 on carries no token. It names a `pair_socket` instead — a Unix
domain socket the plugin listens on — and the CLI dials it, sends a `PairHello`, and takes the
session token from the `PairReply`. That path is on the host, so the file published into the sandbox
would name a socket nothing there can dial, which the CLI reports as `Pairing failed: No such file or
directory` in place of a connection.

The same relay carries it. `junie-ide-relay.sh` binds a socket of its own for the project, under
`/tmp` because an `AF_UNIX` path is bounded at about a hundred bytes and the per-project state
directory is longer than that, and publishes that path in the instance file in place of the host's.
Its endpoint is started with `--unix PATH --pair`, so each connection opens with
`JUNIE-RELAY 1 pair <digest> <secret>`; the daemon resolves the digest to the host `pair_socket` and
splices the two. A plugin below that schema publishes no `pair_socket`, and the file's `rpc_token` is
then published unchanged, which is what the CLI falls back to.

### The IDE's built-in MCP server

The plugin also serves the IDE's own MCP tools, on a port of its choosing, and hands that port to the
CLI over the RPC above. That server is one process for every project the IDE has open, not one per
project: the same port answered for two different project digests, and a call names the project it
addresses in `projectPath`. The CLI then dials `http://localhost:<port>/stream` itself — its own
loopback, where nothing listens — so that server reports as failed and Junie raises an MCP setup
notice. The same relay carries it:

- The daemon resolves the port by asking the plugin, over the IDE's RPC, the same
  `JunieMcpService.getBuiltInMcpServerCredentials` call the CLI makes. That call authenticates with
  a session token, which schema 3 stopped writing into the instance file: when the file names no
  `rpc_token`, the daemon asks the pair socket above for one, as the CLI does. `JUNIE-RELAY 1 mcp
  <digest> <secret>` splices to the server; `JUNIE-RELAY 1 mcp-port <digest> <secret>` answers with
  the port, `none` when the plugin names no built-in server, `gone` when the IDE behind the digest is
  not running, or `unknown` when the plugin did not answer.
- `junie-ide-relay.sh` asks for that port on every pass and starts an endpoint bound to it, marked
  `--mcp` so its preamble names the server rather than the RPC. The endpoint owns the port outright,
  on `127.0.0.1` and `::1` alike: `localhost` resolves to the IPv6 loopback first, and a listener on
  one family alone leaves every connection waiting on a refused attempt on the other.
- The IDE picks a new port when it restarts, so a pass that finds a different one kills the endpoint
  holding the old port before binding the new. A pass answering `none` or `gone` frees the mirror
  for the same reason — the port is the IDE's, and nothing will use it again — while `unknown` keeps
  it, since a momentary RPC failure answers that way and dropping a working mirror for one would
  drop the IDE MCP connection until the next pass rebuilt it. No allowlist entry is involved: the
  CLI's dial is to its own loopback, never through the proxy, so this is a listener to provide
  rather than a host to permit.
- The two halves share a protocol version, and the relay script publishes nothing while the daemon
  answers a lower one or none at all. A daemon that does not know a preamble closes its connection
  silently, which reads as a dead IDE, so the `health` reply names the version and the script reports
  the mismatch once rather than leaving it to look like an IDE that is down. The version also covers
  the secret check on every other preamble: a daemon below it splices whichever project a caller
  names. **Restart the daemon after pulling a change to it**, since a running daemon keeps the
  preambles it started with; the sandbox's watcher then picks the work up within a tick, without
  restarting the sandbox.
- The MCP exchange is parsed rather than spliced, so the daemon can hold the sandbox to an
  allowlist of tools. A tool the list does not name is removed from a `tools/list` reply and refused
  on `tools/call` from the daemon itself, so the IDE never sees the call: that is what keeps a tool a
  later IDE build adds from arriving unreviewed. Nothing that runs project-controlled code on the
  host is named, and nothing that addresses host state the sandbox could then reach through it,
  because the project is shared with the host writable and so is the payload: `build_project` runs
  its build tooling, `lint_files` and `reformat_file` its configured linters and formatters,
  `execute_run_configuration` a run point the sandbox writes into the project as an executable
  script, and `execute_sql_query` a statement against a configured database;
  `execute_terminal_command` runs a shell command outright. A Jupyter kernel is the same shape over a
  longer reach — it holds live objects, and `configure_python_interpreter` names an interpreter path
  the sandbox can write — so `run_notebook_cell`, `execute_code_on_kernel`, `interrupt_notebook` and
  `kill_notebook` are withheld too. The notebook *file* tools stay: `create_notebook`,
  `edit_notebook`, `read_notebook`, `read_notebook_cell` and `get_notebook_state` touch `.ipynb` files
  without executing anything, which is the reach `apply_patch` already has. A build belongs in the
  sandbox's own Docker engine, which the base image carries. `execute_tool` resolves a tool by name
  from its own argument, so it is allowlisted to keep the routing working and a call through it is
  checked against the same list. Every shape a call arrives in is read: a batch is checked member
  by member and a batched reply is scrubbed the same way, a notification is answered like a
  request, a chunked body is decoded before it is parsed, and a request body that will not parse
  is answered with an error instead of forwarded. The reply side is parsed too: the daemon drops
  the client's `Accept-Encoding`, since it cannot open a compressed body, and a reply it still
  cannot read ends the session rather than reaching the CLI unfiltered.
  The session's `GET /stream` reply is forwarded chunk by chunk, so its terminator ends the body
  rather than the connection: the replies the CLI asks for on that connection are still filtered.
  A connection carries one response at a time, so a refusal raised while that body is in flight
  waits for its terminator and is written then, rather than being read as part of the stream. An
  open stream suspends the daemon's idle budget, so a quiet session is not cut while the agent
  thinks; a session with no stream open is closed once it has seen no traffic for that budget.
- The list itself comes from a TOML config file at
  `${XDG_CONFIG_HOME:-~/.config}/junie-sbx/relayd.toml` — one host-wide file, since the daemon
  serves every sandbox — written as `allow_tools = ["apply_patch", "get_*"]`. The daemon needs no
  dependency beyond `python3`, and an absent file leaves the built-in list in force. `--config PATH`
  and `$JUNIE_IDE_RELAYD_CONFIG` point elsewhere, `--allow-tool NAME` (exact, or a name ending in
  `*`) overrides the file, and `--no-tool-filter` relays unfiltered. `SIGHUP` re-reads it, so a
  change needs no restart; see [the host steps](../README.md#connecting-to-an-ide-on-the-host).

#### The path gate

An allowlisted tool is not limited by the allowlist to the project: the project directory is shared
with the host writable, so a symlink in it names any host path the IDE user can read. The IDE's own
containment check compares the path it was handed rather than where that path lands, so
`ln -s ~/.ssh .p-ssh` in the project turns `read_file <project>/.p-ssh/id_ed25519` into a host read,
and `create_new_file` and `apply_patch` become host writes. The relay daemon resolves each path
argument itself, on the host, which is the only process that resolves it the way the IDE will.

- Every path a call names is resolved with `realpath` and compared against the project the digest
  resolves to. An argument that lands outside it is refused by the daemon, with `-32602` and the
  parameter named, so the IDE is never asked to run the call.
- A relative path resolves against the project root, as the IDE resolves it. A path that does not
  exist yet has its existing components resolved, so `create_new_file` still works inside the
  project while creation through a symlinked directory does not.
- An in-project symlink whose target is also in the project keeps working, which is what
  `node_modules/.bin` needs: the gate judges where a path lands, not whether it is a link.
- `apply_patch` declares only `projectPath`, so its targets are read out of the patch body: the
  `*** Add File:` / `*** Update File:` / `*** Delete File:` headers and the unified-diff
  `--- a/…` / `+++ b/…` form. One escaping target refuses the whole call, since a patch cannot drop
  a file and keep the rest. A body the parser cannot read is refused rather than forwarded.
- `execute_tool` names its target in its own argument, so the command is parsed and the target's
  path parameter checked: a first-word check cannot say which path the call will touch.
- The IDE's built-in MCP server is one process for every project that IDE has open, not one per
  project, so `projectPath` is what selects the project a call reaches and it is checked on every
  call, whatever tool names it. A call naming another open project is refused, and a tool's own path
  arguments are resolved against the project the call names rather than against the digest's root:
  a relative one is the same file to the IDE and a different one to a gate that used the digest
  alone.
- A call naming a path this filter cannot resolve — a number, an object, a patch body that will not
  parse — is refused rather than forwarded, and so is a call arriving in a shape the schema does not
  describe. A digest that resolves to no project relays nothing anyway, so the gate is skipped
  there rather than refusing everything.

The table of which parameter each tool carries a path in lives beside the allowlist in
`bin/junie-ide-relayd`. `tests/test_relayd.py` fails when a tool whose schema has a path-like
parameter is missing from it, so a tool a later IDE build adds stops the suite rather than the gate.

### RPC methods

The RPC channel is the plugin's own call surface, separate from the MCP server above, and it is
filtered the same way. `initialize` advertises 15 services with 51 methods between them, not the
one method the daemon itself calls, and the CLI drives most of them.

- A method the allowlist does not name is answered by the daemon with `-32601` and never reaches
  the plugin. `JunieEditService.applyPatch` is the reason: it is a project write that carries its
  own paths, so it bypasses both the tool allowlist and the path gate, and a project symlink
  reaches the host through it exactly as it does through `read_file`. The same is true of every
  build, run, test, refactor and navigation method, so none of them is named.
- `initialize` is allowed, and is not an optional extra. It is the handshake that returns the
  service list, the project id and the protocol version, and the CLI calls it once per
  connection: refusing it does not narrow the channel, it breaks the connection. The project id
  it returns is what every other method needs, which is also why the sandbox could reach those
  methods at all.
- What is named reads state and cannot write the project or name a host path: the MCP credentials
  call, the product name and quota, the consent and guidelines calls, the IDE log directory, the
  editor context, `markDirty`/`markDirtyAll`, and the session history.
- The list lives in the same config file, as `allow_rpc = ["JunieSystemService.getProductName"]`,
  with `--allow-rpc METHOD` overriding it and `--no-rpc-filter` relaying unfiltered. `SIGHUP`
  re-reads both lists. A method a later plugin adds is not named, so it is refused until someone
  reviews it.
- The daemon reports both lists at startup, and on a reload, so an operator can see which gates are
  in force without reading the config file.

A method refused here is not an error in the sandbox: the CLI reports an IDE method it cannot reach
the same way it reports one the plugin does not implement, since `-32601` is what the plugin
answers an unknown method with.

Starting the daemon, running the sandbox, and checking `/ide` are in the
[root README](../README.md#connecting-to-an-ide-on-the-host).

## How auth works

The kit's `credentials` list declares an `apiKey` entry per provider, for `junie.jetbrains.com`, `api.anthropic.com`,
`api.openai.com`, `generativelanguage.googleapis.com`, `api.x.ai`, and `openrouter.ai`. This tells the proxy to inject
the correct authentication headers (e.g., `Authorization: Bearer %s`, `x-api-key: %s`, or `x-goog-api-key: %s`) on
outbound requests.

Each credential sets `apiKey.proxyManaged: true` to ensure it's handled securely by the proxy.

`permissions.network.allow` lists no install hosts at all — `github.com`,
`raw.githubusercontent.com`, and `release-assets.githubusercontent.com` are absent. Nothing installs
Junie in the sandbox: the CLI is the host's own, and the spec sets `JUNIE_SKIP_UPDATE_CHECK=1`, which
stops that binary from fetching and staging a newer build at runtime. The browsers' libraries are
in the image rather than fetched at run time, so they add no host here either
([Base image](#base-image)). `junie.jetbrains.com` stays in the allowlist regardless, because it
is also the `junie` credential's inject domain above.

That list is this kit's addition to what sbx already allows, not the whole outbound surface. sbx
carries an allow-set of its own — the image it boots and any kit it pulls come from registries no
`permissions.network.allow` here names — and its policy preset contributes more;
`permissions.network.allow` opens what the kit needs on top of both rather than replacing either.
The surface in force is the union minus any deny, and `sbx policy ls` reports it.
`sbx policy init deny-all` is the posture where this list is the whole surface, which is the one
the upstream kits are written for.

Junie's own multi-channel switching (`junie --eap`, `--nightly`, `--experimental`) is outside this kit's supported
surface: it fetches and installs another channel's build on demand, and that build's hosts are not part of this
allowlist.

`localhost:27183` is in the allowlist for [the relay](#relay-architecture), not
for auth: the proxy classifies a dial to `host.docker.internal:<port>` as `localhost:<port>`, so that entry is
what lets the sandbox-side relay reach `junie-ide-relayd` on the host. It names the daemon's fixed port, not the
IDE's. It is also not the only host port reachable: the runtime grants `11434` for the pinned
`ollama` provider, which no entry here names.

### Anthropic: API key only, no Claude subscription

Junie's bring-your-own-key mode takes provider **API keys** — the CLI's
own flag is `--anthropic-api-key sk-...` — and has no Claude subscription
(OAuth) login. So the kit declares only an `apiKey` credential for
`anthropic`, and a host whose only Anthropic credential is a subscription
login has nothing usable here: the API-key sentinel would reach Anthropic
unswapped and every model call would 401. Bind an API key instead
(`echo "$ANTHROPIC_API_KEY" | sbx secret set anthropic`), use a
`JUNIE_API_KEY` from junie.jetbrains.com, or pick one of the other
providers the kit declares.

Do not authenticate from inside the sandbox: a credential written into
the container defeats `proxyManaged: true`, since from there it is
readable by the agent and by anything the agent runs. Keep credentials
host-side.

## Base image

A `kind: sandbox` kit *is* the whole environment, so it names the image the sandbox boots from. This
fork builds `docker.io/facboy/junie-sbx` from the [`Dockerfile`](Dockerfile) beside this spec, on top of
`docker/sandbox-templates:shell-docker`: the standard sandbox toolchain plus a Docker engine, and no
Junie in it. The engine is the sandbox's own, inside its VM — a sandbox has no path to the host's
daemon — and the derived image keeps the base's `com.docker.sandboxes.start-docker=true`, which is
what asks the runtime to start it. The CLI comes from the host instead — the root scripts mount
`~/.local/bin` and `~/.local/share/junie` read-only, and `junie-init.sh` symlinks them into
`/home/agent` at startup so the `junie` entrypoint resolves. It takes that home from `$HOME`
and falls back to `/home/agent`, since a startup hook can run without one.

[`../build-image.sh`](../build-image.sh) is the build, tagged with the name this spec's
`sandbox.image` gives: an image under another tag is one the sandbox never boots.

Junie is not installed into the image, and neither is a browser: both come from the host, so the
vendor install script never runs and the kit's egress allowlist can name no install host. What the
image does carry is the libraries the host's browsers link — no template has them, and a mount cannot
supply what loads by path rather than by soname ([Browser libraries](../README.md#browser-libraries)).
Those libraries are installed at image build time from Playwright's own dependency list, so they add
no host to the runtime allowlist either. The engine adds none, since nothing here installs through it
at create time. `fonts-dejavu-core` is installed beside that list: the base ships no fonts, and the
resolver's own set leaves `monospace` resolving to a font without the box-drawing glyphs the TUI
draws ([Browser libraries](../README.md#browser-libraries)).

`JUNIE_SKIP_UPDATE_CHECK=1`, set by the spec's `environment`, seals the installed binary's own
runtime auto-update check. Without it the shim polls for and stages a newer build of the channel it
is on, independent of anything this kit's egress policy allows.

`LANG` and `LC_ALL` pin `C.UTF-8` because the image ships only `C`, `C.utf8` and `POSIX`: a host's
`en_US.UTF-8` resolves back to ASCII in here, and the JVM reads the console charset from the locale
rather than from `file.encoding`. Unset, every non-ASCII character the TUI writes comes out as `?`.

The last startup hook installs a wrapper over `~/.local/bin/junie` that runs the CLI on a PTY of its
own and hands it whole input sequences only. The CLI reads a sequence with a 10 ms per-byte budget,
so one the PTY splits leaves its tail inserted into the prompt as typed text — `;20;8M` from a hover
report, `13u` from Enter, since the kitty keyboard protocol encodes every key as a sequence. The
wrapper holds each sequence until it ends and writes it in one piece — a started sequence waits
250 ms, a bare Escape only 50 ms — and rewrites `ESC[?1003h` to `ESC[?1002h`. The terminal treats
tracking modes 1000, 1002 and 1003 as one setting, so that drops the report per mouse movement —
the stream behind most of those fragments, and 6628 dispatches that found no handler in 14 minutes
of hovering — while press, release and drag reports keep arriving.
The `ESC[?1003l` the CLI sends on exit passes through unchanged, and so turns tracking off
altogether rather than leaving 1002 on.
With no terminal on stdin the wrapper skips the PTY and execs the CLI, since nothing can fragment
its input there and a PTY whose stdin has ended cannot be closed. The CLI's exit status passes
through in both paths, and a signalled CLI kills the wrapper with the same signal.
Output for the terminal is queued and written by a thread of its own, so a terminal that stops
draining cannot stop keystrokes reaching the CLI; a terminal that goes away ends the session
instead of leaving the wrapper waiting on it.
`docs/fragmented-input-sequence.md` has the trace. Removing that hook, and
`files/home/.local/bin/junie-tty-filter.{sh,py}`, restores the plain CLI.

## Cleanup

Inside the sandbox, `junie-ide-relay.sh` leaves the endpoints and the instance files it wrote there
and in `/home/agent/.junie/instances`. Both go with the sandbox; to undo them in a sandbox you are
keeping, remove the `ide-relay/` directory under Junie Home and the `instances/*.json` files whose
names match the digests listed there.
