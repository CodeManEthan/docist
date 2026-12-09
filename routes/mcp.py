"""The remote connector's MCP endpoint.

    POST /mcp     MCP over Streamable HTTP, stateless, JSON responses only
                  (mcp_remote/protocol.py)

Everything here is the ordinary 404 while the connector's switch is off
(``mcp_remote.gate``, the first step of the request chain), and, when the
MCP URL has a host of its own, on every other host.

The order of the checks, and what each defends:

  1. A browser ``Origin`` that is neither https nor this machine is a 403,
     so a DNS-rebinding page can't reach a local server through it.
  2. Any method but POST is a 405, before anything else: there is no
     standalone stream to open and no session to end.
  3. The caller is the connector's bearer token and nothing else
     (mcp_remote/bearer.py): never the session cookie (the request chain
     doesn't read it here), never an API key. No token is a 401 with the
     challenge that points the app at the sign-in; a bad one is a 401
     ``invalid_token``.
  4. Limits, per worker, in place of the app's per-IP POST limit (assistant
     platforms send every user's requests from a few shared addresses):
     requests with no token or a bad one count per IP, so a flood of them is
     braked; a good token counts per connection.
  5. The message itself: JSON, one message, at most MAX_BODY bytes, read
     with that cap whatever length the request declares.

CORS is open to any origin, without credentials, so browser-based apps can
connect; it exposes the challenge and the protocol headers.
"""
from urllib.parse import urlsplit

from flask import Blueprint, Response, g, jsonify, request

import mcp_remote
from mcp_remote import bearer, limits, protocol
from utils.identity import client_ip

bp = Blueprint('mcp', __name__)

_EXPOSE = 'WWW-Authenticate, MCP-Protocol-Version, Retry-After'
_ALLOW_HEADERS = ('Authorization, Content-Type, Accept, MCP-Protocol-Version, Mcp-Method, '
                  'Mcp-Name, Last-Event-ID')
_LOOPBACK = {'localhost', '127.0.0.1', '::1'}
# Every method but POST is answered here with a 405 (OPTIONS is Flask's own
# answer, for CORS preflights).
_REFUSED_METHODS = ['GET', 'DELETE', 'PUT', 'PATCH']


@bp.after_request
def _cors(response):
    if not mcp_remote.enabled() or request.endpoint != 'mcp.endpoint':
        return response     # the gate's 404, exactly as for any unknown URL
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Expose-Headers'] = _EXPOSE
    if request.method == 'OPTIONS':
        requested = request.headers.get('Access-Control-Request-Headers', '')
        extra = [h.strip() for h in requested.split(',')
                 if h.strip().lower().startswith('mcp-param-') and h.strip().isascii()
                 and len(h.strip()) <= 64]
        response.headers['Access-Control-Allow-Headers'] = ', '.join([_ALLOW_HEADERS, *extra])
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Max-Age'] = '86400'
    return response


def _json(body, status=200):
    response = jsonify(body)
    response.status_code = status
    response.headers['Cache-Control'] = 'no-store'
    return response


def _rpc_error(code, message, status):
    return _json({'jsonrpc': '2.0', 'error': {'code': code, 'message': message}}, status)


def origin_allowed(origin):
    """The transport's Origin rule against DNS rebinding: a browser page may
    call /mcp from an https origin or from this machine. A rebinding page is
    neither (it would need this host's certificate). No Origin (an app's
    server, not a browser) passes."""
    if origin is None:
        return True
    try:
        parts = urlsplit(origin)
        host = (parts.hostname or '').lower()
    except ValueError:
        return False
    if parts.scheme == 'https' and host:
        return True
    return parts.scheme == 'http' and host in _LOOPBACK


def _quoted(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'


def challenge(error=None, description=''):
    """The 401: ``WWW-Authenticate: Bearer`` naming the protected-resource
    metadata and the scope, and the error for a token that was sent."""
    params = []
    if error:
        params += [f'error={_quoted(error)}', f'error_description={_quoted(description)}']
    params += [f'resource_metadata={_quoted(mcp_remote.resource_metadata_url())}',
               f'scope={_quoted(mcp_remote.SCOPE)}']
    response = _json({'error': error or 'unauthorized',
                      'error_description': description or 'Sign in to Docist to use '
                                                          'this endpoint.'}, 401)
    response.headers['WWW-Authenticate'] = 'Bearer ' + ', '.join(params)
    return response


def _too_many(wait):
    response = _rpc_error(-32000, 'Too many requests. Try again shortly.', 429)
    response.headers['Retry-After'] = str(int(wait))
    return response


def _caller():
    """The Caller, or the refusal: a 401, or a 429 for an address over its
    limit of requests without a good token."""
    header = request.headers.get('Authorization')
    try:
        return bearer.authenticate(header), None
    except bearer.BearerError as exc:
        wait = limits.throttled('mcp_ip', client_ip())
        if wait:
            return None, _too_many(wait)
        return None, challenge(exc.error, exc.description)


@bp.route('/mcp', methods=['POST', *_REFUSED_METHODS])
def endpoint():
    if not origin_allowed(request.headers.get('Origin')):
        return _rpc_error(-32600, 'Origin not allowed.', 403)
    if request.method != 'POST':
        response = _rpc_error(-32600, 'This endpoint takes POST only: it opens no '
                                      'standalone stream and keeps no session.', 405)
        response.headers['Allow'] = 'POST, OPTIONS'
        return response

    caller, refusal = _caller()
    if refusal is not None:
        return refusal
    wait = limits.throttled('mcp_grant', caller.grant_id)
    if wait:
        return _too_many(wait)

    if 'Accept' in request.headers and not request.accept_mimetypes.accept_json:
        return _rpc_error(-32600, 'Accept must include application/json.', 406)
    if (request.content_length or 0) > protocol.MAX_BODY:
        return _rpc_error(-32600, 'Message too large.', 413)
    if request.mimetype != 'application/json':
        return _rpc_error(-32700, 'Content-Type must be application/json.', 415)
    raw = request.stream.read(protocol.MAX_BODY + 1)

    g.mcp_caller = caller
    status, body = protocol.handle(caller, raw, request.headers)
    if body is None:
        return Response(status=status)
    return _json(body, status)
