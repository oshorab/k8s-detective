"""Serve the read-only tools over MCP (stdio).

The agent starts this as a subprocess. Claude Code can use the same server:
    claude mcp add k8s-detective -- uv run --directory <repo> detective mcp
"""

from __future__ import annotations

import functools
from collections.abc import Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from detective import aws_tools, tools
from detective.config import aws_target
from detective.kubectl import KubectlError

SERVER_NAME = "k8s"


def _report_errors(func: Callable[..., str]) -> Callable[..., str]:
    """Turn expected failures into tool errors the agent can read and act on."""

    @functools.wraps(func)
    def wrapper(*args: object, **kwargs: object) -> str:
        try:
            return func(*args, **kwargs)
        except (tools.RejectedInput, KubectlError, aws_tools.AwsError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


def available_tools() -> tuple[Callable[..., str], ...]:
    """The Kubernetes tools, plus the AWS ones when an EKS cluster is configured."""
    return tools.ALL_TOOLS + (aws_tools.ALL_TOOLS if aws_target() else ())


def build_server() -> MCPServer:
    server = MCPServer(SERVER_NAME, log_level="WARNING")
    for func in available_tools():
        server.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=False)(
            _report_errors(func)
        )
    return server


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()
