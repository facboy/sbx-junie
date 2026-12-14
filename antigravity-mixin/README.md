# antigravity-mixin

A Sandbox Kit v3 (`schemaVersion: "3"`, `kind: mixin`) overlay for [Google Antigravity](https://antigravity.google/) (`agy`) using the host-installed CLI (`~/.local/bin/agy`) instead of baking a binary into the image.

## What it carries

- **Shared helper scripts** (`agent-init.sh`, `jb-ide-relay.sh`, `jb-ide-relay-endpoint.py`) come from [`../common-mixin`](../common-mixin/README.md).
- **`ENV AGY_CLI_DISABLE_AUTO_UPDATE=1`** and **`ENV BROWSER=xdg-open`** so the host CLI does not self-update inside the sandbox.
- **Egress policy (`network-policy@1`)** for Google OAuth, Antigravity APIs, `generativelanguage.googleapis.com`, and `localhost:27183` for the host `jb-ide-relayd` daemon.
- **Optional Gemini credential (`credential@1`)** (`service: google`, `GEMINI_API_KEY`, `proxyManaged: true`).
- **Startup hooks (`lifecycle@1`)** that:
  1. Link host `agy`, `uv`, `fnm`/Node, `pnpm`, and per-project `_gemini` into `/home/agent`.
  2. Configure `~/.gemini/antigravity-cli/settings.json` (`modelProvider: "gemini"` when `SBX_CRED_GOOGLE_MODE=apikey`, cleared otherwise).
  3. Register the sandbox `mcp-gateway` in `~/.gemini/config/mcp_config.json` when `MCP_GATEWAY_URL` is provided.
  4. Run the JetBrains IDE relay and background watcher to mirror any open host IDE's filtered built-in MCP server into `~/.gemini/config/mcp_config.json` under `mcpServers.jetbrains-ide`.

## Usage

Run via the host wrapper script:

```console
~/git/sbx-junie/agent-sbx.sh --agent agy
```

Or compose `antigravity-mixin` onto any v3 base workload:

```console
~/git/sbx-junie/agent-sbx.sh --agent agy --base-kit docker/sbx-kit-shell:1.0.4
```

Or invoke `sbx` directly:

```console
sbx run --kit ./common-mixin --kit ./antigravity-mixin ./kit .
```
