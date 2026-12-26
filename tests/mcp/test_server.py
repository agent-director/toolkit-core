import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from fastmcp import Client

from toolkit_core.mcp.server import mcp

_PROTOCOL_VERSION = "2025-06-18"


async def test_lists_the_filesystem_tools() -> None:
    async with Client(mcp) as client:
        tools = await client.list_tools()
    assert {tool.name for tool in tools} == {"read_file", "write_file", "edit_file"}


async def test_written_file_can_be_read_back(workspace: Path) -> None:
    async with Client(mcp) as client:
        await client.call_tool("write_file", {"path": "a.txt", "content": "hello"})
        result = await client.call_tool("read_file", {"path": "a.txt"})
    assert result.data == "hello"
    assert (workspace / "a.txt").read_text() == "hello"


async def test_about_resource() -> None:
    async with Client(mcp) as client:
        contents = await client.read_resource("about://toolkit-core")
    assert contents[0].text == "Toolkit Core MCP server"


def _send(server: subprocess.Popen[str], payload: dict[str, object]) -> None:
    assert server.stdin is not None
    server.stdin.write(json.dumps({"jsonrpc": "2.0", **payload}) + "\n")
    server.stdin.flush()


def _receive(server: subprocess.Popen[str], request_id: int) -> dict[str, object]:
    """Return the reply to a request, skipping notifications the server sends first."""
    assert server.stdout is not None
    while True:
        line = server.stdout.readline()
        assert line, "the server closed stdout"
        message = json.loads(line)  # every stdout line must be a protocol message
        assert message["jsonrpc"] == "2.0"
        if message.get("id") == request_id:
            return message


def test_stdout_carries_only_protocol_messages(tmp_path: Path) -> None:
    """Run the installed `toolkit-mcp-server` command over real stdio.

    The server's stderr goes to a file, and when the test fails it is printed, so a
    crash on startup shows its traceback in the pytest report.
    """
    command = Path(sys.executable).parent / "toolkit-mcp-server"
    stderr_path = tmp_path / "server-stderr.txt"
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "a.txt").write_text("ping")
    # The tools can create this file. If it were read, the server would not start.
    (root / ".env").write_text("FASTMCP_LOG_LEVEL=invalid\n")
    environment = {**os.environ, "TOOLKIT_WORKSPACE_ROOT": str(root)}
    # Set in this process by importing the package; the server must set it itself.
    environment.pop("FASTMCP_ENV_FILE", None)
    with stderr_path.open("w") as stderr:
        server = subprocess.Popen(  # noqa: S603
            [str(command)],
            cwd=root,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
        )
        try:
            _exchange_messages(server)
        except BaseException:
            server.kill()
            server.wait()
            print(
                f"--- stderr of {command.name} ---\n{stderr_path.read_text()}",
                file=sys.stderr,
            )
            raise
        finally:
            server.kill()
            server.wait()
            if server.stdout is not None:
                server.stdout.close()


def _exchange_messages(server: subprocess.Popen[str]) -> None:
    watchdog = threading.Timer(60, server.kill)
    watchdog.start()
    try:
        _send(
            server,
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
        _receive(server, 1)
        _send(server, {"method": "notifications/initialized"})
        _send(
            server,
            {
                "id": 2,
                "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
            },
        )
        reply = _receive(server, 2)
        assert reply["result"]["content"][0]["text"] == "ping"  # type: ignore[index]
        # Closing stdin ends the server; whatever else it wrote must be protocol too.
        assert server.stdin is not None
        server.stdin.close()
        assert server.stdout is not None
        for line in server.stdout:
            assert json.loads(line)["jsonrpc"] == "2.0"
        assert server.wait(timeout=30) == 0
    finally:
        watchdog.cancel()
