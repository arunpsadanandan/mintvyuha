"""How the agents reach their tools: as an MCP client of the MCP server (FSD TOL-001).

Every tool call an agent makes in a review goes through here. It opens an MCP session to the same server
`mcp-serve` runs (tools/mcp_server.py), built for that one agent role and user, sends a standard `tools/call`
request and reads the answer back. The server runs in this process and the two ends are joined by MCP's
in-memory transport, so the messages are real MCP messages without a second process to start and watch.

Nothing about who is acting travels in the request: the user, the role, the run and the clock are fixed in
the server when it is built, from the review's own context.
"""
from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import anyio
from mcp.client import Client

from mintvyuha.tools.base import ToolContext
from mintvyuha.tools.mcp_server import build_server


async def _ask(ctx: ToolContext, name: str, args: dict) -> dict:
    async with Client(build_server(ctx)) as client:              # initialises the session, as any MCP client does
        answer = await client.call_tool(name, args)
    return json.loads(answer.content[0].text)                    # the tool's own {"ok": ..., "data" | "error": ...}


def call(ctx: ToolContext, name: str, args: dict | None = None) -> dict:
    """One tool call over MCP. Like the direct call it never raises: a transport problem is a structured failure."""
    try:
        try:
            asyncio.get_running_loop()
        except RuntimeError:                                     # the usual case: the agents are ordinary, blocking code
            result = anyio.run(_ask, ctx, name, args or {})
        else:                                                    # called from inside an event loop: use a thread of our own
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(anyio.run, _ask, ctx, name, args or {}).result()
    except Exception as problem:
        return {"ok": False, "tool": name, "transport": "mcp",
                "error": {"code": "failed", "message": f"MCP call failed: {type(problem).__name__}: {problem}"}}
    return {**result, "transport": "mcp"}
