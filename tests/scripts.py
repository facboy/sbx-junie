"""The repository's scripts, loaded as modules.

None of the three scripts is importable by name: the daemon has no `.py` suffix, and
the endpoint and the filter are shipped as files the mixins copy into place. The flag
below keeps loading them from writing bytecode beside them, which would land in
`common-mixin/files/home/.local/bin/` or `junie-mixin/files/home/.local/bin/`. It
is set too late to keep bytecode out of `tests/` itself, which is why the test command
runs Python with `-B`.
"""
import importlib.machinery
import importlib.util
import pathlib
import sys

sys.dont_write_bytecode = True

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMMON_BIN = ROOT / "common-mixin" / "files" / "home" / ".local" / "bin"
JUNIE_BIN = ROOT / "junie-mixin" / "files" / "home" / ".local" / "bin"


def load(name, path):
    """The module `path` defines, registered as `name`."""
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


relayd = load("jb_ide_relayd", ROOT / "bin" / "jb-ide-relayd")
endpoint = load("jb_ide_relay_endpoint", COMMON_BIN / "jb-ide-relay-endpoint.py")
tty_filter = load("junie_tty_filter", JUNIE_BIN / "junie-tty-filter.py")
