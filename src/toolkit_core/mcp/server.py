"""MCP server for Toolkit Core.

The server speaks the Model Context Protocol over stdio, which is how an
integration with `transport.kind: stdio` (see `definitions/integrations/`) starts
it. On stdio, stdout carries only protocol messages: never `print()` here. Write
diagnostics to stderr or use `logging`, which writes to stderr.

Add tools with `@mcp.tool` and resources with `@mcp.resource(uri)`.
"""

import sys

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp_types import CallToolRequestParams
from pydantic import ValidationError as PydanticValidationError

from toolkit_core.mcp import workspace


class _HideInvalidArguments(Middleware):
    """Report invalid arguments without repeating them, as they could hold a path."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            return await call_next(context)
        except ValidationError as error:
            raise ToolError(_describe(error.__cause__)) from None


def _describe(cause: BaseException | None) -> str:
    problems = []
    if isinstance(cause, PydanticValidationError):
        for problem in cause.errors(include_input=False, include_url=False):
            # The name of an unexpected argument is the caller's text as well.
            if problem["type"] == "unexpected_keyword_argument":
                problems.append(problem["msg"])
            else:
                problems.append(f"{problem['loc'][0]}: {problem['msg']}")
    return "Invalid arguments: " + ("; ".join(problems) or "validation failed")


# Unexpected errors reach the client without their text, which could hold a path.
mcp = FastMCP(
    "toolkit-core", mask_error_details=True, middleware=[_HideInvalidArguments()]
)


@mcp.tool
def read_file(path: str) -> str:
    """Return the content of a UTF-8 text file of at most 1 MiB.

    `path` is relative to the workspace.
    """
    return workspace.read(path)


@mcp.tool
def write_file(path: str, content: str) -> str:
    """Create a text file, or replace all of its content, with at most 1 MiB.

    `path` is relative to the workspace, and its directory must exist.
    """
    return f"Wrote {workspace.write(path, content)} bytes."


@mcp.tool
def edit_file(path: str, old_string: str, new_string: str) -> str:
    """Replace the one exact occurrence of `old_string` in a file with `new_string`.

    Fails when `old_string` occurs nowhere or more than once; add surrounding text to
    make it unique. `path` is relative to the workspace, and the file may be at most
    1 MiB before and after the edit.
    """
    size = workspace.edit(path, old_string, new_string)
    return f"Edited the file; it now has {size} bytes."


@mcp.resource("about://toolkit-core")
def about() -> str:
    """Describe this server."""
    return "Toolkit Core MCP server"


def main() -> None:
    """Run the server over stdio. This is the `toolkit-mcp-server` command."""
    try:
        workspace.open_workspace()
    except ToolError as error:
        sys.exit(str(error))
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
