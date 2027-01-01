"""FastMCP server entry point for Kubernetes / Kuboard."""

from __future__ import annotations

import logging
import sys

from mcp.server.fastmcp import FastMCP

from .client import KubernetesClient
from .config import ConnectionRegistry
from .tools import register_tools

logger = logging.getLogger("kubernetes_mcp")


def create_server(registry: ConnectionRegistry | None = None) -> FastMCP:
    registry = registry or ConnectionRegistry.from_env()
    mcp = FastMCP("kubernetes-mcp")
    clients: dict[str, KubernetesClient] = {}
    register_tools(mcp, registry, clients)
    return mcp


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    server = create_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
