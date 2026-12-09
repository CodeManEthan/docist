"""The remote MCP endpoint and the OAuth sign-in that guards it.

Docist serves its tools to AI assistants at ``<public URL>/mcp`` over the
Streamable HTTP transport (``protocol.py``), and is its own OAuth 2.1
authorization server for that endpoint (``oauth.py``): apps register
themselves, the person approves an app on a consent page while signed in to
Docist with their ordinary account, and the app gets short-lived access tokens
bound to the endpoint. Tool calls run as that person (``tools.py``) on files
kept in their account (``files.py``).

Everything here is behind ``DOCIST_MCP_REMOTE`` (``MCP_REMOTE`` in the config),
off by default: while it is off, every route of the ``mcp`` and ``connect``
blueprints answers 404 before any other check runs (``gate``). It also stays
off while ``DOCIST_BASE_URL`` is unset or unusable, because the public URL is
the OAuth issuer and the audience every token is checked against; it is never
taken from a request's Host header.

Blueprints:

    mcp       /mcp, /.well-known/oauth-*, /oauth/register, /oauth/token,
              /oauth/revoke. Called by apps: no cookie is read, no CSRF token
              is expected, CORS is open (no credentials).
    connect   /oauth/authorize (the consent page), /files and the connected
              apps on /account. Browser pages: the session cookie and the
              CSRF check apply as on every other page.
"""
import logging
from urllib.parse import urlsplit

from flask import abort, current_app, request

from utils.identity import internal_call

log = logging.getLogger(__name__)

BLUEPRINTS = ('mcp', 'connect')
SCOPE = 'docist'
MCP_PATH = '/mcp'
_LOOPBACK = {'localhost', '127.0.0.1', '::1', '[::1]'}


def normalize_base(raw):
    """The public origin ``raw`` names, as the issuer: lowercase scheme and
    host, no trailing slash, no path. Raises ValueError when unusable: not
    http(s), a path, query or fragment, or plain http to a host that is not
    the local machine (OAuth endpoints must be served over HTTPS)."""
    raw = (raw or '').strip()
    if not raw:
        raise ValueError('DOCIST_BASE_URL is not set')
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    if scheme not in ('http', 'https') or not host:
        raise ValueError(f'DOCIST_BASE_URL is not an http(s) URL: {raw!r}')
    if parts.path not in ('', '/') or parts.query or parts.fragment or parts.username:
        raise ValueError(f'DOCIST_BASE_URL must be an origin with no path: {raw!r}')
    if scheme == 'http' and host not in _LOOPBACK:
        raise ValueError(f'DOCIST_BASE_URL must use https: {raw!r}')
    netloc = f'[{host}]' if ':' in host else host
    if parts.port is not None:
        netloc += f':{parts.port}'
    return f'{scheme}://{netloc}'


def public_base():
    """The normalized public origin, or None when it is unset or unusable."""
    try:
        return normalize_base(current_app.config.get('PUBLIC_BASE_URL'))
    except ValueError:
        return None


def enabled():
    return bool(current_app.config.get('MCP_REMOTE')) and public_base() is not None


def issuer():
    """The authorization server's issuer identifier: the public origin."""
    return public_base()


def resource_url():
    """The MCP endpoint's canonical URI: the resource every token is for."""
    return public_base() + MCP_PATH


def url(path):
    return public_base() + path


def gate():
    """404 for every remote MCP route while the feature is off."""
    if request.blueprint in BLUEPRINTS and not enabled():
        abort(404)
    return None


def own_rate_limits():
    """True for requests limited by this package instead of the per-IP POST
    limit: the ``mcp`` blueprint, and a tool call's in-process API request."""
    return request.blueprint == 'mcp' or internal_call()


def init_app(app):
    if not app.config.get('MCP_REMOTE'):
        return
    try:
        base = normalize_base(app.config.get('PUBLIC_BASE_URL'))
    except ValueError as exc:
        app.logger.error('DOCIST_MCP_REMOTE is on, but %s. The MCP endpoint and its '
                         'sign-in stay off (404) until it is fixed.', exc)
        return
    app.logger.info('Remote MCP endpoint on at %s%s', base, MCP_PATH)
