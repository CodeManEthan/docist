"""The local server's tools are the catalog's, bound to local paths.

The local server turns the catalog's JSON Schemas into Python signatures for
the SDK, which then writes the schemas back out; this checks that the round
trip changes nothing a client relies on: names, titles, descriptions,
annotations, required arguments and every option's schema. The app's own
suite (tests/backend/test_mcp_catalog.py) checks the catalog against the API
and that the remote binding differs from the local one only in the file
parameter.
"""
import asyncio

from mcp import Client

from docist_mcp import catalog
from docist_mcp.client import Settings
from docist_mcp.server import build_server


def _plain(schema):
    """A schema without pydantic's titles, with ``X | None`` as a type list."""
    schema = {k: v for k, v in schema.items() if k != 'title'}
    any_of = schema.pop('anyOf', None)
    if any_of:
        kinds = [branch['type'] for branch in any_of]
        schema['type'] = kinds
        for branch in any_of:
            schema.update({k: v for k, v in branch.items() if k not in ('type', 'title')})
    if 'items' in schema:
        schema['items'] = _plain(schema['items'])
    return schema


def _local_tools():
    async def go():
        async with Client(build_server(Settings(api_key='x'))) as client:
            return (await client.list_tools()).tools
    return {tool.name: tool for tool in asyncio.run(go())}


def test_local_tools_are_the_catalog():
    local = _local_tools()
    assert list(local) == [spec.name for spec in catalog.TOOLS]
    for spec in catalog.TOOLS:
        tool = local[spec.name]
        assert tool.title == spec.title
        assert tool.description == catalog.description(spec, catalog.LOCAL)
        annotations = tool.annotations.model_dump(by_alias=True, exclude_none=True,
                                                exclude={'title'})
        assert annotations == spec.annotations, spec.name
        expected = catalog.input_schema(spec, catalog.LOCAL)
        got = tool.input_schema
        assert sorted(got.get('required', [])) == sorted(expected['required'])
        assert set(got['properties']) == set(expected['properties'])
        for name, schema in expected['properties'].items():
            assert _plain(got['properties'][name]) == schema, (spec.name, name)


def test_no_operation_tool_claims_the_open_world():
    for tool in _local_tools().values():
        assert tool.annotations.open_world_hint is False
        assert tool.annotations.destructive_hint is False
        assert tool.annotations.read_only_hint is False
