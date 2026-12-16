# common-mixin

A Sandbox Kit v3 (`schemaVersion: "3"`, `kind: mixin`) overlay that stages the shared helper scripts used by [`junie-mixin`](../junie-mixin/README.md) and [`antigravity-mixin`](../antigravity-mixin/README.md) under `/usr/local/share/agent-sbx/`:

- `agent-init.sh` — links host `agy`, `junie`, `uv`, `fnm`/Node, and `pnpm` into `/home/agent/.local/bin/`, configures `.npmrc`, and links per-project `$GEMINI_HOME` / `$JUNIE_HOME` state.
- `jb-ide-relay.sh` and `jb-ide-relay-endpoint.py` — bridge open host JetBrains IDEs and their built-in MCP servers into the sandbox.
- `network-policy@1` — allows Docker Hub and GHCR container registry hosts for Testcontainers image pulls.

## Usage

Layer `common-mixin` before `junie-mixin` or `antigravity-mixin` onto [`../kit`](../kit/README.md) or another v3 base workload:

```console
sbx run --kit ./common-mixin --kit ./junie-mixin ./kit .
sbx run --kit ./common-mixin --kit ./antigravity-mixin ./kit .
```
