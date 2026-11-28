"""The agent tools as one MCP server (FSD TOL-001, TOL-011, TOL-013).

One server process serves ONE agent role for ONE user. Who is acting, the clock and the run are fixed when
the server starts, from the command line, never from what a model sends. The server lists only the tools
that role is allowed, and every call ends in the one `call()` of tools/base.py, so the role check, the
argument check and the user's own database session apply to every caller.

Two kinds of client use it: the agents themselves during a review (tools/mcp_client.py, in-memory transport),
and any outside MCP client through `mcp-serve` (standard input and output).

Start it with:  python -m mintvyuha.cli mcp-serve --user U --agent A [--run N] [--as-of "YYYY-MM-DD HH:MM"]
It speaks MCP over standard input and output, which is what MCP clients expect of a local server.
"""
from __future__ import annotations

import json

import anyio
import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

import mintvyuha.tools.readers  # noqa: F401  (registers the tools)
from mintvyuha.tools.base import ToolContext, call, describe


def build_server(ctx: ToolContext) -> Server:
    async def list_tools(_request, _params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(name=t["name"], description=t["description"], input_schema=t["parameters"])
            for t in describe(ctx.agent)])

    async def call_tool(_request, params: types.CallToolRequestParams) -> types.CallToolResult:
        # in a worker thread, so a long tool (a backtest takes minutes) does not stop the session's message loop
        result = await anyio.to_thread.run_sync(call, ctx, params.name, params.arguments or {})
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(result))],
                                    is_error=not result["ok"])

    return Server("mintvyuha-tools", on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(ctx: ToolContext) -> None:
    server = build_server(ctx)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
