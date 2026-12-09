"""The remote MCP endpoint and the OAuth endpoints apps call.

    POST /mcp                                     MCP, Streamable HTTP (mcp_remote/protocol.py)
    GET  /.well-known/oauth-protected-resource[/mcp]   RFC 9728 metadata
    GET  /.well-known/oauth-authorization-server       RFC 8414 metadata
    POST /oauth/register                          RFC 7591 dynamic client registration
    POST /oauth/token                             code and refresh-token grants
    POST /oauth/revoke                            RFC 7009 revocation

All of it answers 404 unless DOCIST_MCP_REMOTE is on (mcp_remote.gate). No
route here reads the session cookie or expects a CSRF token: the MCP
endpoint authenticates by bearer token only, and the OAuth endpoints by
client credentials. That is also why CORS is open to any origin, without
credentials, so browser-based MCP clients can connect. The consent page,
which does use the cookie, is in routes/connect.py.

Every URL these documents hold is built from DOCIST_BASE_URL, never from the
request, so the issuer and the resource are the public ones exactly however
many proxies sit in front. Metadata is served directly, never redirected.
"""
from urllib.parse import urlsplit

from flask import Blueprint, Response, g, jsonify, request

import mcp_remote
from mcp_remote import oauth, protocol
from utils.identity import client_ip

bp = Blueprint('mcp', __name__)

_EXPOSE = ('WWW-Authenticate, Mcp-Session-Id, MCP-Protocol-Version, Retry-After, '
           'X-Docist-Usage-Limit, X-Docist-Usage-Remaining')
_ALLOW_HEADERS = ('Authorization, Content-Type, Accept, MCP-Protocol-Version, Mcp-Session-Id, '
                  'Mcp-Method, Mcp-Name, Last-Event-ID')
_LOOPBACK = {'localhost', '127.0.0.1', '::1'}


@bp.after_request
def _cors(response):
    if not mcp_remote.enabled():
        return response     # the gate's 404, exactly as for any unknown URL
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Expose-Headers'] = _EXPOSE
    if request.method == 'OPTIONS':
        requested = request.headers.get('Access-Control-Request-Headers', '')
        extra = [h.strip() for h in requested.split(',')
                 if h.strip().lower().startswith('mcp-param-') and h.strip().isascii()]
        response.headers['Access-Control-Allow-Headers'] = ', '.join(
            [_ALLOW_HEADERS, *extra])
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, DELETE, OPTIONS'
        response.headers['Access-Control-Max-Age'] = '86400'
    return response


def _json(body, status=200, cache='no-store'):
    response = jsonify(body)
    response.status_code = status
    response.headers['Cache-Control'] = cache
    if cache == 'no-store':
        response.headers['Pragma'] = 'no-cache'
    return response


def _too_many(wait, body=None):
    response = _json(body or {'error': 'slow_down',
                              'error_description': 'Too many requests. Try again shortly.'},
                     429)
    response.headers['Retry-After'] = str(wait)
    return response


# --------------------------------------------------------------------------
# Metadata
# --------------------------------------------------------------------------
def protected_resource_metadata():
    return {
        'resource': mcp_remote.resource_url(),
        'authorization_servers': [mcp_remote.issuer()],
        'scopes_supported': [mcp_remote.SCOPE],
        'bearer_methods_supported': ['header'],
        'resource_name': 'Docist',
        'resource_documentation': mcp_remote.url('/api'),
    }


def authorization_server_metadata():
    return {
        'issuer': mcp_remote.issuer(),
        'authorization_endpoint': mcp_remote.url('/oauth/authorize'),
        'token_endpoint': mcp_remote.url('/oauth/token'),
        'registration_endpoint': mcp_remote.url('/oauth/register'),
        'revocation_endpoint': mcp_remote.url('/oauth/revoke'),
        'scopes_supported': [mcp_remote.SCOPE],
        'response_types_supported': ['code'],
        'response_modes_supported': ['query'],
        'grant_types_supported': list(oauth.GRANT_TYPES),
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': list(oauth.AUTH_METHODS),
        'revocation_endpoint_auth_methods_supported': list(oauth.AUTH_METHODS),
        'authorization_response_iss_parameter_supported': True,
        'service_documentation': mcp_remote.url('/api'),
    }


@bp.route('/.well-known/oauth-protected-resource')
@bp.route('/.well-known/oauth-protected-resource/mcp')
def resource_metadata():
    return _json(protected_resource_metadata(), cache='public, max-age=300')


@bp.route('/.well-known/oauth-authorization-server')
def server_metadata():
    return _json(authorization_server_metadata(), cache='public, max-age=300')


# --------------------------------------------------------------------------
# The MCP endpoint
# --------------------------------------------------------------------------
def origin_allowed(origin):
    """The Origin check the transport requires against DNS rebinding: a
    browser page may call /mcp from an https origin or from this machine.
    A rebinding page can't be either (it would need this host's TLS
    certificate), so it is refused with 403."""
    if origin is None:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    host = (parts.hostname or '').lower()
    if parts.scheme == 'https' and host:
        return True
    return parts.scheme == 'http' and host in _LOOPBACK


def _challenge(error=None, description=''):
    params = [f'resource_metadata="{mcp_remote.url("/.well-known/oauth-protected-resource/mcp")}"',
              f'scope="{mcp_remote.SCOPE}"']
    if error:
        params.insert(0, f'error="{error}"')
        params.insert(1, f'error_description="{description}"')
    response = _json({'error': error or 'unauthorized',
                      'error_description': description or 'Sign in to Docist to use this '
                                                          'endpoint.'}, 401)
    response.headers['WWW-Authenticate'] = 'Bearer ' + ', '.join(params)
    return response


@bp.route('/mcp', methods=['GET', 'POST', 'DELETE'])
def endpoint():
    if not origin_allowed(request.headers.get('Origin')):
        return _json({'jsonrpc': '2.0', 'error': {'code': -32600,
                                                  'message': 'Origin not allowed.'}}, 403)
    try:
        grant = oauth.authenticate_bearer(request.headers.get('Authorization'))
    except oauth.BearerError as exc:
        return _challenge(exc.error, exc.description)
    wait = oauth.throttled('mcp_grant', grant.id)
    if wait:
        return _too_many(wait, {'jsonrpc': '2.0', 'error': {
            'code': -32000, 'message': 'Too many requests. Try again shortly.'}})
    if request.method != 'POST':
        response = _json({'jsonrpc': '2.0', 'error': {
            'code': -32600, 'message': 'This endpoint takes POST only: it opens no '
                                       'standalone stream and keeps no session.'}}, 405)
        response.headers['Allow'] = 'POST'
        return response
    if not request.accept_mimetypes.accept_json and 'Accept' in request.headers:
        return _json({'jsonrpc': '2.0', 'error': {
            'code': -32600, 'message': 'Accept must include application/json.'}}, 406)
    if (request.content_length or 0) > protocol.MAX_BODY:
        return _json({'jsonrpc': '2.0', 'error': {
            'code': -32600, 'message': 'Message too large.'}}, 413)
    if request.mimetype != 'application/json':
        return _json({'jsonrpc': '2.0', 'error': {
            'code': -32700, 'message': 'Content-Type must be application/json.'}}, 415)

    # This request's user, as a session or an API key would make it, so the
    # owner tags and limits shared helpers compute are the person's.
    user = g.user = oauth.user_for(grant)
    status, body = protocol.handle(user, request.get_data(cache=False), request.headers)
    if body is None:
        return Response(status=status)
    return _json(body, status)


# --------------------------------------------------------------------------
# OAuth endpoints apps call
# --------------------------------------------------------------------------
def _oauth_error(exc):
    response = _json(exc.body(), exc.status)
    if exc.status == 401 and request.headers.get('Authorization', '').lower().startswith('basic'):
        response.headers['WWW-Authenticate'] = 'Basic realm="Docist"'
    return response


@bp.route('/oauth/register', methods=['POST'])
def register():
    wait = oauth.throttled('register_ip', client_ip())
    if wait:
        return _too_many(wait)
    try:
        client, secret = oauth.register_client(request.get_json(silent=True))
    except oauth.OAuthError as exc:
        return _oauth_error(exc)
    return _json(oauth.registration_response(client, secret), 201)


@bp.route('/oauth/token', methods=['POST'])
def token():
    wait = oauth.throttled('token_ip', client_ip())
    if wait:
        return _too_many(wait)
    try:
        client = oauth.authenticate_client(request.form, request.headers.get('Authorization'))
        wait = oauth.throttled('token_client', client.client_id)
        if wait:
            return _too_many(wait)
        grant_type = request.form.get('grant_type')
        if grant_type == 'authorization_code':
            body = oauth.exchange_code(client, request.form)
        elif grant_type == 'refresh_token':
            body = oauth.refresh_tokens(client, request.form)
        else:
            raise oauth.OAuthError('unsupported_grant_type',
                                   'grant_type must be authorization_code or refresh_token.')
    except oauth.OAuthError as exc:
        return _oauth_error(exc)
    oauth.sweep()
    return _json(body)


@bp.route('/oauth/revoke', methods=['POST'])
def revoke():
    wait = oauth.throttled('token_ip', client_ip())
    if wait:
        return _too_many(wait)
    try:
        client = oauth.authenticate_client(request.form, request.headers.get('Authorization'))
    except oauth.OAuthError as exc:
        return _oauth_error(exc)
    oauth.revoke(client, request.form.get('token'))
    return _json({})
