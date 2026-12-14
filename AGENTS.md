# Repository notes

## Tests

- Run Python tests in parallel with `uv run pytest` (`pyproject.toml` enables `pytest-xdist` with `-n auto`). Avoid running `python3 -m unittest` directly unless `uv` is unavailable.
- Run Go tests with `go test ./...` inside `win-bridge/`.

## Sandbox script layout

- Shared sandbox helper scripts (`agent-init.sh`, `jb-ide-relay.sh`, `jb-ide-relay-endpoint.py`) live in `common-mixin/files/home/.local/bin/`.
- Junie-only PTY filter scripts (`junie-tty-filter.sh`, `junie-tty-filter.py`) live in `junie-mixin/files/home/.local/bin/`.
- `antigravity-mixin/` and `kit/` carry no copies of these scripts.
