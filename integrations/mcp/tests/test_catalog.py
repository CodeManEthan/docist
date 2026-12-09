"""The local server and the remote endpoint expose the same tools.

Both are built from ``docist_mcp/catalog.py``. The local server turns the
catalog's JSON Schemas into Python signatures for the SDK, which then writes
the schemas back out; this checks that round trip changes nothing a client
relies on, and that the app's remote endpoint serves the catalog as is.
"""
import asyncio
import importlib.util
import sys

from mcp import Client

from docist_mcp import catalog
from docist_mcp.client import Settings
from docist_mcp.server import build_server

from conftest import REPO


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
        expected = catalog.input_schema(spec, catalog.LOCAL)
        got = tool.input_schema
        assert sorted(got.get('required', [])) == sorted(expected['required'])
        assert set(got['properties']) == set(expected['properties'])
        for name, schema in expected['properties'].items():
            assert _plain(got['properties'][name]) == schema, (spec.name, name)


def test_remote_options_are_the_local_options():
    for spec in catalog.TOOLS:
        local = catalog.input_schema(spec, catalog.LOCAL)['properties']
        remote = catalog.input_schema(spec, catalog.REMOTE)['properties']
        local.pop('paths' if spec.many else 'path')
        remote.pop('file_ids' if spec.many else 'file_id')
        assert local == remote


def test_the_app_loads_this_same_file():
    path = REPO / 'mcp_remote' / 'tools.py'
    source = path.read_text()
    assert "'integrations' / 'mcp' / 'src' / 'docist_mcp' / 'catalog.py'" in source
    spec = importlib.util.spec_from_file_location('catalog_copy', catalog.__file__)
    module = importlib.util.module_from_spec(spec)
    sys.modules['catalog_copy'] = module
    spec.loader.exec_module(module)      # stdlib only: loads without the package
    assert [t.name for t in module.TOOLS] == [t.name for t in catalog.TOOLS]


def test_validate_arguments():
    spec = catalog.BY_NAME['docist_watermark']
    schema = catalog.input_schema(spec, catalog.REMOTE)
    catalog.validate_arguments(schema, {'file_id': 'a', 'text': 'DRAFT', 'opacity': 1})
    for bad in ({'file_id': 'a'}, {'file_id': 'a', 'text': ''},
                {'file_id': 'a', 'text': 'x', 'opacity': 2},
                {'file_id': 'a', 'text': 'x', 'font_size': 0},
                {'file_id': 'a', 'text': 'x', 'opacity': True}):
        try:
            catalog.validate_arguments(schema, bad)
        except catalog.InputError:
            continue
        raise AssertionError(f'accepted {bad}')
