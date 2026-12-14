# junie-mixin

A Sandbox Kit v3 (`schemaVersion: "3"`, `kind: mixin`) overlay for JetBrains [Junie](https://junie.jetbrains.com/) using the host-installed CLI (`~/.local/bin/junie` and `~/.local/share/junie`) instead of baking a binary into the image.

## What it carries

- **Overlay scripts** staged under `/usr/local/share/agent-sbx/` (`junie-tty-filter.sh`, `junie-tty-filter.py`). Shared scripts (`agent-init.sh`, `jb-ide-relay.sh`, `jb-ide-relay-endpoint.py`) come from [`../common-mixin`](../common-mixin/README.md).
- **`ENV JUNIE_SKIP_UPDATE_CHECK=1`** so the host CLI never polls for or stages runtime updates inside the sandbox.
- **Egress policy (`network-policy@1`)** for Junie and supported model providers plus `localhost:27183` for the host `jb-ide-relayd` daemon.
- **Optional credentials (`credential@1`)** (`proxyManaged: true`) for `anthropic`, `google`, `junie`, `openai`, `openrouter`, and `xai`.
- **Startup hooks (`lifecycle@1`)** that link host toolchains (`uv`, `fnm`/Node, `pnpm`), start the JetBrains IDE relay + background watcher, and wrap `/home/agent/.local/bin/junie` with the PTY input-sequence filter.

## Usage

Layer `junie-mixin` onto the shared Playwright base workload ([`../kit`](../kit)) or any other v3 base workload:

```console
~/git/sbx-junie/agent-sbx.sh
```

Or invoke `sbx` directly with `--kit`:

```console
sbx run --kit ./common-mixin --kit ./junie-mixin ./kit .
```

To compose `junie-mixin` onto another v3 base workload with host mounts and overlays:

```console
~/git/sbx-junie/agent-sbx.sh --agent junie --base-kit docker/sbx-kit-shell:1.0.4
```
