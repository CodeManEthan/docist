"""The remote MCP tools: the shared catalog, bound to /files ids.

The tools, their titles, descriptions, annotations and option schemas come
from the one catalog the local server also uses
(``integrations/mcp/src/docist_mcp/catalog.py``), loaded here by file path
because the app does not install that package. No tool is defined here
except ``docist_list_files``, which only a remote server needs: a remote
server can't read the person's disk, so files reach it through /files.
Only the file parameter differs from the local tools: a /files id
(``file_id``, ``file_ids``, or ``file_id`` in a packet's items) instead of
a local path.
"""
import importlib.util
import sys
from pathlib import Path

import mcp_remote
from mcp_remote import files as store

CATALOG_PATH = (Path(__file__).resolve().parent.parent
                / 'integrations' / 'mcp' / 'src' / 'docist_mcp' / 'catalog.py')
_CATALOG_MODULE = 'docist_remote_catalog'


def _load_catalog():
    if _CATALOG_MODULE in sys.modules:
        return sys.modules[_CATALOG_MODULE]
    spec = importlib.util.spec_from_file_location(_CATALOG_MODULE, CATALOG_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_CATALOG_MODULE] = module   # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


catalog = _load_catalog()

LIST_FILES = 'docist_list_files'
INSTRUCTIONS = catalog.INSTRUCTIONS[catalog.REMOTE]

RESULT_SCHEMA = {
    'type': 'object',
    'properties': {
        'file_id': {'type': 'string', 'description': 'Id of the result, for another tool.'},
        'name': {'type': 'string', 'description': "The result's file name."},
        'size_bytes': {'type': 'integer'},
        'pages': {'type': ['integer', 'null'], 'description': 'Pages, for a PDF result.'},
        'download_url': {'type': 'string', 'description': (
            'Where the person can download it while signed in to Docist.')},
        'summary': {'type': 'string', 'description': 'One line saying what was done.'},
        'operations_left_today': {'type': ['integer', 'null']},
    },
    'required': ['file_id', 'name', 'size_bytes', 'download_url', 'summary'],
}

LIST_SCHEMA = {
    'type': 'object',
    'properties': {
        'files': {'type': 'array', 'items': {
            'type': 'object',
            'properties': {
                'file_id': {'type': 'string'},
                'name': {'type': 'string'},
                'size_bytes': {'type': 'integer'},
                'kind': {'type': 'string', 'enum': ['upload', 'result']},
                'expires_at': {'type': 'string', 'description': 'UTC, ISO 8601.'},
            },
            'required': ['file_id', 'name', 'size_bytes', 'kind', 'expires_at'],
        }},
        'upload_url': {'type': 'string', 'description': (
            'The page where the person uploads files for these tools.')},
    },
    'required': ['files', 'upload_url'],
}

LIST_ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False}


class UnknownTool(LookupError):
    pass


def _list_files_tool():
    return {
        'name': LIST_FILES,
        'title': "List the person's Docist files",
        'description': (
            "List the files in the person's Docist account that the other tools can use: "
            'the ones they uploaded and the results of earlier calls, each with its id, '
            'name, size and when it expires. Also gives the link where the person uploads '
            'more: this server cannot read files from their computer or from this chat, '
            'so ask them to upload there and then call this again. Costs no operation.'),
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        'outputSchema': LIST_SCHEMA,
        'annotations': dict(LIST_ANNOTATIONS),
    }


def definitions():
    """Every tool, in a fixed order, as ``tools/list`` gives them."""
    tools = [_list_files_tool()]
    for spec in catalog.TOOLS:
        tools.append({
            'name': spec.name,
            'title': spec.title,
            'description': catalog.description(spec, catalog.REMOTE),
            'inputSchema': catalog.input_schema(spec, catalog.REMOTE),
            'outputSchema': RESULT_SCHEMA,
            'annotations': dict(spec.annotations),
        })
    return tools


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------
def error_result(message):
    """A tool result that tells the assistant the call failed, and why."""
    return {'content': [{'type': 'text', 'text': message}], 'isError': True}


def _iso(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


def human_size(size):
    if size < 1024:
        return f'{size} bytes'
    if size < 1024 * 1024:
        return f'{size / 1024:.1f} KB'
    return f'{size / (1024 * 1024):.1f} MB'


def upload_url():
    return mcp_remote.url('/files')


def download_url(file_id):
    return mcp_remote.url(f'/files/{file_id}')


def list_files(caller):
    """``docist_list_files``: the caller's live files and where to upload."""
    rows = store.live_files(caller.user_id)
    listed = [{'file_id': row.id, 'name': row.name, 'size_bytes': int(row.bytes),
               'kind': row.kind, 'expires_at': _iso(row.expires_at)} for row in rows]
    if listed:
        lines = [f'{len(listed)} file(s) in Docist:'] + [
            f'- {item["name"]} (id {item["file_id"]}, {human_size(item["size_bytes"])}, '
            f'{item["kind"]}, kept until {item["expires_at"]})' for item in listed]
    else:
        lines = ['No files in Docist yet.']
    lines.append(f'The person can upload files at {upload_url()} (signed in to Docist).')
    return {'content': [{'type': 'text', 'text': '\n'.join(lines)}],
            'structuredContent': {'files': listed, 'upload_url': upload_url()},
            'isError': False}


# --------------------------------------------------------------------------
# Running a tool
# --------------------------------------------------------------------------
def call(caller, name, args, protocol_version):
    """Run tool ``name`` for ``caller``; returns a CallToolResult dict.
    Raises UnknownTool for a name no tool has."""
    if name == LIST_FILES:
        if args:
            return error_result('docist_list_files takes no arguments.')
        return list_files(caller)
    spec = catalog.BY_NAME.get(name)
    if spec is None:
        raise UnknownTool(name)
    if not isinstance(args, dict):
        return error_result('Invalid arguments: send them as a JSON object.')
    try:
        catalog.validate_arguments(catalog.input_schema(spec, catalog.REMOTE), args)
    except catalog.InputError as exc:
        return error_result(f'Invalid arguments: {exc}')
    return error_result(f'{spec.title} is not available on this server yet.')
