"""Docist as an OAuth 2.1 authorization server for its MCP endpoint.

What it implements, and the rules it holds to:

  * Dynamic client registration (RFC 7591) at ``/oauth/register``. Public
    clients (``token_endpoint_auth_method: none``) and confidential ones
    (``client_secret_post`` / ``client_secret_basic``; the secret is shown
    once and kept as a hash). Redirect URIs must be https, http on the
    loopback host, or a private-use scheme for a native app; never a
    fragment. They are matched exactly, character for character.
  * The authorization code grant with PKCE, ``S256`` only. A code lives five
    minutes and works once; presenting it again revokes everything issued
    from it (RFC 6749 section 4.1.2).
  * Resource indicators (RFC 8707). The one resource is the MCP endpoint's
    canonical URI; a request for any other is refused with
    ``invalid_target``, and every token records it as its audience, which
    the MCP endpoint checks on every call.
  * Access tokens live an hour; refresh tokens 30 days and rotate on every
    use. Presenting a refresh token that was already exchanged revokes the
    whole grant: every token issued from that one approval.
  * Revocation (RFC 7009) at ``/oauth/revoke``: a refresh token ends its
    grant, an access token only itself.
  * Every code, token and client secret is stored as its sha256 only.

A grant is one person's approval of one app. The /account page lists the
live ones as connected apps; disconnecting revokes them.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import unquote, urlsplit

from flask import current_app
from sqlalchemy import delete, select, update

import mcp_remote
from models import (OAuthClient, OAuthCode, OAuthGrant, OAuthToken, User, db,
                    hash_token, utcnow)
from utils.ratelimit import RateLimiter

ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=5)
UNUSED_CLIENT_TTL = timedelta(days=7)

ACCESS_PREFIX = 'dmcp_at_'
REFRESH_PREFIX = 'dmcp_rt_'
SECRET_PREFIX = 'dmcp_cs_'

AUTH_METHODS = ('none', 'client_secret_post', 'client_secret_basic')
GRANT_TYPES = ('authorization_code', 'refresh_token')
MAX_REDIRECT_URIS = 10
MAX_URI = 2000
NAME_MAX = 100

# Schemes a redirect may never use, even as a "private-use" app scheme.
_BAD_SCHEMES = {
    'javascript', 'data', 'file', 'vbscript', 'about', 'blob', 'filesystem', 'view-source',
    'ws', 'wss', 'ftp', 'mailto', 'tel', 'sms', 'intent', 'chrome', 'resource',
}
_SCHEME = re.compile(r'[a-z][a-z0-9+.-]*')
_PKCE = re.compile(r'[A-Za-z0-9._~-]{43,128}')
_LOOPBACK = {'localhost', '127.0.0.1', '::1'}


class OAuthError(Exception):
    """An OAuth error response: ``error`` code, description, HTTP status."""

    def __init__(self, error, description, status=400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status

    def body(self):
        return {'error': self.error, 'error_description': self.description}


# --------------------------------------------------------------------------
# Throttles: in-memory sliding windows per worker, like the login throttles
# (routes/auth.py). Keyed by client or user where an app's servers share one
# address across many people, by IP only where a person's own browser asks.
# Skipped under app.testing unless OAUTH_THROTTLE_FORCE is set.
# --------------------------------------------------------------------------
_MINUTE = 60
_HOUR = 60 * _MINUTE


def _new_limiters():
    return {
        'register_ip': RateLimiter(30, _HOUR),
        'authorize_ip': RateLimiter(60, 10 * _MINUTE),
        'token_client': RateLimiter(60, _MINUTE),
        'token_ip': RateLimiter(600, _MINUTE),
        'mcp_grant': RateLimiter(120, _MINUTE),
    }


limiters = _new_limiters()


def reset_throttles():
    limiters.clear()
    limiters.update(_new_limiters())


def throttled(name, key):
    """Record one hit; return seconds to wait when over the limit, else 0."""
    if current_app.testing and not current_app.config.get('OAUTH_THROTTLE_FORCE'):
        return 0
    limiter = limiters[name]
    if limiter.allow(key):
        return 0
    return max(1, round(limiter.retry_after(key)))


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def _clean_text(value, limit):
    """One line of printable text, at most ``limit`` characters."""
    text = ''.join(ch for ch in str(value or '') if ch.isprintable())
    return ' '.join(text.split())[:limit]


def canonical_resource(raw):
    """``raw`` as a comparable resource URI (lowercase scheme and host, no
    trailing slash), or None when it is not an absolute http(s) URI."""
    try:
        parts = urlsplit(str(raw or '').strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    if scheme not in ('http', 'https') or not host or parts.fragment or parts.query:
        return None
    netloc = f'[{host}]' if ':' in host else host
    if port is not None:
        netloc += f':{port}'
    path = parts.path[:-1] if parts.path.endswith('/') else parts.path
    return f'{scheme}://{netloc}{path}'


def check_resource(raw):
    """The canonical resource for a request's ``resource``; absent means the
    MCP endpoint. Raises ``invalid_target`` for anything else."""
    if raw is None or raw == '':
        return mcp_remote.resource_url()
    if canonical_resource(raw) != mcp_remote.resource_url():
        raise OAuthError('invalid_target',
                         f'This server issues tokens only for {mcp_remote.resource_url()}.')
    return mcp_remote.resource_url()


def check_scope(raw):
    """The granted scope for a requested one. ``offline_access`` is accepted
    and dropped (refresh tokens are always issued); anything else unknown is
    ``invalid_scope``."""
    wanted = set((raw or '').split()) - {'offline_access'}
    if wanted - {mcp_remote.SCOPE}:
        raise OAuthError('invalid_scope',
                         f'Unknown scope. The only scope is "{mcp_remote.SCOPE}".')
    return mcp_remote.SCOPE


def s256(verifier):
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


# --------------------------------------------------------------------------
# Dynamic client registration (RFC 7591)
# --------------------------------------------------------------------------
def redirect_uri_problem(uri):
    """Why ``uri`` can't be a redirect URI, or None when it can."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI:
        return 'must be a non-empty string of at most 2000 characters'
    if any(ch.isspace() or not ch.isprintable() for ch in uri):
        return 'must not contain spaces or control characters'
    try:
        parts = urlsplit(uri)
        parts.port
    except ValueError:
        return 'is not a valid URI'
    scheme = parts.scheme
    if parts.fragment or '#' in uri:
        return 'must not have a fragment'
    if not scheme or not _SCHEME.fullmatch(scheme):
        return 'must be an absolute URI'
    if scheme in _BAD_SCHEMES:
        return f'must not use the {scheme}: scheme'
    if scheme == 'https':
        return None if parts.hostname else 'must name a host'
    if scheme == 'http':
        if (parts.hostname or '').lower() in _LOOPBACK:
            return None
        return 'must use https (plain http is allowed only for localhost)'
    if parts.username or parts.password:
        return 'must not carry credentials'
    return None   # a private-use scheme for a native app (RFC 8252 section 7.1)


def register_client(meta):
    """Register a client from RFC 7591 metadata. Returns ``(client, secret)``,
    ``secret`` None for a public client. Commits. Raises OAuthError."""
    if not isinstance(meta, dict):
        raise OAuthError('invalid_client_metadata', 'Send the metadata as a JSON object.')
    uris = meta.get('redirect_uris')
    if not isinstance(uris, list) or not uris:
        raise OAuthError('invalid_redirect_uri', 'redirect_uris must be a non-empty list.')
    if len(uris) > MAX_REDIRECT_URIS:
        raise OAuthError('invalid_redirect_uri',
                         f'At most {MAX_REDIRECT_URIS} redirect URIs per client.')
    for uri in uris:
        problem = redirect_uri_problem(uri)
        if problem:
            raise OAuthError('invalid_redirect_uri', f'Redirect URI {uri!r} {problem}.')

    method = meta.get('token_endpoint_auth_method', 'client_secret_basic')
    if method not in AUTH_METHODS:
        raise OAuthError('invalid_client_metadata',
                         'token_endpoint_auth_method must be one of: '
                         + ', '.join(AUTH_METHODS) + '.')
    grant_types = meta.get('grant_types', ['authorization_code'])
    if (not isinstance(grant_types, list) or 'authorization_code' not in grant_types
            or set(grant_types) - set(GRANT_TYPES)):
        raise OAuthError('invalid_client_metadata',
                         'grant_types must include authorization_code and may add '
                         'refresh_token; no other grant is supported.')
    response_types = meta.get('response_types', ['code'])
    if not isinstance(response_types, list) or set(response_types) != {'code'}:
        raise OAuthError('invalid_client_metadata', 'response_types must be ["code"].')
    if 'scope' in meta:
        try:
            check_scope(meta['scope'] if isinstance(meta['scope'], str) else '?')
        except OAuthError as exc:
            raise OAuthError('invalid_client_metadata', exc.description) from None

    secret = None
    client = OAuthClient(
        client_id=secrets.token_urlsafe(24),
        auth_method=method,
        name=_clean_text(meta.get('client_name'), NAME_MAX),
        client_uri=_clean_text(meta.get('client_uri'), MAX_URI) or None,
        redirect_uris=json.dumps(uris),
    )
    if method != 'none':
        secret = SECRET_PREFIX + secrets.token_urlsafe(32)
        client.secret_hash = hash_token(secret)
    db.session.add(client)
    db.session.commit()
    return client, secret


def registration_response(client, secret):
    body = {
        'client_id': client.client_id,
        'client_id_issued_at': int(client.created_at.timestamp()) if client.created_at else
        int(time.time()),
        'client_name': client.name,
        'redirect_uris': redirect_uris(client),
        'grant_types': list(GRANT_TYPES),
        'response_types': ['code'],
        'token_endpoint_auth_method': client.auth_method,
        'scope': mcp_remote.SCOPE,
    }
    if secret is not None:
        body['client_secret'] = secret
        body['client_secret_expires_at'] = 0
    return body


def redirect_uris(client):
    try:
        return list(json.loads(client.redirect_uris))
    except ValueError:
        return []


def find_client(client_id):
    if not client_id or not isinstance(client_id, str) or len(client_id) > 100:
        return None
    return db.session.execute(
        select(OAuthClient).where(OAuthClient.client_id == client_id)
    ).scalar_one_or_none()


def client_display_name(client):
    return client.name or 'An unnamed app'


# --------------------------------------------------------------------------
# The authorization request
# --------------------------------------------------------------------------
@dataclass
class AuthRequest:
    client: OAuthClient
    redirect_uri: str
    state: str | None
    code_challenge: str
    resource: str
    scope: str


class RedirectError(OAuthError):
    """An authorization error that goes back to the client's redirect URI."""

    def __init__(self, error, description, redirect_uri, state):
        super().__init__(error, description)
        self.redirect_uri = redirect_uri
        self.state = state


def check_authorize(params):
    """Validate an authorization request (query or form parameters).

    Raises OAuthError (shown to the person, never redirected) when the client
    or the redirect URI can't be trusted, and RedirectError for every other
    problem, which goes back to the app. Returns an AuthRequest.
    """
    client = find_client(params.get('client_id'))
    if client is None:
        raise OAuthError('invalid_client', 'This app is not registered with Docist.')
    registered = redirect_uris(client)
    redirect_uri = params.get('redirect_uri')
    if redirect_uri is None and len(registered) == 1:
        redirect_uri = registered[0]
    if redirect_uri not in registered:
        raise OAuthError('invalid_request',
                         "The app's redirect address doesn't match the one it registered.")
    state = params.get('state')

    def fail(error, description):
        raise RedirectError(error, description, redirect_uri, state)

    if params.get('response_type') != 'code':
        fail('unsupported_response_type', 'Only response_type=code is supported.')
    challenge = params.get('code_challenge') or ''
    if not challenge:
        fail('invalid_request', 'PKCE is required: send code_challenge.')
    if params.get('code_challenge_method') != 'S256':
        fail('invalid_request', 'PKCE code_challenge_method must be S256.')
    if not _PKCE.fullmatch(challenge):
        fail('invalid_request', 'code_challenge is malformed.')
    try:
        resource = check_resource(params.get('resource'))
        scope = check_scope(params.get('scope'))
    except OAuthError as exc:
        fail(exc.error, exc.description)
    return AuthRequest(client=client, redirect_uri=redirect_uri, state=state,
                       code_challenge=challenge, resource=resource, scope=scope)


def issue_code(user, req):
    """Record the person's approval (a new grant) and return a one-time code.
    Commits."""
    grant = OAuthGrant(user_id=user.id, client_pk=req.client.id, scope=req.scope,
                       resource=req.resource)
    db.session.add(grant)
    db.session.flush()
    raw = secrets.token_urlsafe(32)
    db.session.add(OAuthCode(
        code_hash=hash_token(raw), grant_id=grant.id, redirect_uri=req.redirect_uri,
        code_challenge=req.code_challenge, expires_at=utcnow() + CODE_TTL,
    ))
    db.session.commit()
    return raw


# --------------------------------------------------------------------------
# The token endpoint
# --------------------------------------------------------------------------
def authenticate_client(form, authorization):
    """The client making a token or revocation request. Raises
    ``invalid_client`` (401) when it can't be identified or its secret is
    wrong. A public client identifies itself by ``client_id`` alone."""
    client_id, secret = form.get('client_id'), form.get('client_secret')
    scheme, _, value = str(authorization or '').partition(' ')
    if scheme.lower() == 'basic':
        try:
            decoded = base64.b64decode(value.strip(), validate=True).decode('utf-8')
            basic_id, _, basic_secret = decoded.partition(':')
        except (ValueError, UnicodeDecodeError):
            raise OAuthError('invalid_client', 'Malformed Basic credentials.', 401) from None
        basic_id, basic_secret = unquote(basic_id), unquote(basic_secret)
        if client_id and client_id != basic_id:
            raise OAuthError('invalid_request', 'Two different client ids were sent.')
        if secret is not None:
            raise OAuthError('invalid_request', 'Send the client secret only once.')
        client_id, secret = basic_id, basic_secret
    client = find_client(client_id)
    if client is None:
        raise OAuthError('invalid_client', 'Unknown client.', 401)
    if client.secret_hash is not None:
        if not secret or not hmac.compare_digest(hash_token(secret), client.secret_hash):
            raise OAuthError('invalid_client', 'Client authentication failed.', 401)
    return client


def _issue_tokens(grant):
    """A new access token and refresh token for ``grant``. Commits."""
    now = utcnow()
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    for raw, kind, ttl in ((access, 'access', ACCESS_TTL), (refresh, 'refresh', REFRESH_TTL)):
        db.session.add(OAuthToken(token_hash=hash_token(raw), kind=kind, grant_id=grant.id,
                                  audience=grant.resource, scope=grant.scope,
                                  expires_at=now + ttl))
    grant.last_used_at = now
    db.session.commit()
    return {
        'access_token': access,
        'token_type': 'Bearer',
        'expires_in': int(ACCESS_TTL.total_seconds()),
        'refresh_token': refresh,
        'scope': grant.scope,
    }


def revoke_grant(grant_id):
    """Revoke a grant and, with it, every code and token issued from it.
    Caller commits."""
    now = utcnow()
    db.session.execute(update(OAuthGrant).where(OAuthGrant.id == grant_id,
                                                OAuthGrant.revoked_at.is_(None))
                       .values(revoked_at=now))
    db.session.execute(update(OAuthToken).where(OAuthToken.grant_id == grant_id,
                                                OAuthToken.revoked_at.is_(None))
                       .values(revoked_at=now))


def _grant_usable(grant):
    return (grant is not None and grant.revoked_at is None
            and grant.user is not None and not grant.user.disabled)


def _check_token_resource(form, grant):
    raw = form.get('resource')
    if raw and canonical_resource(raw) != grant.resource:
        raise OAuthError('invalid_target', 'The resource does not match the grant.')


def exchange_code(client, form):
    """``grant_type=authorization_code``: the code, its PKCE verifier and the
    same redirect URI for tokens."""
    raw = form.get('code') or ''
    code = db.session.execute(
        select(OAuthCode).where(OAuthCode.code_hash == hash_token(raw))
    ).scalar_one_or_none()
    if code is None or code.grant.client_pk != client.id:
        raise OAuthError('invalid_grant', 'The authorization code is invalid.')
    now = utcnow()
    won = db.session.execute(
        update(OAuthCode)
        .where(OAuthCode.id == code.id, OAuthCode.used_at.is_(None),
               OAuthCode.expires_at > now)
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount == 1
    if not won:
        db.session.refresh(code)
        if code.used_at is not None:
            # A second use of one code: someone else may hold it. End
            # everything the first use was given.
            revoke_grant(code.grant_id)
            db.session.commit()
            raise OAuthError('invalid_grant', 'The authorization code was already used.')
        db.session.commit()
        raise OAuthError('invalid_grant', 'The authorization code has expired.')
    db.session.commit()   # the code is spent whatever happens next

    verifier = form.get('code_verifier') or ''
    if not _PKCE.fullmatch(verifier):
        raise OAuthError('invalid_grant', 'code_verifier is missing or malformed.')
    if not hmac.compare_digest(s256(verifier), code.code_challenge):
        raise OAuthError('invalid_grant', 'code_verifier does not match the code challenge.')
    if form.get('redirect_uri') != code.redirect_uri:
        raise OAuthError('invalid_grant', 'redirect_uri does not match the authorization '
                                          'request.')
    grant = code.grant
    if not _grant_usable(grant):
        raise OAuthError('invalid_grant', 'This authorization has been revoked.')
    _check_token_resource(form, grant)
    return _issue_tokens(grant)


def _lookup_token(raw, kind=None):
    query = select(OAuthToken).where(OAuthToken.token_hash == hash_token(raw or ''))
    if kind is not None:
        query = query.where(OAuthToken.kind == kind)
    return db.session.execute(query).scalar_one_or_none()


def refresh_tokens(client, form):
    """``grant_type=refresh_token``: rotate. The old refresh token is spent;
    presenting it again revokes the grant."""
    token = _lookup_token(form.get('refresh_token'), 'refresh')
    if token is None or token.grant.client_pk != client.id:
        raise OAuthError('invalid_grant', 'The refresh token is invalid.')
    now = utcnow()
    won = db.session.execute(
        update(OAuthToken)
        .where(OAuthToken.id == token.id, OAuthToken.used_at.is_(None),
               OAuthToken.revoked_at.is_(None), OAuthToken.expires_at > now)
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount == 1
    if not won:
        db.session.refresh(token)
        if token.used_at is not None:
            revoke_grant(token.grant_id)
            db.session.commit()
            raise OAuthError('invalid_grant', 'The refresh token was already used; this '
                                              'connection has been revoked for safety.')
        raise OAuthError('invalid_grant', 'The refresh token has expired or was revoked.')
    grant = token.grant
    if not _grant_usable(grant):
        db.session.commit()
        raise OAuthError('invalid_grant', 'This authorization has been revoked.')
    try:
        _check_token_resource(form, grant)
        if form.get('scope'):
            check_scope(form.get('scope'))
    except OAuthError:
        db.session.rollback()   # a bad request doesn't spend the token
        raise
    return _issue_tokens(grant)


def revoke(client, raw):
    """RFC 7009. Unknown tokens, and tokens of other clients, are ignored."""
    token = _lookup_token(raw)
    if token is None or token.grant.client_pk != client.id:
        return
    if token.kind == 'refresh':
        revoke_grant(token.grant_id)
    elif token.revoked_at is None:
        token.revoked_at = utcnow()
    db.session.commit()


_last_sweep = [0.0]


def sweep(now_s=None):
    """Delete long-dead codes and tokens, and clients nobody ever approved.
    Runs at most every ten minutes per worker; the token endpoint calls it."""
    now_s = time.monotonic() if now_s is None else now_s
    if now_s - _last_sweep[0] < 600:
        return
    _last_sweep[0] = now_s
    cutoff = utcnow() - timedelta(days=1)
    db.session.execute(delete(OAuthCode).where(OAuthCode.expires_at < cutoff))
    db.session.execute(delete(OAuthToken).where(OAuthToken.expires_at < cutoff))
    db.session.execute(delete(OAuthClient).where(
        OAuthClient.created_at < utcnow() - UNUSED_CLIENT_TTL,
        ~select(OAuthGrant.id).where(OAuthGrant.client_pk == OAuthClient.id).exists(),
    ))
    db.session.commit()


# --------------------------------------------------------------------------
# The resource server side: bearer tokens on /mcp
# --------------------------------------------------------------------------
class BearerError(Exception):
    """A request /mcp must refuse with 401. ``error`` is None when no token
    was sent (RFC 6750 section 3.1: then no error code is given)."""

    def __init__(self, error=None, description=''):
        super().__init__(description)
        self.error = error
        self.description = description


def bearer_token(header):
    scheme, _, token = str(header or '').partition(' ')
    if scheme.strip().lower() != 'bearer' or not token.strip():
        return None
    return token.strip()


def authenticate_bearer(header):
    """The live grant for an ``Authorization: Bearer`` header. Raises
    BearerError for a missing, unknown, expired or revoked token, a token
    for another resource, or one whose user is disabled."""
    raw = bearer_token(header)
    if raw is None:
        raise BearerError()
    token = _lookup_token(raw, 'access')
    if token is None or token.revoked_at is not None:
        raise BearerError('invalid_token', 'The access token is invalid or was revoked.')
    if token.expires_at <= utcnow():
        raise BearerError('invalid_token', 'The access token has expired.')
    if token.audience != mcp_remote.resource_url():
        raise BearerError('invalid_token', 'The access token was not issued for this server.')
    grant = token.grant
    if not _grant_usable(grant):
        raise BearerError('invalid_token', 'This connection was disconnected.')
    now = utcnow()
    if grant.last_used_at is None or now - grant.last_used_at > timedelta(minutes=5):
        grant.last_used_at = now
        db.session.commit()
    return grant


# --------------------------------------------------------------------------
# Connected apps (the /account list)
# --------------------------------------------------------------------------
@dataclass
class ConnectedApp:
    client_pk: int
    name: str
    connected_at: object
    last_used_at: object


def connected_apps(user):
    """The apps ``user`` has live grants for, one entry per app, newest first."""
    grants = db.session.execute(
        select(OAuthGrant).where(OAuthGrant.user_id == user.id,
                                 OAuthGrant.revoked_at.is_(None))
        .order_by(OAuthGrant.created_at)
    ).scalars().all()
    apps = {}
    for grant in grants:
        entry = apps.get(grant.client_pk)
        if entry is None:
            apps[grant.client_pk] = ConnectedApp(grant.client_pk,
                                                 client_display_name(grant.client),
                                                 grant.created_at, grant.last_used_at)
        elif grant.last_used_at and (entry.last_used_at is None
                                     or grant.last_used_at > entry.last_used_at):
            entry.last_used_at = grant.last_used_at
    return sorted(apps.values(), key=lambda app: app.connected_at, reverse=True)


def disconnect(user, client_pk):
    """Revoke every live grant ``user`` gave the app. Returns its name, or
    None when the user has no live grant for it. Commits."""
    grants = db.session.execute(
        select(OAuthGrant).where(OAuthGrant.user_id == user.id,
                                 OAuthGrant.client_pk == client_pk,
                                 OAuthGrant.revoked_at.is_(None))
    ).scalars().all()
    if not grants:
        return None
    name = client_display_name(grants[0].client)
    for grant in grants:
        revoke_grant(grant.id)
    db.session.commit()
    return name


def user_for(grant):
    return db.session.get(User, grant.user_id)
