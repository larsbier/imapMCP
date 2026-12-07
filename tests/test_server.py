import asyncio
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_stdio_roundtrip_without_credentials():
    async def run():
        # Explicit empty password prevents inherited real configuration being used.
        params = StdioServerParameters(command=sys.executable, args=['-m', 'imap_mcp.server'],
                                       env={**os.environ, 'IMAP_PASSWORD': ''})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                assert {t.name for t in result.tools} == {
                    'list_folders', 'search_messages', 'fetch_message', 'list_attachments', 'fetch_attachment'}
                assert all(t.annotations.readOnlyHint for t in result.tools)
                error = await session.call_tool('list_folders', {})
                assert error.isError
                assert 'configuration' in error.content[0].text
    asyncio.run(asyncio.wait_for(run(), timeout=20))
