"""Who is making this request: client IP, signed-in user or API key, owner tag.

``load_identity()`` runs in app.py's before-request chain and sets ``g.user``:

  * browser routes read the signed session cookie (``uid`` + ``epoch``); the
    user is kept only if they exist, are not disabled, and their
    ``session_epoch`` still matches -- bumping the epoch signs out everywhere;
  * ``/api/v1`` ignores the cookie and authenticates only by
    ``Authorization: Bearer <key>``. A bad key is a 401, never a fall back to
    anonymous; no key on a POST is a 401 unless ``API_ANONYMOUS`` is set.
    A connector token is no API key, so it is refused there;
  * the connector's ``/mcp`` endpoint reads no cookie at all: its view
    authenticates the connector's bearer token itself
    (mcp_remote/bearer.py), so a browser can't be steered into acting
    through it with the person's session;
  * a connector tool call runs the real ``/api/v1`` view in-process
    (mcp_remote/inprocess.py). It names its user with an ``InternalCall``
    under the environ key ``docist.internal_call``, accepted on ``/api/v1``
    only, only while that very instance is in the live set, and only for an
    account that still exists, is verified and is not disabled.

Why nothing outside can forge the internal call: a WSGI server builds the
environ from the wire, and every value it puts there for a client or a
proxy is a string, under ``HTTP_*`` for headers or under the fixed CGI
names. No client, proxy or server can place an instance of a class private
to this module, and the live set refuses one that is stale or copied. Any
other value under the key is a logged 401.

Proxy trust is not decided here: app.py wraps the WSGI app in ProxyFix when
``DOCIST_TRUSTED_PROXIES`` > 0, so ``request.remote_addr`` is already the
client as far as the configured hops can tell.
"""
import hashlib
import contextlib
import hmac
import ipaddress
import secrets
import threading

from flask import current_app, g, jsonify, request, session

from models import ApiKey, User, db

INTERNAL_CALL_KEY = 'docist.internal_call'


class InternalCall:
    """One in-process tool call's identity: whom it runs as. Only
    :func:`internal_call` makes one, and it is accepted only while it is in
    the live set."""
    __slots__ = ('user_id',)

    def __init__(self, user_id):
        self.user_id = int(user_id)

    def __repr__(self):
        return f'<InternalCall user {self.user_id}>'


_live_calls = set()
_live_lock = threading.Lock()


@contextlib.contextmanager
def internal_call(user_id):
    """A fresh :class:`InternalCall` for ``user_id``, live for the block."""
    marker = InternalCall(user_id)
    with _live_lock:
        _live_calls.add(marker)
    try:
        yield marker
    finally:
        with _live_lock:
            _live_calls.discard(marker)


def _is_live(value):
    if type(value) is not InternalCall:
        return False
    with _live_lock:
        return any(value is live for live in _live_calls)


def live_internal_call():
    """The live InternalCall this request carries, or None (the per-IP POST
    limit skips only such a request; the outer /mcp request was limited)."""
    value = request.environ.get(INTERNAL_CALL_KEY)
    return value if value is not None and _is_live(value) else None


def client_ip():
    """The client's address; an IPv6 client is grouped by its /64 network."""
    addr = request.remote_addr or '0.0.0.0'
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return addr
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f'{ip}/64', strict=False))
    return str(ip)


def _hmac16(message):
    key = current_app.config['SECRET_KEY']
    if isinstance(key, str):
        key = key.encode()
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()[:16]


def anon_subject():
    """The usage subject for this client's IP, keyed so raw IPs are never stored."""
    return 'ip:' + _hmac16(client_ip())


def _bearer_token(header):
    """Pull ``<token>`` out of an ``Authorization: Bearer <token>`` header."""
    scheme, _, token = str(header or '').partition(' ')
    if scheme.strip().lower() != 'bearer':
        return ''
    return token.strip()


def _api_error(message):
    response = jsonify({'error': message})
    response.status_code = 401
    return response


def _internal_identity(value):
    """``g.user`` from an internal call, or the 401. ``value`` is whatever
    sits under the key: only a live InternalCall without an Authorization
    header, for an account that exists, is verified and is not disabled, is
    accepted."""
    if not _is_live(value):
        current_app.logger.warning(
            'Refused %s %s: %s carries %s, not a live internal call.', request.method,
            request.path, INTERNAL_CALL_KEY, type(value).__name__)
        return _api_error('Not authorized.')
    if 'HTTP_AUTHORIZATION' in request.environ:
        current_app.logger.warning('Refused %s %s: an internal call carries an '
                                   'Authorization header.', request.method, request.path)
        return _api_error('Not authorized.')
    user = db.session.get(User, value.user_id)
    if user is None or user.disabled or not user.is_verified:
        return _api_error('This Docist account can no longer be used here. Sign in to '
                          'Docist to see why.')
    g.user = user
    g.internal_call = True
    return None


def load_identity():
    """Set ``g.user`` for this request; may return a 401 response on /api/v1."""
    g.user = None
    if request.endpoint in ('static', 'mcp.endpoint'):
        return None

    # The /api docs page is an ordinary page: it reads the browser session like
    # every other page, so its nav shows who is signed in. Only the /api/v1
    # endpoints identify callers by API key, or as a connector's internal call.
    if request.blueprint == 'api' and request.endpoint != 'api.api_docs':
        if INTERNAL_CALL_KEY in request.environ:
            return _internal_identity(request.environ[INTERNAL_CALL_KEY])
        header = request.headers.get('Authorization')
        if header is not None:
            key = ApiKey.lookup(_bearer_token(header))
            if key is None:
                return _api_error('Invalid or revoked API key.')
            g.user = key.user
            return None
        if request.method == 'POST' and not current_app.config.get('API_ANONYMOUS'):
            return _api_error('API key required. Create one at /account.')
        return None

    uid = session.get('uid')
    if uid is None:
        return None
    user = db.session.get(User, uid)
    if (user is None or user.disabled
            or user.session_epoch != session.get('epoch')):
        session.pop('uid', None)
        session.pop('epoch', None)
        return None
    g.user = user
    return None


def current_user():
    """The signed-in (or API-key) user for this request, or None."""
    return g.get('user')


def login_user(user):
    """Start a fresh session for ``user`` (clearing it also fixes fixation)."""
    session.clear()
    session['uid'] = user.id
    session['epoch'] = user.session_epoch
    session.permanent = True
    g.user = user


def logout_user():
    """Drop the login but keep the rest of the session (e.g. the CSRF token)."""
    session.pop('uid', None)
    session.pop('epoch', None)
    g.user = None


def owner_tag():
    """16 hex binding a stored result to this user, or to this browser session."""
    user = current_user()
    if user is not None:
        return user_owner_tag(user.id)
    owner = session.get('owner')
    if not owner:
        owner = session['owner'] = secrets.token_hex(16)
    return _hmac16(f'anon:{owner}')


def user_owner_tag(user_id):
    """The owner tag of user ``user_id``'s results (needs an app context only)."""
    return _hmac16(f'user:{user_id}')


def init_app(app):
    @app.context_processor
    def _inject_current_user():
        return {'current_user': current_user()}
