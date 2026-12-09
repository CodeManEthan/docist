"""MCP over Streamable HTTP, stateless, for both protocol eras.

Built to the MCP specification revision 2026-07-28 and, for clients that
still open with an ``initialize`` handshake, to revisions 2025-11-25,
2025-06-18 and 2025-03-26 (a "dual-era" server in the spec's words).

Every request is one HTTP POST carrying one JSON-RPC message and is answered
with one JSON object (``Content-Type: application/json``); the server never
opens an SSE stream, never sends requests of its own and keeps no session:

  * modern requests (``_meta["io.modelcontextprotocol/protocolVersion"]``)
    are checked against the ``MCP-Protocol-Version``, ``Mcp-Method`` and
    ``Mcp-Name`` headers (400 with ``HeaderMismatch`` -32020 on a mismatch,
    400 with ``UnsupportedProtocolVersion`` -32022 for a version it doesn't
    speak) and served statelessly; ``server/discover`` is implemented;
  * an ``initialize`` request selects the legacy era. The server assigns no
    ``Mcp-Session-Id`` (optional in those revisions), so a client sends none
    and later requests need only their ``MCP-Protocol-Version`` header
    (absent means 2025-03-26, as the spec allows);
  * notifications are accepted with 202 and no body.

GET and DELETE on the endpoint answer 405: there is no standalone stream and
no session to end. Authentication, the Origin check and the request limits
happen before any of this, in the route (routes/mcp.py).
"""
import base64
import binascii
import json

from mcp_remote import tools

MODERN_VERSIONS = ('2026-07-28',)
LEGACY_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26')   # newest first
DEFAULT_LEGACY = '2025-03-26'
SERVER_INFO = {'name': 'docist', 'title': 'Docist', 'version': '1.0.0'}
TOOLS_TTL_MS = 60 * 60 * 1000

META_VERSION = 'io.modelcontextprotocol/protocolVersion'
META_SERVER = 'io.modelcontextprotocol/serverInfo'

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022

MAX_BODY = 1024 * 1024


class RpcError(Exception):
    def __init__(self, code, message, status=200, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.data = data


def _error_body(msg_id, exc):
    error = {'code': exc.code, 'message': exc.message}
    if exc.data is not None:
        error['data'] = exc.data
    body = {'jsonrpc': '2.0', 'error': error}
    if msg_id is not None:
        body['id'] = msg_id
    return body


def _decode_header(value):
    """A header value, with the ``=?base64?...?=`` encoding undone."""
    if value is not None and value.startswith('=?base64?') and value.endswith('?='):
        try:
            return base64.b64decode(value[len('=?base64?'):-2], validate=True).decode('utf-8')
        except (binascii.Error, UnicodeDecodeError):
            raise RpcError(HEADER_MISMATCH, 'Header mismatch: a base64-encoded header value '
                                             'could not be decoded.', 400) from None
    return value


def _check_modern_headers(version, method, params, headers):
    header_version = headers.get('MCP-Protocol-Version')
    if header_version is None:
        raise RpcError(HEADER_MISMATCH, 'Header mismatch: MCP-Protocol-Version header is '
                                         'missing.', 400)
    if header_version != version:
        raise RpcError(HEADER_MISMATCH, f'Header mismatch: MCP-Protocol-Version header '
                                         f'{header_version!r} does not match the body '
                                         f'{version!r}.', 400)
    if version not in MODERN_VERSIONS:
        raise RpcError(UNSUPPORTED_VERSION, 'Unsupported protocol version', 400,
                       data={'supported': [*MODERN_VERSIONS, *LEGACY_VERSIONS],
                             'requested': version})
    header_method = headers.get('Mcp-Method')
    if header_method != method:
        raise RpcError(HEADER_MISMATCH, f'Header mismatch: Mcp-Method header '
                                         f'{header_method!r} does not match the body '
                                         f'{method!r}.', 400)
    if method in ('tools/call', 'resources/read', 'prompts/get'):
        body_name = params.get('name') if method != 'resources/read' else params.get('uri')
        header_name = _decode_header(headers.get('Mcp-Name'))
        if header_name is None or header_name != body_name:
            raise RpcError(HEADER_MISMATCH, 'Header mismatch: Mcp-Name header does not '
                                             'match the body.', 400)


def _legacy_version(headers):
    version = headers.get('MCP-Protocol-Version')
    if version is None:
        return DEFAULT_LEGACY
    if version not in LEGACY_VERSIONS:
        raise RpcError(INVALID_REQUEST, f'Unsupported MCP-Protocol-Version {version!r}. '
                                         'Supported: ' + ', '.join(
                                             [*MODERN_VERSIONS, *LEGACY_VERSIONS]) + '.',
                       400, data={'supported': [*MODERN_VERSIONS, *LEGACY_VERSIONS],
                                  'requested': version})
    return version


def _initialize(params):
    requested = params.get('protocolVersion')
    version = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
    return {
        'protocolVersion': version,
        'capabilities': {'tools': {'listChanged': False}},
        'serverInfo': SERVER_INFO,
        'instructions': tools.catalog.INSTRUCTIONS[tools.catalog.REMOTE],
    }


def _discover():
    return {
        'supportedVersions': [*MODERN_VERSIONS, *LEGACY_VERSIONS],
        'capabilities': {'tools': {'listChanged': False}},
        'instructions': tools.catalog.INSTRUCTIONS[tools.catalog.REMOTE],
        'ttlMs': TOOLS_TTL_MS,
        'cacheScope': 'public',
    }


def _call(caller, params, version):
    name = params.get('name')
    arguments = params.get('arguments', {})
    if not isinstance(name, str):
        raise RpcError(INVALID_PARAMS, 'tools/call needs a tool name.')
    if arguments is None:
        arguments = {}
    try:
        return tools.call(caller, name, arguments, version)
    except tools.UnknownTool:
        raise RpcError(INVALID_PARAMS, f'Unknown tool: {name}') from None


def _dispatch(caller, method, params, version, modern):
    if method == 'tools/list':
        result = {'tools': tools.definitions()}
        if modern:
            result.update(ttlMs=TOOLS_TTL_MS, cacheScope='public')
        return result
    if method == 'tools/call':
        return _call(caller, params, version)
    if method == 'server/discover':
        return _discover()
    if method == 'ping' and not modern:
        return {}
    raise RpcError(METHOD_NOT_FOUND, f'Method not found: {method}', 404 if modern else 200)


def handle(caller, raw, headers):
    """Answer one POSTed message for ``caller`` (mcp_remote.bearer.Caller).
    Returns ``(status, body or None)``; None means 202 with no body."""
    if raw is not None and len(raw) > MAX_BODY:
        return 413, _error_body(None, RpcError(INVALID_REQUEST, 'Message too large.'))
    try:
        message = json.loads(raw or b'')
    except ValueError:
        return 400, _error_body(None, RpcError(PARSE_ERROR, 'Parse error: the body is not '
                                                            'JSON.'))
    if isinstance(message, list):
        return 400, _error_body(None, RpcError(INVALID_REQUEST, 'Send one JSON-RPC message '
                                                                'per request; batches are '
                                                                'not supported.'))
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        return 400, _error_body(None, RpcError(INVALID_REQUEST, 'Not a JSON-RPC 2.0 '
                                                                'message.'))
    if 'method' not in message:
        if 'id' in message and ('result' in message or 'error' in message):
            return 202, None     # a response; this server never asks for one
        return 400, _error_body(None, RpcError(INVALID_REQUEST, 'Invalid request.'))
    if 'id' not in message:
        return 202, None         # a notification

    msg_id = message['id']
    method = message['method']
    params = message.get('params', {})
    if params is None:
        params = {}
    if not isinstance(method, str) or not isinstance(params, dict) or not isinstance(
            msg_id, (str, int)) or isinstance(msg_id, bool):
        return 400, _error_body(None, RpcError(INVALID_REQUEST, 'Invalid request.'))

    meta = params.get('_meta')
    modern_version = meta.get(META_VERSION) if isinstance(meta, dict) else None
    try:
        if method == 'initialize':
            result = _initialize(params)
        elif modern_version is not None:
            _check_modern_headers(modern_version, method, params, headers)
            result = _dispatch(caller, method, params, modern_version, True)
            result = {'resultType': 'complete', **result}
            result.setdefault('_meta', {})[META_SERVER] = SERVER_INFO
        else:
            version = _legacy_version(headers)
            result = _dispatch(caller, method, params, version, False)
    except RpcError as exc:
        return exc.status, _error_body(msg_id, exc)
    return 200, {'jsonrpc': '2.0', 'id': msg_id, 'result': result}
