"""The remote connector: Docist as its own OAuth sign-in server for AI apps.

Everything here sits behind one switch, read once at start by
:func:`init_app`. The connector is on only when ``DOCIST_MCP_REMOTE`` is set
*and* ``DOCIST_BASE_URL`` is a usable public origin (``utils/public_url``):
that origin is the OAuth issuer and the base of every address the metadata
names, so it is read once here and never taken from a request's ``Host``
header. ``app.config['MCP_REMOTE']`` holds the effective switch, and
``app.config['OAUTH_ISSUER']`` the issuer.

The MCP endpoint's own address, the one resource every token is bound to, is
``DOCIST_MCP_URL``, also read once at start: by default the issuer plus
``/mcp``, or the same path on a host of its own (``https://mcp.<site>/mcp``),
so the listed address can move later without changing. When its host differs
from the issuer's, ``/mcp`` and its protected-resource metadata answer only
on the MCP host, and every other connector path only on the site's host
(:func:`gate`). A set but unusable ``DOCIST_MCP_URL`` keeps the connector off.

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
MCP_URL_ENV = 'DOCIST_MCP_URL'
PRM_PATH = '/.well-known/oauth-protected-resource'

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
# The paths that belong to the MCP host when it has one of its own: the
# endpoint and its protected-resource metadata.
_MCP_SIDE = (('/mcp', '/mcp/'), (PRM_PATH, PRM_PATH + '/'))
_SLASHES = re.compile(r'/{2,}')


def is_connector_path(path):
    """True for a path the switch governs."""
    for exact, prefix in PATHS:
        if path == exact or path.startswith(prefix):
            return True
    return False


def _is_mcp_side(path):
    return any(path == exact or path.startswith(prefix) for exact, prefix in _MCP_SIDE)


def mcp_url_from(raw, issuer):
    """The MCP endpoint's address for a ``DOCIST_MCP_URL`` value: the issuer
    plus ``/mcp`` when it is blank, else the value, which must be a usable
    public origin (the rules of ``utils/public_url``) followed by the path
    ``/mcp`` and nothing else. Raises ValueError naming the problem."""
    raw = (raw or '').strip()
    if not raw:
        return issuer + MCP_PATH
    if '?' in raw or '#' in raw:
        raise ValueError('it has a query or fragment')
    parts = urlsplit(raw)
    if parts.path.rstrip('/') != MCP_PATH:
        raise ValueError(f'its path must be {MCP_PATH}')
    origin = public_url.normalize(f'{parts.scheme}://{parts.netloc}')
    return origin + MCP_PATH


def init_app(app):
    """Settle the effective switch, the issuer and the MCP URL, once, and log
    why the connector is off when it is asked for but can't run."""
    wanted = bool(app.config.get('MCP_REMOTE'))
    issuer = public_url.base_url() if wanted else None
    resource = None
    if wanted and issuer:
        try:
            resource = mcp_url_from(app.config.get('MCP_URL'), issuer)
        except ValueError as exc:
            app.logger.error(
                'Remote connector off: %s is not usable (%s). Give an https address '
                'ending in %s, such as https://mcp.docist.example%s, or leave it unset. '
                'Every connector route answers 404 until it is fixed.',
                MCP_URL_ENV, exc, MCP_PATH, MCP_PATH)
    app.config['OAUTH_ISSUER'] = issuer if resource else None
    app.config['MCP_RESOURCE'] = resource
    app.config['MCP_REMOTE'] = bool(wanted and issuer and resource)
    if not wanted:
        app.logger.info('Remote connector off: DOCIST_MCP_REMOTE is not set.')
    elif issuer is None:
        app.logger.error(
            'Remote connector off: DOCIST_MCP_REMOTE is set but %s is unset or not a '
            'usable https origin with no path, and the sign-in needs it as its issuer. '
            'Every connector route answers 404 until it is fixed.', public_url.ENV)
    elif resource:
        # WARNING, as the other start notes are: neither the dev server nor
        # gunicorn shows the app logger's INFO, and CONNECTOR.md has the
        # operator check this line after turning the connector on.
        app.logger.warning('Remote connector on, issuer %s, MCP endpoint %s.', issuer, resource)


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
    """The MCP endpoint's address: the one resource every token is for,
    settled at start (``DOCIST_MCP_URL``, by default the issuer + /mcp)."""
    return current_app.config.get('MCP_RESOURCE') or url(MCP_PATH)


def _origin(address):
    parts = urlsplit(address)
    return f'{parts.scheme}://{parts.netloc}'


def resource_metadata_url():
    """Where the MCP endpoint's protected-resource metadata is (RFC 9728
    section 3.1: the well-known path, then the resource's path, on the
    resource's own host)."""
    return _origin(resource_url()) + PRM_PATH + urlsplit(resource_url()).path


def _hostname(address):
    try:
        return (urlsplit(address).hostname or '').rstrip('.').lower()
    except ValueError:
        return ''


def split_hosts():
    """``(mcp host, site host)`` when the MCP URL has a host of its own,
    else None."""
    mcp_host, site_host = _hostname(resource_url()), _hostname(issuer())
    return (mcp_host, site_host) if mcp_host != site_host else None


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


def _request_host():
    """The host the request was sent to (its Host header; ProxyFix is not
    trusted with X-Forwarded-Host). It only picks which of the connector's
    two hosts answers: no address or identity is ever built from it."""
    return _hostname('//' + (request.host or ''))


def gate():
    """The ordinary 404 for every connector path while the switch is off,
    whatever slashes the path is written with. With the switch on and the
    MCP URL on a host of its own, also the 404 for the MCP side (the
    endpoint and its protected-resource metadata) on any other host, and
    for the sign-in side on any host but the site's."""
    paths = [path for path in _gated_paths() if is_connector_path(path)]
    if not paths:
        return None
    if not enabled():
        abort(404)
    hosts = split_hosts()
    if hosts is not None:
        mcp_host, site_host = hosts
        wanted = mcp_host if any(_is_mcp_side(path) for path in paths) else site_host
        if _request_host() != wanted:
            abort(404)
    return None
