"""MCP server for Toolkit Core."""

import os

# FastMCP reads settings from a `.env` file in the working directory when it is
# imported. The tools may be able to write that file, so it is never read. Settings
# still come from the environment.
os.environ["FASTMCP_ENV_FILE"] = os.devnull
