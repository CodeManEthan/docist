"""The connector's sign-in server: the OAuth endpoints and their metadata.

    GET  /.well-known/oauth-protected-resource[/mcp]   RFC 9728 metadata
    GET  /.well-known/oauth-authorization-server       RFC 8414 metadata
    POST /oauth/register                               RFC 7591 registration

Everything here is the ordinary 404 while the connector's switch is off
(``mcp_remote.gate``, the first step of the request chain). Every address
the metadata names is built from the issuer settled at start, never from
the request, so it is the public one exactly however many proxies sit in
front.

The endpoints apps call read no cookie and carry CORS open to any origin,
without credentials, so a browser-based app can use them; pages a person
signs in on carry none. Apps call from shared addresses, so these endpoints
have their own limits (``mcp_remote.limits``) in place of the per-IP POST
limit.
"""
import json

from flask import Blueprint, jsonify, request

import mcp_remote
from mcp_remote import clients

bp = Blueprint('oauth', __name__)

# Endpoints called by apps rather than shown to a person: CORS, no cookie.
APP_ENDPOINTS = frozenset({
    'oauth.resource_metadata', 'oauth.server_metadata', 'oauth.register',
})
_EXPOSE = 'WWW-Authenticate, Retry-After'
_ALLOW_HEADERS = 'Authorization, Content-Type, MCP-Protocol-Version'


@bp.after_request
def _cors(response):
    if not mcp_remote.enabled() or request.endpoint not in APP_ENDPOINTS:
        return response
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Expose-Headers'] = _EXPOSE
    if request.method == 'OPTIONS':
        response.headers['Access-Control-Allow-Headers'] = _ALLOW_HEADERS
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Access-Control-Max-Age'] = '86400'
    return response


def _json(body, status=200, cache='no-store'):
    response = jsonify(body)
    response.status_code = status
    response.headers['Cache-Control'] = cache
    if cache == 'no-store':
        response.headers['Pragma'] = 'no-cache'
    return response


# --------------------------------------------------------------------------
# Metadata
# --------------------------------------------------------------------------
def protected_resource_metadata():
    return {
        'resource': mcp_remote.resource_url(),
        'authorization_servers': [mcp_remote.issuer()],
        'scopes_supported': list(mcp_remote.SCOPES_SUPPORTED),
        'bearer_methods_supported': ['header'],
        'resource_name': 'Docist',
    }


def authorization_server_metadata():
    return {
        'issuer': mcp_remote.issuer(),
        'authorization_endpoint': mcp_remote.url('/oauth/authorize'),
        'token_endpoint': mcp_remote.url('/oauth/token'),
        'registration_endpoint': mcp_remote.url('/oauth/register'),
        'revocation_endpoint': mcp_remote.url('/oauth/revoke'),
        'scopes_supported': list(mcp_remote.SCOPES_SUPPORTED),
        'response_types_supported': ['code'],
        'response_modes_supported': ['query'],
        'grant_types_supported': list(clients.GRANT_TYPES),
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': list(clients.AUTH_METHODS),
        'revocation_endpoint_auth_methods_supported': list(clients.AUTH_METHODS),
        'authorization_response_iss_parameter_supported': True,
    }


@bp.route('/.well-known/oauth-protected-resource')
@bp.route('/.well-known/oauth-protected-resource/mcp')
def resource_metadata():
    return _json(protected_resource_metadata(), cache='public, max-age=300')


@bp.route('/.well-known/oauth-authorization-server')
def server_metadata():
    return _json(authorization_server_metadata(), cache='public, max-age=300')


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------
def _registration_error(error, description, status=400):
    return _json({'error': error, 'error_description': description}, status)


@bp.route('/oauth/register', methods=['POST'])
def register():
    raw = request.stream.read(clients.MAX_BODY + 1)
    if len(raw) > clients.MAX_BODY:
        return _registration_error('invalid_client_metadata',
                                   'The registration request is too large.', 413)
    try:
        meta = json.loads(raw.decode('utf-8'))
    except ValueError:
        return _registration_error('invalid_client_metadata',
                                   'Send the client metadata as a JSON object.')
    try:
        client, secret = clients.register(meta)
    except clients.RegistrationError as exc:
        return _registration_error(exc.error, exc.description)
    except clients.StoreFull as exc:
        response = _registration_error(
            'temporarily_unavailable',
            'Too many registrations are waiting to be used. Register again shortly.', 429)
        response.headers['Retry-After'] = str(exc.retry_after)
        return response
    return _json(clients.response_body(client, secret), 201)
