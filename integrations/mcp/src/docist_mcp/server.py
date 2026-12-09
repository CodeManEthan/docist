"""Docist MCP server: Docist's REST API as tools, over stdio.

Each tool takes local file paths, uploads them to Docist with the person's own
API key, and writes the result next to the first input file (never over an
existing file), returning the output path and a one-line summary.

Configuration comes from the environment:

    DOCIST_BASE_URL       the Docist server (default: the public site)
    DOCIST_API_KEY        an API key from the server's /account page
    DOCIST_TIMEOUT        seconds to wait for one call (default 180)
    DOCIST_MAX_UPLOAD_MB  refuse uploads bigger than this before sending
                          (default 50, the server's limit for every plan but
                          paid; a paid account may set 90 for merge/convert)
"""
from __future__ import annotations

import inspect
import io
import logging
import os
import zipfile
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import catalog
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
               'maxItems': 'max_length'}


def _annotation(schema: dict):
    """A pydantic-annotated Python type for one catalog JSON Schema."""
    kinds = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
    kind = next(k for k in kinds if k != 'null')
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
            output_name: str | None = None) -> ToolResult:
        files = [(field, path) for path in inputs]
        result = client.post(endpoint, files, data)
        name = catalog.output_name(output_name, result.filename or fallback)
        out = write_beside(inputs[0], name, fallback, result.content)
        detail = _human_size(len(result.content))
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

    server = MCPServer(name='docist', title='Docist', version='0.1.0',
                       instructions=INSTRUCTIONS)
    limit = settings.max_upload_bytes
    writes = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                             idempotentHint=False, openWorldHint=True)

    def make_tool(spec):
        file_param = catalog.file_parameter(spec, catalog.LOCAL)[0]

        def tool(**args) -> ToolResult:
            try:
                inputs = resolve_inputs(args.pop(file_param), max_bytes=limit)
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
                        annotations=writes)
    return server


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    build_server().run('stdio')


if __name__ == '__main__':  # pragma: no cover
    main()
