"""The remote MCP tools: the shared catalog, run as the signed-in person.

The tools, their descriptions and their option schemas come from the same
catalog the local stdio server uses (``integrations/mcp/src/docist_mcp/
catalog.py``, loaded here by path because the app doesn't install that
package). Only the file parameter differs: a file id instead of a local path.

A tool call runs through the very same ``/api/v1`` view an API call does, as
an in-process request (``_call_api``) whose WSGI environ names the user (see
utils/identity.py). So the upload checks, the per-tier body limit, the job
limits and, above all, the daily limit apply exactly as they do to an API
call: one successful call is one operation, counted for that user, and a
call at the limit is refused with the API's own message. The result is kept
as one of the person's files (``files.py``) and returned as a download link
that works only for them.
"""
import functools
import importlib.util
import io
import json
import mimetypes
import sys
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path

from flask import Flask, current_app, request
from werkzeug.datastructures import MultiDict
from werkzeug.test import EnvironBuilder, run_wsgi_app

import mcp_remote
from mcp_remote import files as store
from utils.identity import INTERNAL_USER_KEY

CATALOG_PATH = (Path(__file__).resolve().parent.parent
                / 'integrations' / 'mcp' / 'src' / 'docist_mcp' / 'catalog.py')
TEXT_INLINE_MAX = 200 * 1024   # a text result this small is also returned inline


def _load_catalog():
    name = 'docist_tool_catalog'
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, CATALOG_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module   # dataclasses look their module up while building
    spec.loader.exec_module(module)
    return module


catalog = _load_catalog()

LIST_FILES = 'docist_list_files'

RESULT_SCHEMA = {
    'type': 'object',
    'properties': {
        'file_id': {'type': 'string', 'description': 'Id of the result, for another tool.'},
        'name': {'type': 'string', 'description': "The result's file name."},
        'size_bytes': {'type': 'integer'},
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
                'expires_at': {'type': 'string', 'description': 'UTC, ISO 8601.'},
            },
            'required': ['file_id', 'name', 'size_bytes', 'expires_at'],
        }},
        'upload_url': {'type': 'string', 'description': (
            'The page where the person uploads files for these tools.')},
    },
    'required': ['files', 'upload_url'],
}

_WRITES = {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False,
           'openWorldHint': False}


class UnknownTool(LookupError):
    pass


def _list_files_tool():
    return {
        'name': LIST_FILES,
        'title': "List the person's Docist files",
        'description': (
            "List the files in the person's Docist account that the other tools can use: "
            'the ones they uploaded and the results of earlier calls, each with its id, '
            'name, size and expiry (files are kept for 24 hours). Also gives the link '
            'where the person uploads more: a remote server cannot read files from their '
            'computer or from this chat, so ask them to upload there and then call this '
            'again. Costs no operation.'),
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        'outputSchema': LIST_SCHEMA,
        'annotations': {'readOnlyHint': True, 'destructiveHint': False,
                        'idempotentHint': True, 'openWorldHint': False},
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
            'annotations': dict(_WRITES),
        })
    return tools


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------
def _error(message):
    return {'content': [{'type': 'text', 'text': message}], 'isError': True}


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def download_url(info):
    return mcp_remote.url(f'/files/{info.id}')


def _human_size(size):
    for unit in ('bytes', 'KB', 'MB'):
        if size < 1024 or unit == 'MB':
            return f'{size} {unit}' if unit == 'bytes' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} MB'  # pragma: no cover


def list_files(user):
    infos = store.list_files(user)
    upload = mcp_remote.url('/files')
    listed = [{'file_id': info.id, 'name': info.name, 'size_bytes': info.size,
               'expires_at': _iso(info.expires_at)} for info in infos]
    if infos:
        lines = [f'{len(infos)} file(s) in Docist:'] + [
            f'- {item["name"]} (id {item["file_id"]}, {_human_size(item["size_bytes"])}, '
            f'kept until {item["expires_at"]})' for item in listed]
    else:
        lines = ['No files in Docist yet.']
    lines.append(f'The person can upload files at {upload} (signed in to Docist).')
    content = [{'type': 'text', 'text': '\n'.join(lines)}]
    return {'content': content, 'structuredContent': {'files': listed, 'upload_url': upload},
            'isError': False}


# --------------------------------------------------------------------------
# Running a tool
# --------------------------------------------------------------------------
def _form_value(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


def _call_api(user, endpoint, field, inputs, data):
    """POST to ``endpoint`` in-process as ``user``; returns (status, headers,
    body chunks). ``inputs`` are (path, name) pairs."""
    app = current_app._get_current_object()
    handles = []
    form = MultiDict()
    try:
        for key, value in data.items():
            if value is not None:
                form.add(key, _form_value(value))
        for path, name in inputs:
            handle = open(path, 'rb')
            handles.append(handle)
            form.add(field, (handle, name, 'application/octet-stream'))
        builder = EnvironBuilder(
            path=endpoint, method='POST', data=form, base_url=mcp_remote.public_base(),
            environ_base={'REMOTE_ADDR': request.remote_addr or '127.0.0.1',
                          INTERNAL_USER_KEY: user.id})
        try:
            environ = builder.get_environ()
        finally:
            builder.close()
        # A fresh app context: the inner request gets its own ``g`` and its
        # own database session, and commits its usage count itself. The body
        # is a file handle send_file opened; reading it needs no context.
        with app.app_context():
            body, status, headers = run_wsgi_app(functools.partial(Flask.wsgi_app, app),
                                                 environ)
        return int(str(status).split()[0]), headers, body
    finally:
        for handle in handles:
            handle.close()


def _json_error(chunks):
    try:
        body = json.loads(b''.join(chunks) or b'{}')
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _seconds_text(seconds):
    hours, rest = divmod(max(0, seconds), 3600)
    minutes = rest // 60
    return f'{hours} h {minutes} min' if hours else f'{max(1, minutes)} min'


def _failure_message(status, headers, chunks):
    body = _json_error(chunks)
    message = str(body.get('error') or '').strip()
    if status == 429 and body.get('code') == 'daily_limit':
        retry = headers.get('Retry-After')
        text = 'Daily limit reached. ' + (message or "You've used today's Docist operations.")
        if retry and retry.isdigit():
            text += f' Operations reset at midnight UTC (in {_seconds_text(int(retry))}).'
        return text
    if status == 413:
        return 'File too large: ' + (message or 'the files are over the upload limit.') + (
            ' Send fewer or smaller files, or compress the PDFs first.')
    if status >= 500:
        return (message or 'Docist had a server error.') + f' (HTTP {status}.) Try again later.'
    return message or f'Docist refused the request (HTTP {status}).'


def _disposition_name(headers):
    raw = headers.get('Content-Disposition', '')
    message = Message()
    message['content-disposition'] = raw
    return message.get_filename() or ''


def call(user, name, args, protocol_version):
    """Run tool ``name`` for ``user``; returns a CallToolResult dict. Raises
    UnknownTool for a name no tool has."""
    if name == LIST_FILES:
        if args:
            return _error('docist_list_files takes no arguments.')
        return list_files(user)
    spec = catalog.BY_NAME.get(name)
    if spec is None:
        raise UnknownTool(name)
    schema = catalog.input_schema(spec, catalog.REMOTE)
    try:
        catalog.validate_arguments(schema, args)
    except catalog.InputError as exc:
        return _error(f'Invalid arguments: {exc}')

    args = dict(args)
    file_param = 'file_ids' if spec.many else 'file_id'
    ids = args.pop(file_param)
    ids = ids if isinstance(ids, list) else [ids]
    try:
        infos = [store.find(user, file_id) for file_id in ids]
        if len(store.list_files(user)) >= store.MAX_FILES:
            raise store.FileError(f'You already have {store.MAX_FILES} files in Docist. '
                                  'Delete some on the Files page first.')
        data, action = catalog.prepare(spec, args, [info.name for info in infos], _formats)
    except (store.FileError, catalog.InputError) as exc:
        return _error(str(exc))

    status, headers, body = _call_api(user, spec.endpoint, spec.field,
                                      [(store.path_of(info), info.name) for info in infos],
                                      data)
    try:
        if status != 200:
            return _error(_failure_message(status, headers, list(body)))
        server_name = _disposition_name(headers) or catalog.fallback_name(spec, args)
        out_name = catalog.output_name(args.get('output_name'), server_name)
        info = store.save_result(user, out_name, body)
    finally:
        getattr(body, 'close', lambda: None)()
    return _result(info, action, headers, protocol_version)


def _formats():
    from routes.api import api_formats
    return api_formats().get_json()


def _result(info, action, headers, protocol_version):
    remaining = headers.get('X-Docist-Usage-Remaining')
    remaining = int(remaining) if remaining and remaining.isdigit() else None
    url = download_url(info)
    detail = _human_size(info.size)
    summary = f'{action}: saved {info.name} ({detail}).'
    if remaining is not None:
        summary += f' {remaining} Docist operations left today.'
    notes = (headers.get('X-Docist-Notes') or '').strip()
    if notes:
        summary += ' Note: ' + notes
    mime = mimetypes.guess_type(info.name)[0] or 'application/octet-stream'
    content = [{'type': 'text', 'text': (
        f'{summary}\nFile id: {info.id}\nDownload (signed in to Docist): {url}')}]
    if protocol_version >= '2025-06-18':
        content.append({'type': 'resource_link', 'uri': url, 'name': info.name,
                        'mimeType': mime, 'size': info.size})
    if mime == 'text/plain' and info.size <= TEXT_INLINE_MAX:
        with io.open(store.path_of(info), encoding='utf-8', errors='replace') as handle:
            text = handle.read()
        content.append({'type': 'resource', 'resource': {'uri': url, 'mimeType': mime,
                                                         'text': text}})
    return {
        'content': content,
        'structuredContent': {'file_id': info.id, 'name': info.name, 'size_bytes': info.size,
                              'download_url': url, 'summary': summary,
                              'operations_left_today': remaining},
        'isError': False,
    }
