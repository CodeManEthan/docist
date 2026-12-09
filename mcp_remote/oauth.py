"""The authorization code flow: the authorization request, one-time codes,
tokens, revocation, and the cleanup of sign-in rows.

The rules, and what each defends:

  * An authorization request is checked whole before anything is shown. An
    unknown ``client_id`` or a ``redirect_uri`` that doesn't match a
    registered one is an error page, never a redirect, so Docist can't be
    used to send a person anywhere an app didn't register. The match is
    exact, except the port of a loopback redirect (RFC 8252 section 7.3).
  * PKCE with S256 only, on every authorization: a stolen code is useless
    without the verifier.
  * The resource is the connector's one MCP URL (RFC 8707); a request naming
    any other gets ``invalid_target``, and every grant and token records it.
  * A code is 256 random bits, stored as sha256, valid 5 minutes, bound to
    its grant (client, account, resource, scope), the exact redirect URI and
    the challenge. It is spent by one conditional UPDATE, so two workers
    can't both redeem it, and a second redemption ends the grant and every
    token issued from it.
  * Every refresh rotates both tokens. A refresh token presented again ends
    its whole grant, with no grace window.
  * Ending a grant deletes it with its codes and tokens; nothing revoked is
    kept. At most MAX_GRANTS per account: the next Allow ends the least
    recently used.
  * Codes and tokens are issued under the account's row lock
    (``utils.billing.lock_user``), which account deletion holds from start
    to commit, so a refresh during a deletion waits, then finds nothing.

Rows are deleted in ``CONNECTOR_DELETE_ORDER`` (tokens, codes, grants, then
clients), as account deletion does, so no two such transactions take row
locks in opposite orders.
"""
import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import unquote, urlsplit

from sqlalchemy import and_, delete, exists, func, or_, select, update

import mcp_remote
from mcp_remote import clients
from models import (OAUTH_EXPIRED_KEPT, OAUTH_TTL, OAuthClient, OAuthCode, OAuthGrant,
                    OAuthToken, db, hash_token, utcnow)
from utils.billing import lock_user

MAX_GRANTS = 20
ACCESS_PREFIX = 'dca_'
REFRESH_PREFIX = 'dcr_'

# The parameters of an authorization request; the consent form posts them
# back and the POST checks them all again.
REQUEST_FIELDS = ('response_type', 'client_id', 'redirect_uri', 'code_challenge',
                  'code_challenge_method', 'state', 'scope', 'resource')
# An S256 challenge is base64url; a verifier is RFC 7636's unreserved set.
_CHALLENGE = re.compile(r'[A-Za-z0-9_-]{43,128}')
_VERIFIER = re.compile(r'[A-Za-z0-9._~-]{43,128}')
_MAX_TOKEN = 200


class OAuthError(Exception):
    """An OAuth error: ``error`` code, description, HTTP status."""

    def __init__(self, error, description, status=400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status

    def body(self):
        return {'error': self.error, 'error_description': self.description}


class RedirectError(OAuthError):
    """An authorization error that goes back to the app's validated
    redirect URI, with ``state``."""

    def __init__(self, error, description, redirect_uri, state):
        super().__init__(error, description)
        self.redirect_uri = redirect_uri
        self.state = state


@dataclass
class AuthRequest:
    client: OAuthClient
    redirect_uri: str
    state: str | None
    code_challenge: str
    resource: str
    scope: str
    fields: dict


# --------------------------------------------------------------------------
# Small rules
# --------------------------------------------------------------------------
def canonical_resource(raw):
    """``raw`` as a comparable URI (lowercase scheme and host, no trailing
    slash), or None when it is not an absolute http(s) URI without query or
    fragment."""
    if not isinstance(raw, str):
        return None
    try:
        parts = urlsplit(raw.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    if (scheme not in ('http', 'https') or not host or parts.query or parts.fragment
            or parts.username is not None):
        return None
    netloc = f'[{host}]' if ':' in host else host
    if port is not None:
        netloc += f':{port}'
    return f'{scheme}://{netloc}{parts.path.rstrip("/")}'


def check_resource(values):
    """The resource for the ``resource`` parameters given (RFC 8707): none
    means the MCP URL; each one given must be it. Else ``invalid_target``."""
    ours = mcp_remote.resource_url()
    for value in values:
        if canonical_resource(value) != canonical_resource(ours):
            raise OAuthError('invalid_target',
                             f'The only resource here is {ours}.')
    return ours


def resource_is_current(resource):
    """True when ``resource`` (a grant's) is today's MCP URL."""
    return canonical_resource(resource) == canonical_resource(mcp_remote.resource_url())


def check_scope(raw):
    """The scope granted for a requested one: always ``docist``. A request
    may name ``docist`` and ``offline_access`` (refresh tokens are always
    issued); anything else is ``invalid_scope``."""
    if raw is not None and not isinstance(raw, str):
        raise OAuthError('invalid_scope', 'scope must be a string.')
    if set((raw or '').split()) - set(mcp_remote.SCOPES_SUPPORTED):
        raise OAuthError('invalid_scope', 'scope may name only '
                         + ' and '.join(mcp_remote.SCOPES_SUPPORTED) + '.')
    return mcp_remote.SCOPE


def s256(verifier):
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


def _loopback_key(uri):
    """A loopback redirect without its port: what must match exactly."""
    parts = urlsplit(uri)
    return parts.scheme, (parts.hostname or '').lower(), parts.path, parts.query


def match_redirect(client, requested):
    """The redirect URI to use, in its stored (normalized) form, when
    ``requested``, normalized by the same parser as registration, is one of
    ``client``'s registered redirect URIs character for character, or a
    loopback one that differs from a registered loopback URI only in its
    port. Else None."""
    requested = clients.normalized_or_none(requested)
    if requested is None:
        return None
    registered = clients.redirect_uris(client)
    if requested in registered:
        return requested
    if clients.is_loopback(requested):
        key = _loopback_key(requested)
        if any(clients.is_loopback(uri) and _loopback_key(uri) == key for uri in registered):
            return requested
    return None


def redirect_host(uri):
    """What the consent page and Connected apps name as where the person is
    sent back to: the host in the ASCII form the browser goes to."""
    uri = clients.normalized_or_none(uri)
    if uri is None:
        return 'an address Docist no longer accepts'
    parts = urlsplit(uri)
    if parts.scheme == 'https':
        return parts.netloc
    if parts.scheme == 'http':
        return f'{parts.netloc} (a program on this computer)'
    return f'{parts.scheme}: (an app on this device)'


def client_name(client):
    return client.name or 'An unnamed app'


# --------------------------------------------------------------------------
# The authorization request
# --------------------------------------------------------------------------
def check_authorize(params):
    """Check an authorization request (query or form parameters, a
    MultiDict). Returns an AuthRequest.

    Raises OAuthError, shown to the person and never redirected, when the
    client or the redirect URI can't be trusted, and RedirectError for every
    other problem, which goes back to the app."""
    for key in ('client_id', 'redirect_uri'):
        if len(params.getlist(key)) > 1:
            raise OAuthError('invalid_request', f'The request names {key} more than once.')
    client = clients.find(params.get('client_id'))
    if client is None:
        raise OAuthError('invalid_client', 'This app is not registered with Docist, or '
                                           'its registration has expired. Start connecting '
                                           'it again from the app.')
    redirect_uri = match_redirect(client, params.get('redirect_uri'))
    if redirect_uri is None:
        raise OAuthError('invalid_request', "The app's redirect address doesn't match one "
                                            'it registered, so Docist will not send you '
                                            'there.')
    state = params.get('state')

    def fail(error, description):
        raise RedirectError(error, description, redirect_uri, state)

    for key in REQUEST_FIELDS:
        if key != 'resource' and len(params.getlist(key)) > 1:
            fail('invalid_request', f'{key} is given more than once.')
    if params.get('response_type') != 'code':
        fail('unsupported_response_type', 'Only response_type=code is supported.')
    challenge = params.get('code_challenge')
    if not challenge:
        fail('invalid_request', 'PKCE is required: send a code_challenge.')
    if params.get('code_challenge_method') != 'S256':
        fail('invalid_request', 'code_challenge_method must be S256.')
    if not _CHALLENGE.fullmatch(challenge):
        fail('invalid_request', 'code_challenge must be 43 to 128 base64url characters.')
    try:
        resource = check_resource(params.getlist('resource'))
        scope = check_scope(params.get('scope'))
    except OAuthError as exc:
        fail(exc.error, exc.description)
    fields = {key: params.get(key) for key in REQUEST_FIELDS if params.get(key) is not None}
    fields['redirect_uri'] = redirect_uri
    return AuthRequest(client=client, redirect_uri=redirect_uri, state=state,
                       code_challenge=challenge, resource=resource, scope=scope,
                       fields=fields)


def _stamp_clients(client_pks, now, approve=None):
    """Stamp ``last_grant_at`` on these clients, one at a time in id order
    (so two transactions stamping the same clients never wait on each other
    in a circle); ``approve`` is also marked approved. Returns the ids of
    clients no longer there."""
    gone = []
    for pk in sorted(set(client_pks) | ({approve} if approve is not None else set())):
        values = {'last_grant_at': now}
        if pk == approve:
            values['approved_at'] = func.coalesce(OAuthClient.approved_at, now)
        done = db.session.execute(
            update(OAuthClient).where(OAuthClient.id == pk).values(**values)
            .execution_options(synchronize_session=False)).rowcount
        if not done:
            gone.append(pk)
    return gone


def _delete_grants(grant_ids, now, stamp=True):
    """Delete these grants with their tokens and codes, in that order, and
    (``stamp``) stamp their clients. The caller holds the account's lock and
    commits. Returns ``(grants deleted, their client ids)``."""
    grant_ids = list(grant_ids)
    if not grant_ids:
        return 0, []
    client_pks = list(db.session.execute(
        select(OAuthGrant.client_pk).where(OAuthGrant.id.in_(grant_ids))).scalars())
    for model in (OAuthToken, OAuthCode):
        db.session.execute(delete(model).where(model.grant_id.in_(grant_ids))
                           .execution_options(synchronize_session=False))
    count = db.session.execute(delete(OAuthGrant).where(OAuthGrant.id.in_(grant_ids))
                               .execution_options(synchronize_session=False)).rowcount
    if stamp:
        _stamp_clients(client_pks, now)
    return count, client_pks


def issue_code(user_id, req, now=None):
    """The Allow: make a grant for ``req`` and return a one-time code for it.
    Commits.

    Under the account's lock: refuses an account that is gone, disabled or
    unverified; ends the least recently used grants past MAX_GRANTS - 1;
    marks the client approved (refusing one evicted or expired since the
    page was shown); then writes the grant and the code."""
    now = now or utcnow()
    try:
        user = lock_user(user_id)
        if user is None or user.disabled or not user.is_verified:
            raise OAuthError('access_denied', 'This account can no longer connect apps.', 403)
        live = list(db.session.execute(
            select(OAuthGrant.id).where(OAuthGrant.user_id == user_id)
            .order_by(OAuthGrant.last_used_at, OAuthGrant.id)).scalars())
        over = len(live) - (MAX_GRANTS - 1)
        _, ended_clients = _delete_grants(live[:max(0, over)], now, stamp=False)
        if req.client.id in _stamp_clients(ended_clients, now, approve=req.client.id):
            raise OAuthError('invalid_client', 'This app registration expired before you '
                                               'chose Allow. Start connecting it again from '
                                               'the app.')
        grant = OAuthGrant(user_id=user_id, client_pk=req.client.id,
                           redirect_uri=req.redirect_uri, scope=req.scope,
                           resource=req.resource, created_at=now, last_used_at=now)
        db.session.add(grant)
        db.session.flush()
        raw = secrets.token_urlsafe(32)
        db.session.add(OAuthCode(code_hash=hash_token(raw), grant_id=grant.id,
                                 redirect_uri=req.redirect_uri,
                                 code_challenge=req.code_challenge, created_at=now,
                                 expires_at=now + OAUTH_TTL['code']))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return raw


# --------------------------------------------------------------------------
# The token endpoint
# --------------------------------------------------------------------------
def authenticate_client(form, authorization):
    """The client of a token or revocation request. A public client names
    itself by ``client_id``; a confidential one must send its secret, by
    HTTP Basic or in the form. Raises ``invalid_client`` (401)."""
    client_id, secret = form.get('client_id'), form.get('client_secret')
    scheme, _, value = str(authorization or '').partition(' ')
    if scheme.lower() == 'basic':
        try:
            decoded = base64.b64decode(value.strip(), validate=True).decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            raise OAuthError('invalid_client', 'Malformed Basic credentials.', 401) from None
        basic_id, colon, basic_secret = decoded.partition(':')
        if not colon:
            raise OAuthError('invalid_client', 'Malformed Basic credentials.', 401)
        basic_id, basic_secret = unquote(basic_id), unquote(basic_secret)
        if client_id is not None and client_id != basic_id:
            raise OAuthError('invalid_request', 'Two different client ids were sent.')
        if secret is not None:
            raise OAuthError('invalid_request', 'Send the client secret only once.')
        client_id, secret = basic_id, basic_secret
    client = clients.find(client_id)
    if client is None:
        raise OAuthError('invalid_client', 'Unknown client.', 401)
    if client.secret_hash is not None:
        if not secret or not hmac.compare_digest(hash_token(secret), client.secret_hash):
            raise OAuthError('invalid_client', 'Client authentication failed.', 401)
    return client


def _lookup(model, column, raw, **where):
    if not isinstance(raw, str) or not raw or len(raw) > _MAX_TOKEN:
        return None
    query = select(model).where(column == hash_token(raw))
    for name, value in where.items():
        query = query.where(getattr(model, name) == value)
    return db.session.execute(query).scalar_one_or_none()


def _grant_exists(grant_id):
    return db.session.execute(
        select(OAuthGrant.id).where(OAuthGrant.id == grant_id)).first() is not None


def _issue_tokens(grant, now):
    """A new access token and refresh token for ``grant``, which is stamped
    as used. The caller holds the account's lock and commits."""
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    for raw, kind in ((access, 'access'), (refresh, 'refresh')):
        db.session.add(OAuthToken(token_hash=hash_token(raw), kind=kind, grant_id=grant.id,
                                  resource=grant.resource, scope=grant.scope,
                                  created_at=now, expires_at=now + OAUTH_TTL[kind]))
    db.session.flush()
    db.session.execute(update(OAuthGrant).where(OAuthGrant.id == grant.id)
                       .values(last_used_at=now)
                       .execution_options(synchronize_session=False))
    return {
        'access_token': access,
        'token_type': 'Bearer',
        'expires_in': int(OAUTH_TTL['access'].total_seconds()),
        'refresh_token': refresh,
        'scope': grant.scope,
    }


def _check_account(user, grant):
    """Refuse tokens for an account that is gone, disabled or unverified,
    or a grant for an MCP URL that is no longer this server's."""
    if user is None or user.disabled or not user.is_verified:
        raise OAuthError('invalid_grant', 'This account can no longer use connected apps.')
    if not resource_is_current(grant.resource):
        raise OAuthError('invalid_target', 'This grant was made for another resource. '
                                           'Connect the app again.')


def _spent_state(model, row_id):
    """``(exists, used_at)`` of a code or token, read afresh."""
    row = db.session.execute(select(model.used_at).where(model.id == row_id)).first()
    return (row is not None), (row[0] if row is not None else None)


def exchange_code(client, form, now=None):
    """``grant_type=authorization_code``: tokens for a code, its PKCE
    verifier and the same redirect URI. Commits."""
    now = now or utcnow()
    raw, redirect_uri = form.get('code'), form.get('redirect_uri')
    if not raw:
        raise OAuthError('invalid_request', 'code is missing.')
    if not redirect_uri:
        raise OAuthError('invalid_request', 'redirect_uri is missing.')
    check_resource(form.getlist('resource'))
    code = _lookup(OAuthCode, OAuthCode.code_hash, raw)
    grant = db.session.get(OAuthGrant, code.grant_id) if code is not None else None
    if grant is None or grant.client_pk != client.id:
        db.session.rollback()
        raise OAuthError('invalid_grant', 'The authorization code is invalid.')
    try:
        user = lock_user(grant.user_id)
        spent = db.session.execute(
            update(OAuthCode)
            .where(OAuthCode.id == code.id, OAuthCode.used_at.is_(None),
                   OAuthCode.expires_at > now)
            .values(used_at=now).execution_options(synchronize_session=False)
        ).rowcount == 1
        if not spent:
            there, used_at = _spent_state(OAuthCode, code.id)
            if there and used_at is not None:
                # A second redemption: someone else may hold the code. End
                # everything the first one was given.
                _delete_grants([grant.id], now)
                db.session.commit()
                raise OAuthError('invalid_grant', 'The authorization code was already '
                                                  'used; the connection it made is ended.')
            raise OAuthError('invalid_grant', 'The authorization code has expired.')
        # The code is spent from here, whatever else is wrong with the request.
        failure = None
        verifier = form.get('code_verifier') or ''
        if not _VERIFIER.fullmatch(verifier):
            failure = OAuthError('invalid_grant', 'code_verifier is missing or malformed.')
        elif not hmac.compare_digest(s256(verifier), code.code_challenge):
            failure = OAuthError('invalid_grant', 'code_verifier does not match the code '
                                                  'challenge.')
        elif clients.normalized_or_none(redirect_uri) != code.redirect_uri:
            failure = OAuthError('invalid_grant', 'redirect_uri does not match the '
                                                  'authorization request.')
        elif not _grant_exists(grant.id):
            failure = OAuthError('invalid_grant', 'This connection was ended.')
        else:
            try:
                _check_account(user, grant)
            except OAuthError as exc:
                failure = exc
        if failure is not None:
            db.session.commit()
            raise failure
        body = _issue_tokens(grant, now)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return body


def refresh(client, form, now=None):
    """``grant_type=refresh_token``: rotate. The refresh token is spent and a
    new pair issued; presenting a spent one again ends its grant. Commits."""
    now = now or utcnow()
    raw = form.get('refresh_token')
    if not raw:
        raise OAuthError('invalid_request', 'refresh_token is missing.')
    check_resource(form.getlist('resource'))
    check_scope(form.get('scope'))
    token = _lookup(OAuthToken, OAuthToken.token_hash, raw, kind='refresh')
    grant = db.session.get(OAuthGrant, token.grant_id) if token is not None else None
    if grant is None or grant.client_pk != client.id:
        db.session.rollback()
        raise OAuthError('invalid_grant', 'The refresh token is invalid.')
    try:
        user = lock_user(grant.user_id)
        if not _grant_exists(grant.id):
            raise OAuthError('invalid_grant', 'This connection was ended.')
        _check_account(user, grant)
        spent = db.session.execute(
            update(OAuthToken)
            .where(OAuthToken.id == token.id, OAuthToken.used_at.is_(None),
                   OAuthToken.expires_at > now)
            .values(used_at=now).execution_options(synchronize_session=False)
        ).rowcount == 1
        if not spent:
            there, used_at = _spent_state(OAuthToken, token.id)
            if there and used_at is not None:
                _delete_grants([grant.id], now)
                db.session.commit()
                raise OAuthError('invalid_grant', 'The refresh token was already used; '
                                                  'this connection is ended for safety.')
            raise OAuthError('invalid_grant', 'The refresh token has expired.')
        body = _issue_tokens(grant, now)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return body


def revoke(client, raw, now=None):
    """RFC 7009. A refresh token ends its grant; an access token ends
    itself. Unknown tokens and other clients' tokens change nothing.
    Commits."""
    now = now or utcnow()
    token = _lookup(OAuthToken, OAuthToken.token_hash, raw)
    grant = db.session.get(OAuthGrant, token.grant_id) if token is not None else None
    if grant is None or grant.client_pk != client.id:
        db.session.rollback()
        return False
    try:
        lock_user(grant.user_id)
        if token.kind == 'refresh':
            _delete_grants([grant.id], now)
        else:
            db.session.execute(delete(OAuthToken).where(OAuthToken.id == token.id)
                               .execution_options(synchronize_session=False))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return True


# --------------------------------------------------------------------------
# Ending grants from the account side
# --------------------------------------------------------------------------
def end_grants(user_id, grant_ids=None, now=None):
    """End ``user_id``'s grants (all of them, or those of ``grant_ids`` that
    are theirs) with their codes and tokens, under the account's lock. The
    caller commits. Returns the number of grants ended."""
    now = now or utcnow()
    lock_user(user_id)
    query = select(OAuthGrant.id).where(OAuthGrant.user_id == user_id)
    if grant_ids is not None:
        query = query.where(OAuthGrant.id.in_(list(grant_ids)))
    count, _ = _delete_grants(db.session.execute(query).scalars().all(), now)
    return count


# --------------------------------------------------------------------------
# The janitor
# --------------------------------------------------------------------------
def sweep(retention_days, now=None):
    """Delete, in CONNECTOR_DELETE_ORDER, in one transaction:

      * codes and tokens OAUTH_EXPIRED_KEPT past their expiry, and every code
        and token of a grant unused for OAUTH_TTL['refresh'] (30 days);
      * grants unused that long, and grants left with no code or token once
        theirs expired (an Allow whose code was never redeemed);
      * unapproved registrations past their 24 hours, and approved clients
        with no grant whose last one ended ``retention_days`` ago (kept for
        good when ``retention_days`` is 0, which turns cleanup off).

    Every DELETE carries its conditions, so a refresh or an Allow that
    reaches a row first keeps it. Commits; returns the counts per table.
    """
    now = now or utcnow()
    idle_cutoff = now - OAUTH_TTL['refresh']
    dead_cutoff = now - OAUTH_EXPIRED_KEPT
    idle = select(OAuthGrant.id).where(OAuthGrant.last_used_at < idle_cutoff)
    counts = {}
    try:
        for name, model in (('oauth_tokens', OAuthToken), ('oauth_codes', OAuthCode)):
            counts[name] = db.session.execute(
                delete(model).where(or_(model.expires_at < dead_cutoff,
                                        model.grant_id.in_(idle)))
                .execution_options(synchronize_session=False)).rowcount

        empty = and_(~exists().where(OAuthToken.grant_id == OAuthGrant.id),
                     ~exists().where(OAuthCode.grant_id == OAuthGrant.id))
        ending = and_(empty, or_(OAuthGrant.last_used_at < idle_cutoff,
                                 OAuthGrant.created_at < dead_cutoff - OAUTH_TTL['code']))
        rows = db.session.execute(select(OAuthGrant.id, OAuthGrant.client_pk)
                                  .where(ending)).all()
        counts['oauth_grants'] = 0
        if rows:
            counts['oauth_grants'] = db.session.execute(
                delete(OAuthGrant).where(OAuthGrant.id.in_([r[0] for r in rows]), ending)
                .execution_options(synchronize_session=False)).rowcount
            _stamp_clients([r[1] for r in rows], now)

        removed = clients.delete_expired(now)
        if retention_days and retention_days > 0:
            removed += db.session.execute(
                delete(OAuthClient).where(
                    OAuthClient.approved_at.is_not(None),
                    func.coalesce(OAuthClient.last_grant_at, OAuthClient.approved_at)
                    < now - timedelta(days=retention_days),
                    ~exists().where(OAuthGrant.client_pk == OAuthClient.id))
                .execution_options(synchronize_session=False)).rowcount
        counts['oauth_clients'] = removed
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return counts
