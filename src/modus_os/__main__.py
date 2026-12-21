"""Module runner for `python -m modus_os`."""

import sys

from modus_light.cli import main

_SUBCOMMANDS = {
    "demo",
    "benchmark",
    "audit",
    "info",
    "tokens",
    "shield",
    "status",
    "run",
    "worker",
    "serve",
    "agent",
    "mcp-serve",
    "approvals",
    "--version",
}

if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0] in _SUBCOMMANDS:
        raise SystemExit(main(argv))
    raise SystemExit(main(["serve", *argv]))
