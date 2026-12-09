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

A tool call runs the real ``/api/v1`` view in-process as the caller
(mcp_remote/inprocess.py), so it is checked, limited and counted exactly
as an API call: one operation when it succeeds, none when it fails. Its
result becomes a new file in the caller's /files store, and the reply gives
its id, name, page count and download link, plus the text itself for a
text result up to TEXT_INLINE_MAX characters. No file content travels in
arguments or results as base64.
"""
import email.message
import errno
import importlib.util
import logging
import mimetypes
import os
import sys
from pathlib import Path

import mcp_remote
from mcp_remote import files as store
from mcp_remote import inprocess
from utils import metering

log = logging.getLogger(__name__)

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
TEXT_INLINE_MAX = 60_000      # characters of a text result also given inline
TEXT_EXTENSIONS = frozenset({'.txt', '.md', '.markdown', '.csv', '.json', '.yaml', '.yml',
                             '.html', '.htm'})
BUSY = ('Another Docist tool call for this account is still running. Try again in a '
        'moment.')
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
class NoSuchFile(LookupError):
    """A file id that names no live file of the caller's."""


def _no_such_file(raw):
    shown = str(raw)[:80]
    return NoSuchFile(f'No such file: {shown!r}. Call docist_list_files for the ids of the '
                      f"person's files, or ask them to upload it at {upload_url()}.")


def _find(user_id, raw):
    """``(id, name)`` of the caller's live file ``raw``. Any other id,
    another account's included, gets the same NoSuchFile."""
    row = store.find(user_id, raw) if isinstance(raw, str) else None
    if row is None:
        raise _no_such_file(raw)
    return row.id, row.name


def _bind_files(user_id, spec, args):
    """A one- or many-file tool: ``(uploads, names, args)``, where uploads
    are ``(path, name)`` pairs in the order given."""
    file_param, _schema = catalog.file_parameter(spec, catalog.REMOTE)
    raw = args.pop(file_param)
    found = [_find(user_id, item) for item in (raw if isinstance(raw, list) else [raw])]
    return [(store.path_for(fid), name) for fid, name in found], [n for _f, n in found], args


def _bind_items(user_id, args):
    """The packet: one upload per distinct file, each under a name no other
    upload has (``scan.pdf``, ``scan-2.pdf`` for two files of one name), and
    a renamed file's items labelled with its own name. Returns ``(uploads,
    names, args)`` with ``names`` one per file item, in packet order."""
    resolved, shown = [], {}
    for raw in catalog.item_files(args, catalog.REMOTE):
        fid, name = _find(user_id, raw)
        shown.setdefault(fid, name)
        resolved.append(fid)
    distinct = list(shown)
    upload_names = dict(zip(distinct, catalog.unique_names([shown[f] for f in distinct])))
    names = [upload_names[fid] for fid in resolved]
    args = catalog.label_renamed(args, [shown[fid] for fid in resolved], names)
    return [(store.path_for(fid), upload_names[fid]) for fid in distinct], names, args


def _formats():
    from routes.api import api_formats
    return api_formats().get_json()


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
    with inprocess.account_lane(caller.user_id) as held:
        if not held:
            return error_result(BUSY)
        return _run(caller.user_id, spec, dict(args), protocol_version)


def _run(user_id, spec, args, protocol_version):
    try:
        if spec.files == catalog.ITEMS:
            uploads, names, args = _bind_items(user_id, args)
        else:
            uploads, names, args = _bind_files(user_id, spec, args)
        data, action = catalog.prepare(spec, args, names, _formats)
    except (NoSuchFile, catalog.InputError) as exc:
        return error_result(str(exc))
    refusal = store.cap_refusal(user_id)
    if refusal is not None:
        return error_result(f'{refusal} The Files page: {upload_url()}')

    try:
        with inprocess.post(user_id, spec.endpoint, spec.field, uploads, data) as answer:
            if answer.status != 200:
                return error_result(_failure_message(answer))
            server_name = _disposition_name(answer.headers) or catalog.fallback_name(spec, args)
            out_name = catalog.output_name(args.get('output_name'), server_name)

            def write(path):
                with open(path, 'wb') as out:
                    for chunk in answer.body:
                        out.write(chunk)
            try:
                row = store.add_result(user_id, out_name, write)
            except store.OwnerGone as exc:
                return error_result(str(exc))
            except OSError as exc:
                _log_file_error(spec, 'saving the result', exc)
                if answer.counted:
                    metering.refund(answer.counted)
                return error_result(_save_failed(exc))
            saved = {'id': row.id, 'name': row.name, 'size': int(row.bytes)}
            headers = answer.headers
    except OSError as exc:   # opening or reading the caller's files
        _log_file_error(spec, 'reading the files', exc)
        return error_result(_read_failed(exc))
    return _result(saved, action, headers, protocol_version)


# --------------------------------------------------------------------------
# A file that fails under a call
# --------------------------------------------------------------------------
def _log_file_error(spec, stage, exc):
    """Log a file error of a call by tool, stage and error code only: no
    path, file name or account."""
    code = errno.errorcode.get(exc.errno) or type(exc).__name__
    log.warning('connector tool %s: %s failed (%s)', spec.name, stage, code)


def _read_failed(exc):
    if isinstance(exc, FileNotFoundError):
        return ('One of the files is no longer in Docist: it was deleted or expired as the '
                'call started. Nothing was charged. Call docist_list_files for the files '
                f'there now, or ask the person to upload it again at {upload_url()}.')
    return ("Docist could not read the files for this call (a storage error on Docist's "
            'server). Nothing was charged. Try again later.')


def _save_failed(exc):
    why = ("the server's disk is full" if exc.errno == errno.ENOSPC
           else "a storage error on Docist's server")
    return (f'Docist made the result but could not save it ({why}). Nothing was charged. '
            'Try again later.')


# --------------------------------------------------------------------------
# What a call answers
# --------------------------------------------------------------------------
def _seconds_text(seconds):
    hours, rest = divmod(max(0, seconds), 3600)
    minutes = rest // 60
    return f'{hours} h {minutes} min' if hours else f'{max(1, minutes)} min'


def _failure_message(answer):
    """The API's own refusal, worded for the assistant."""
    status, headers = answer.status, answer.headers
    body = answer.json()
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
    message = email.message.Message()
    message['content-disposition'] = headers.get('Content-Disposition', '')
    return message.get_filename() or ''


def _int_header(headers, name):
    value = (headers.get(name) or '').strip()
    return int(value) if value.isdigit() else None


def _pages(path, name, headers):
    """A PDF result's page count: the API's ``X-Docist-Pages`` when it sends
    one, else counted; None for anything else."""
    pages = _int_header(headers, 'X-Docist-Pages')
    if pages is not None or not name.lower().endswith('.pdf'):
        return pages
    try:
        from pypdf import PdfReader
        return len(PdfReader(path).pages)
    except Exception:   # an unreadable count is no reason to fail the call
        return None


def _inline_text(path, name):
    """A text result's text, when it is at most TEXT_INLINE_MAX characters
    of UTF-8; else None."""
    if os.path.splitext(name)[1].lower() not in TEXT_EXTENSIONS:
        return None
    try:
        if os.path.getsize(path) > TEXT_INLINE_MAX * 4:
            return None
        with open(path, encoding='utf-8') as handle:
            text = handle.read(TEXT_INLINE_MAX + 1)
    except (OSError, UnicodeDecodeError):
        return None
    return text if len(text) <= TEXT_INLINE_MAX else None


def _result(saved, action, headers, protocol_version):
    path = store.path_for(saved['id'])
    url = download_url(saved['id'])
    pages = _pages(path, saved['name'], headers)
    remaining = _int_header(headers, 'X-Docist-Usage-Remaining')
    detail = human_size(saved['size'])
    if pages is not None:
        detail = f"{pages} page{'' if pages == 1 else 's'}, {detail}"
    summary = f"{action}: saved {saved['name']} ({detail})."
    if remaining is not None:
        summary += f' {remaining} Docist operations left today.'
    notes = (headers.get('X-Docist-Notes') or '').strip()
    if notes:
        summary += ' Note: ' + notes
    mime = mimetypes.guess_type(saved['name'])[0] or 'application/octet-stream'
    text = _inline_text(path, saved['name'])
    lines = [summary, f"File id: {saved['id']}", f'Download (signed in to Docist): {url}']
    if text is None and os.path.splitext(saved['name'])[1].lower() in TEXT_EXTENSIONS:
        lines.append(f'The text is over {TEXT_INLINE_MAX:,} characters, so it is not '
                     'shown here: the person can download it.')
    content = [{'type': 'text', 'text': '\n'.join(lines)}]
    if protocol_version >= '2025-06-18':
        content.append({'type': 'resource_link', 'uri': url, 'name': saved['name'],
                        'mimeType': mime, 'size': saved['size']})
    if text is not None:
        content.append({'type': 'resource', 'resource': {
            'uri': url, 'mimeType': mime if mime.startswith('text/') else 'text/plain',
            'text': text}})
    return {
        'content': content,
        'structuredContent': {'file_id': saved['id'], 'name': saved['name'],
                              'size_bytes': saved['size'], 'pages': pages,
                              'download_url': url, 'summary': summary,
                              'operations_left_today': remaining},
        'isError': False,
    }
