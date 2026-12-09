"""The remote connector: Docist as its own OAuth sign-in server for AI apps.

Everything here sits behind one switch, read once at start by
:func:`init_app`. The connector is on only when ``DOCIST_MCP_REMOTE`` is set
*and* ``DOCIST_BASE_URL`` is a usable public origin (``utils/public_url``):
that origin is the OAuth issuer and the base of every address the metadata
names, so it is read once here and never taken from a request's ``Host``
header. ``app.config['MCP_REMOTE']`` holds the effective switch, and
``app.config['OAUTH_ISSUER']`` the issuer.

While the switch is off, every path of the feature (:data:`PATHS`) answers
the ordinary 404, with no CORS headers, as the first step of app.py's
before-request chain (:func:`gate`), whatever the method, however its
slashes are written, and whether or not a route exists there yet.

Modules:

    limits     the per-worker request limits of the sign-in endpoints, which
               replace the app's per-IP POST limit on the ones apps call
    clients    dynamic client registration: the redirect URI rule, the cap
               on unapproved registrations and their eviction and expiry
    files      the /files store: the files a person keeps for their
               assistant and the results its tools make, owner-only, capped
               and kept as long as the website's results
"""
import re
from urllib.parse import urlsplit

from flask import abort, current_app, request
from werkzeug.routing import RequestRedirect

from utils import public_url

SCOPE = 'docist'
SCOPES_SUPPORTED = ('docist', 'offline_access')
MCP_PATH = '/mcp'

# The feature's paths: (exact path, prefix of the paths under it). Requests
# to any of them are the ordinary 404 while the switch is off.
PATHS = (
    ('/mcp', '/mcp/'),
    ('/oauth', '/oauth/'),
    (None, '/.well-known/oauth-'),
    ('/files', '/files/'),
    ('/connect', '/connect/'),
    ('/account/apps', '/account/apps/'),
)
_SLASHES = re.compile(r'/{2,}')


def is_connector_path(path):
    """True for a path the switch governs."""
    for exact, prefix in PATHS:
        if path == exact or path.startswith(prefix):
            return True
    return False


def init_app(app):
    """Settle the effective switch and the issuer, once, and log why the
    connector is off when it is asked for but can't run."""
    wanted = bool(app.config.get('MCP_REMOTE'))
    issuer = public_url.base_url() if wanted else None
    app.config['OAUTH_ISSUER'] = issuer
    app.config['MCP_REMOTE'] = bool(wanted and issuer)
    if not wanted:
        app.logger.info('Remote connector off: DOCIST_MCP_REMOTE is not set.')
    elif issuer is None:
        app.logger.error(
            'Remote connector off: DOCIST_MCP_REMOTE is set but %s is unset or not a '
            'usable https origin with no path, and the sign-in needs it as its issuer. '
            'Every connector route answers 404 until it is fixed.', public_url.ENV)
    else:
        app.logger.info('Remote connector on, issuer %s.', issuer)


def enabled():
    """The effective switch: on only with an issuer settled at start."""
    config = current_app.config
    return bool(config.get('MCP_REMOTE')) and bool(config.get('OAUTH_ISSUER'))


def issuer():
    """The authorization server's issuer: the public origin, read at start."""
    return current_app.config['OAUTH_ISSUER']


def url(path):
    """The public address of ``path`` on this server."""
    return issuer() + path


def resource_url():
    """The MCP endpoint's address: the one resource every token is for."""
    return url(MCP_PATH)


def _gated_paths():
    """The request's path as each layer of the app may read it: as sent,
    with runs of slashes collapsed (Werkzeug's ``merge_slashes``), and the
    target of the redirect URL matching has queued for it (a doubled or a
    missing trailing slash). The gate runs before that redirect is sent."""
    paths = {request.path, _SLASHES.sub('/', request.path)}
    routing = getattr(request, 'routing_exception', None)
    if isinstance(routing, RequestRedirect):
        paths.add(urlsplit(routing.new_url).path)
    return paths


def gate():
    """The ordinary 404 for every connector path while the switch is off,
    whatever slashes the path is written with."""
    if not enabled() and any(is_connector_path(path) for path in _gated_paths()):
        abort(404)
    return None
