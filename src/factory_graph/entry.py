"""Console entry point: the MCP server starts without importing the CLI."""
from __future__ import annotations

import sys


def main() -> int:
    if sys.argv[1:2] == ["mcp"]:
        from .mcp_stdio import main as run

        return run(sys.argv[2:])
    from .cli import main as run

    return run()


if __name__ == "__main__":
    raise SystemExit(main())
