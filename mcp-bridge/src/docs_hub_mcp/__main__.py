"""Allow `python3 -m docs_hub_mcp` execution."""

from __future__ import annotations

from docs_hub_mcp.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
