"""The server over real stdio, launched the way Claude Code or Claude Desktop
launches it: a child process, configured only through its environment."""
import asyncio
import sys
import tempfile

from mcp import Client, StdioServerParameters, stdio_client
from pypdf import PdfReader

from test_tools import TOOL_NAMES


def test_lists_tools_and_completes_a_call_over_stdio(docist, samples):
    key = docist['keys']['good']
    params = StdioServerParameters(
        command=sys.executable,
        args=['-m', 'docist_mcp'],
        # The app's own DOCIST_BASE_URL and DOCIST_MAX_UPLOAD_MB, pointing
        # nowhere and far too small, must change nothing.
        env={'DOCIST_SERVER_URL': docist['url'], 'DOCIST_API_KEY': key,
             'DOCIST_BASE_URL': 'http://127.0.0.1:9', 'DOCIST_MAX_UPLOAD_MB': '0.0001'},
    )
    report = samples['sample-report.pdf']

    with tempfile.TemporaryFile(mode='w+') as errlog:
        async def go():
            async with Client(stdio_client(params, errlog=errlog)) as client:
                tools = (await client.list_tools()).tools
                result = await client.call_tool(
                    'docist_extract_pages', {'path': str(report), 'ranges': '1'})
                failed = await client.call_tool(
                    'docist_extract_pages', {'path': str(report), 'ranges': '99'})
                return tools, result, failed

        tools, result, failed = asyncio.run(go())
        errlog.seek(0)
        stderr = errlog.read()

    assert {t.name for t in tools} == TOOL_NAMES
    assert not result.is_error
    out = result.structured_content['output_path']
    assert out == str(report.parent / 'sample-report_extracted.pdf')
    assert len(PdfReader(out).pages) == 1
    assert 'Extracted pages 1' in result.structured_content['summary']

    assert failed.is_error
    for block in list(result.content) + list(failed.content):
        assert key not in getattr(block, 'text', '')
    assert key not in stderr
