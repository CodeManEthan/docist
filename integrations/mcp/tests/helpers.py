"""Calling tools through the MCP SDK's in-process client."""
import asyncio

from mcp import Client


def call(server, name, arguments):
    """Call one tool through the SDK's client; returns the CallToolResult."""
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, arguments)
    return asyncio.run(go())


def error_text(result):
    assert result.is_error, f'expected an error, got {result}'
    return ' '.join(getattr(block, 'text', '') for block in result.content)
