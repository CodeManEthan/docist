"""Docist MCP server: Docist's REST API as tools, over stdio.

Every tool comes from the catalog (``catalog.py``); this server defines none
of its own. It binds each tool's files to local paths: a tool reads the paths
it is given, uploads them to Docist, and writes the result next to the first
input file (never over an existing file), returning the output path and a
one-line summary. A packet's file items each name a path; each distinct file
is uploaded once, and files of one name from different folders get distinct
upload names (``scan.pdf``, ``scan-2.pdf``).

Configuration comes from the environment:

    DOCIST_SERVER_URL  the Docist server (default https://docist.app)
    DOCIST_API_KEY     an API key from the server's /account page; without
                       one, calls go keyless and work where the server allows
                       them, at its guest limit
    DOCIST_TIMEOUT     seconds to wait for one call (default 180)

It keeps no upload limit of its own: the server's 413 decides.
"""
from __future__ import annotations

import inspect
import io
import logging
import os
import zipfile
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import __version__, catalog
from .catalog import InputError
from .client import DocistClient, DocistError, Settings
from .files import resolve_inputs, write_beside

log = logging.getLogger('docist_mcp')

INSTRUCTIONS = catalog.INSTRUCTIONS[catalog.LOCAL]


class ToolResult(BaseModel):
    output_path: str = Field(description='Absolute path of the file Docist wrote.')
    summary: str = Field(description='One line saying what was done.')


def _human_size(size: int) -> str:
    for unit in ('bytes', 'KB', 'MB'):
        if size < 1024 or unit == 'MB':
            return f'{size} {unit}' if unit == 'bytes' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} MB'  # pragma: no cover


_PY_TYPES = {'string': str, 'boolean': bool, 'integer': int, 'number': float,
             'array': list[str]}
_FIELD_KEYS = {'minimum': 'ge', 'maximum': 'le', 'exclusiveMinimum': 'gt',
               'minLength': 'min_length', 'minItems': 'min_length',
               'maxItems': 'max_length', 'pattern': 'pattern'}


def _as_published(schema: dict):
    """A ``json_schema_extra`` that makes the published schema ``schema``."""
    def replace(published: dict) -> None:
        published.clear()
        published.update(schema)
    return replace


def _annotation(schema: dict):
    """A pydantic-annotated Python type for one catalog JSON Schema."""
    kinds = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
    kind = next(k for k in kinds if k != 'null')
    if kind == 'array' and schema['items'].get('type') == 'object':
        # Nested objects (a packet's sections): pydantic would publish them
        # as $defs, so the catalog's schema is published as is, and the
        # catalog's own validator checks a call against it.
        return Annotated[list[dict[str, Any]],
                         Field(description=schema.get('description'),
                               json_schema_extra=_as_published(schema))]
    if 'enum' in schema:
        py_type = Literal[tuple(schema['enum'])]
    else:
        py_type = _PY_TYPES[kind]
    if 'null' in kinds:
        py_type = py_type | None
    extra = {_FIELD_KEYS[key]: value for key, value in schema.items() if key in _FIELD_KEYS}
    return Annotated[py_type, Field(description=schema.get('description'), **extra)]


def _signature(spec) -> inspect.Signature:
    """The tool function's signature, built from the catalog's input schema."""
    schema = catalog.input_schema(spec, catalog.LOCAL)
    required = set(schema['required'])
    params = []
    for name, prop in schema['properties'].items():
        default = inspect.Parameter.empty if name in required else prop.get('default')
        params.append(inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY,
                                        annotation=_annotation(prop), default=default))
    return inspect.Signature(params, return_annotation=ToolResult)


def build_server(settings: Settings | None = None, transport=None) -> MCPServer:
    settings = settings or Settings.from_env()
    client = DocistClient(settings, transport=transport)
    formats_cache: dict = {}

    def formats() -> dict:
        if not formats_cache:
            formats_cache.update(client.formats())
        return formats_cache

    def run(action: str, endpoint: str, inputs: list[str], data: dict,
            field: str = 'file', fallback: str = 'result.pdf',
            output_name: str | None = None, uploads: list[tuple] | None = None) -> ToolResult:
        files = uploads if uploads is not None else [(field, path) for path in inputs]
        result = client.post(endpoint, files, data)
        name = catalog.output_name(output_name, result.filename or fallback)
        out = write_beside(inputs[0], name, fallback, result.content)
        detail = _human_size(len(result.content))
        if result.pages is not None:
            detail = f"{result.pages} page{'' if result.pages == 1 else 's'}, {detail}"
        if out.endswith('.zip'):
            try:
                with zipfile.ZipFile(io.BytesIO(result.content)) as zf:
                    detail = f'{len(zf.namelist())} files, {detail}'
            except zipfile.BadZipFile:
                pass
        summary = f'{action}: wrote {os.path.basename(out)} ({detail}).'
        if result.remaining is not None:
            summary += f' {result.remaining} Docist operations left today.'
        if result.notes:
            summary += ' Note: ' + ' '.join(result.notes)
        return ToolResult(output_path=out, summary=summary)

    server = MCPServer(name='docist', title='Docist', version=__version__,
                       instructions=INSTRUCTIONS)

    def bind_items(spec, file_param, file_schema, args):
        """An items tool's call: one upload per distinct file, each under a
        name no other upload has, and the form naming them."""
        catalog.validate_arguments({'properties': {file_param: file_schema}},
                                   {file_param: args[file_param]})
        resolved = resolve_inputs(catalog.item_files(args, catalog.LOCAL))
        inputs = list(dict.fromkeys(resolved))    # a file two items name: one upload
        upload_names = dict(zip(inputs, catalog.unique_names(
            [os.path.basename(path) for path in inputs])))
        names = [upload_names[p] for p in resolved]
        # A renamed twin keeps its own name as its label.
        args = catalog.label_renamed(args, [os.path.basename(p) for p in resolved], names)
        data, action = catalog.prepare(spec, args, names, formats)
        uploads = [(spec.field, path, upload_names[path]) for path in inputs]
        return run(action, spec.endpoint, inputs, data, fallback=catalog.fallback_name(spec, args),
                   output_name=args.get('output_name'), uploads=uploads)

    def make_tool(spec):
        file_param, file_schema = catalog.file_parameter(spec, catalog.LOCAL)

        def tool(**args) -> ToolResult:
            try:
                if spec.files == catalog.ITEMS:
                    return bind_items(spec, file_param, file_schema, args)
                inputs = resolve_inputs(args.pop(file_param))
                data, action = catalog.prepare(spec, args, inputs, formats)
                return run(action, spec.endpoint, inputs, data, field=spec.field,
                           fallback=catalog.fallback_name(spec, args),
                           output_name=args.get('output_name'))
            except (DocistError, InputError) as exc:
                # A message the model can act on, with the API key hidden.
                raise ToolError(client.scrub(str(exc))) from None

        tool.__name__ = spec.name
        tool.__signature__ = _signature(spec)
        return tool

    for spec in catalog.TOOLS:
        server.add_tool(make_tool(spec), name=spec.name, title=spec.title,
                        description=catalog.description(spec, catalog.LOCAL),
                        annotations=ToolAnnotations(**spec.annotations))
    return server


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    build_server().run('stdio')


if __name__ == '__main__':  # pragma: no cover
    main()
