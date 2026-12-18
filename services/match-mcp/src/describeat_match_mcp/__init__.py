"""An MCP server for the DescribeAT catalogue and matcher.

The tools are coarse and stable on purpose, so that the matcher
underneath can change without breaking the clients that call it.
"""

from .server import build_server, server_from_environment

__all__ = ["build_server", "server_from_environment"]
__version__ = "0.1.0"
