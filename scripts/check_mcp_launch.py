"""Exercise a real MCP launch against a private, read-only test server."""

from __future__ import annotations

import asyncio
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class _Projects(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        route = urlsplit(self.path).path
        if route == "/health":
            data = {"status": "ok"}
        elif route == "/projects" and self.headers.get("Authorization") == "Bearer test-key":
            data = {"data": [{"name": "Wheel smoke project"}], "meta": {"total": 1}}
        else:
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


async def check_launch(command: str, *args: str) -> None:
    with TemporaryDirectory() as profile, ThreadingHTTPServer(("127.0.0.1", 0), _Projects) as api:
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        try:
            parameters = StdioServerParameters(
                command=command,
                args=list(args),
                env={
                    "LAB_TRACKER_BASE_URL": f"http://127.0.0.1:{api.server_port}",
                    "LAB_TRACKER_MCP_API_KEY": "test-key",
                    "LAB_TRACKER_CONFIG_DIR": profile,
                    "LAB_TRACKER_MCP_TRANSPORT": "stdio",
                },
            )
            with anyio.fail_after(30):
                async with (
                    stdio_client(parameters) as (read, write),
                    ClientSession(read, write) as session,
                ):
                    initialized = await session.initialize()
                    if initialized.serverInfo.name != "lab-tracker-mcp":
                        raise RuntimeError("Unexpected server identity")
                    tools = await session.list_tools()
                    if "lab_tracker_health" not in {tool.name for tool in tools.tools}:
                        raise RuntimeError("Health tool is missing")
                    reply = await session.call_tool("lab_tracker_list_projects", {"limit": 1})
                    payload = reply.structuredContent or {}
                    result = payload.get("result", payload)
                    if reply.isError or result.get("data") != [{"name": "Wheel smoke project"}]:
                        raise RuntimeError("MCP could not read the test project")
        finally:
            api.shutdown()
            thread.join()


if __name__ == "__main__":
    asyncio.run(check_launch(*sys.argv[1:]))
