"""Dynamic client registration (RFC 7591), open to anyone.

An app registers itself with a name and one to five redirect URIs and gets a
``client_id``. A registration that names no ``token_endpoint_auth_method``,
or ``none``, is a public client. That is deliberate: RFC 7591's default for
an omitted method is ``client_secret_basic``, but the assistant apps are
public clients using PKCE, and every authorization here needs an S256
challenge anyway. An app that asks for ``client_secret_basic`` or
``client_secret_post`` gets a secret, shown once and stored only as its
sha256.

No flood of registrations can stop a real person connecting:

  * A registration is unapproved until an Allow makes a grant for it.
    Unapproved registrations live OAUTH_UNAPPROVED_TTL (24 hours), then the
    janitor deletes them.
  * At most UNAPPROVED_CAP of them are stored, counted in the database so the
    cap holds across workers. A registration into a full store evicts the
    oldest unapproved one in the same transaction; it never answers 503.
  * Never evicted: an approved client, and an unapproved one that an
    authorization request named in the last 10 minutes (:func:`protect`), so
    a person part way through signing in keeps theirs. Each address may
    protect only its share (``limits.may_protect``), and no more than
    PROTECTED_MAX registrations are protected at once, so however many
    addresses a flood uses, at least half the store stays evictable and
    registration keeps working.
  * If nothing can be evicted all the same, registration answers 429 with
    ``Retry-After``, and the app registers again.
"""
import ipaddress
import json
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

import idna
from sqlalchemy import delete, exists, func, or_, select, text, update

import mcp_remote
from mcp_remote import limits
from models import (OAUTH_UNAPPROVED_TTL, OAuthClient, OAuthGrant, db, hash_token,
                    utcnow)

UNAPPROVED_CAP = 10_000
PROTECTED_MAX = UNAPPROVED_CAP // 2
PROTECTED_FOR = timedelta(seconds=limits.PROTECTED_FOR)

NAME_MAX = 100
MAX_REDIRECT_URIS = 5
MAX_URI = 2000
MAX_BODY = 16 * 1024          # a registration is a few hundred bytes

AUTH_METHODS = ('none', 'client_secret_basic', 'client_secret_post')
GRANT_TYPES = ('authorization_code', 'refresh_token')
SECRET_PREFIX = 'dcs_'

# Private-use schemes accepted by name: real clients' schemes that are not in
# reverse-domain form. Any other scheme is added here on purpose.
NAMED_SCHEMES = frozenset({'cursor', 'vscode', 'vscode-insiders', 'windsurf'})
LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
# A scheme in reverse-domain form (RFC 8252 section 7.1): com.example.app.
_REVERSE_DOMAIN = re.compile(r'[a-z][a-z0-9-]*(\.[a-z0-9-]+)+')

# Serializes the count, eviction and insert of a registration across workers
# on Postgres (pg_advisory_xact_lock; any fixed number of our own).
_REGISTER_LOCK = 0x646F6331


class RegistrationError(Exception):
    """An RFC 7591 error: ``error`` code and description, a 400."""

    def __init__(self, error, description):
        super().__init__(description)
        self.error = error
        self.description = description


class StoreFull(Exception):
    """Every unapproved registration is protected: try again later."""

    def __init__(self, retry_after):
        super().__init__('registration store full')
        self.retry_after = retry_after


# --------------------------------------------------------------------------
# Redirect URIs
# --------------------------------------------------------------------------
class BadRedirectURI(ValueError):
    """Why a string can't be a redirect URI."""


_BAD_HOST = 'names no valid host (a host name or an IP address)'
# A last label a browser reads as a number, so the whole host as an IPv4
# address in some form (WHATWG URL, "ends in a number").
_NUMERIC_LABEL = re.compile(r'[0-9]+|0x[0-9a-f]*')
_LDH_LABEL = re.compile(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?')


def _ascii_host(netloc, hostname):
    """The host of an http(s) URI in the one form a browser goes to: a
    lowercase ASCII host name (an internationalised one in its punycode
    form), an IPv4 address in dotted decimal, or ``[IPv6]``. Raises
    BadRedirectURI for anything ambiguous: a percent sign, an empty label,
    a character no host name may hold, a number a browser would read as an
    IPv4 address that isn't one in plain dotted decimal."""
    if not hostname:
        raise BadRedirectURI('must name a host')
    if '%' in netloc:
        raise BadRedirectURI(_BAD_HOST)
    if netloc.startswith('['):
        try:
            return f'[{ipaddress.IPv6Address(hostname).compressed}]'
        except ValueError:
            raise BadRedirectURI(_BAD_HOST) from None
    try:
        host = idna.encode(hostname, uts46=True, std3_rules=True,
                           transitional=False).decode('ascii').lower()
    except (idna.IDNAError, UnicodeError):
        raise BadRedirectURI(_BAD_HOST) from None
    labels = host.split('.')
    if len(host) > 253 or not all(_LDH_LABEL.fullmatch(label) for label in labels):
        raise BadRedirectURI(_BAD_HOST)
    if _NUMERIC_LABEL.fullmatch(labels[-1]):
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            raise BadRedirectURI(_BAD_HOST) from None
        if str(address) != host:
            raise BadRedirectURI(_BAD_HOST)
    return host


def normalize_redirect_uri(uri):
    """``uri`` as Docist stores, matches and shows it, or BadRedirectURI.

    An allowlist: https with a host; http only to localhost, 127.0.0.1 or
    [::1]; a private-use scheme in reverse-domain form or on NAMED_SCHEMES.
    Never a fragment, user info, a backslash or any space, and no other
    scheme. An http(s) URI's host must be a valid host name or IP address
    and is stored in ASCII (:func:`_ascii_host`), so the host the consent
    page names is the host the browser goes to."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI:
        raise BadRedirectURI(f'must be a non-empty string of at most {MAX_URI} characters')
    if any(ch.isspace() or not ch.isprintable() for ch in uri):
        raise BadRedirectURI('must not contain spaces or control characters')
    if '\\' in uri:
        raise BadRedirectURI('must not contain a backslash')
    if '#' in uri:
        raise BadRedirectURI('must not have a fragment')
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        raise BadRedirectURI('is not a valid URI') from None
    if '@' in parts.netloc or parts.username is not None or parts.password is not None:
        raise BadRedirectURI('must not carry user info')
    scheme = parts.scheme
    if not scheme:
        raise BadRedirectURI('must be an absolute URI')
    if scheme in ('http', 'https'):
        host = _ascii_host(parts.netloc, parts.hostname)
        if scheme == 'http' and host.strip('[]') not in LOOPBACK_HOSTS:
            raise BadRedirectURI('must use https (http is allowed only for localhost, '
                                 '127.0.0.1 and [::1])')
        netloc = host if port is None else f'{host}:{port}'
        return urlunsplit((scheme, netloc, parts.path, parts.query, ''))
    if scheme in NAMED_SCHEMES or _REVERSE_DOMAIN.fullmatch(scheme):
        return scheme + uri[len(scheme):]
    raise BadRedirectURI(f'uses the scheme "{scheme}:", which is not allowed; use https, a '
                         'loopback http address, or an app scheme in reverse-domain form')


def redirect_uri_problem(uri):
    """Why ``uri`` can't be a redirect URI, or None when it can."""
    try:
        normalize_redirect_uri(uri)
    except BadRedirectURI as exc:
        return str(exc)
    return None


def normalized_or_none(uri):
    """:func:`normalize_redirect_uri`, or None for a URI it refuses."""
    try:
        return normalize_redirect_uri(uri)
    except BadRedirectURI:
        return None


def is_loopback(uri):
    """True for an http redirect to the local machine, whose port may vary."""
    parts = urlsplit(uri)
    return parts.scheme == 'http' and (parts.hostname or '').lower() in LOOPBACK_HOSTS


def redirect_uris(client):
    try:
        return list(json.loads(client.redirect_uris))
    except ValueError:
        return []


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------
def _clean_name(value):
    """The declared name on one line of printable text, at most NAME_MAX."""
    printable = ''.join(ch if ch.isprintable() else ' ' for ch in value)
    return ' '.join(printable.split())[:NAME_MAX]


def _list_of_strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def validate(meta):
    """The client fields from RFC 7591 metadata, or RegistrationError."""
    if not isinstance(meta, dict):
        raise RegistrationError('invalid_client_metadata',
                                'Send the client metadata as a JSON object.')
    uris = meta.get('redirect_uris')
    if uris is not None and not _list_of_strings(uris):
        raise RegistrationError('invalid_client_metadata',
                                'redirect_uris must be a list of strings.')
    if not uris:
        raise RegistrationError('invalid_redirect_uri',
                                'redirect_uris must be a list of one to five URIs.')
    if len(uris) > MAX_REDIRECT_URIS:
        raise RegistrationError('invalid_redirect_uri',
                                f'At most {MAX_REDIRECT_URIS} redirect URIs per client.')
    normalized = []
    for uri in uris:
        try:
            normalized.append(normalize_redirect_uri(uri))
        except BadRedirectURI as exc:
            raise RegistrationError('invalid_redirect_uri',
                                    f'Redirect URI {str(uri)[:200]!r} {exc}.') from None
    uris = normalized

    method = meta.get('token_endpoint_auth_method')
    if method is None:
        method = 'none'
    if not isinstance(method, str) or method not in AUTH_METHODS:
        raise RegistrationError('invalid_client_metadata',
                                'token_endpoint_auth_method must be one of: '
                                + ', '.join(AUTH_METHODS) + '.')

    grant_types = meta.get('grant_types', list(GRANT_TYPES))
    if (not _list_of_strings(grant_types) or 'authorization_code' not in grant_types
            or set(grant_types) - set(GRANT_TYPES)):
        raise RegistrationError('invalid_client_metadata',
                                'grant_types may be only authorization_code and '
                                'refresh_token, and must include authorization_code.')
    response_types = meta.get('response_types', ['code'])
    if not _list_of_strings(response_types) or set(response_types) != {'code'}:
        raise RegistrationError('invalid_client_metadata', 'response_types must be ["code"].')
    if 'scope' in meta:
        scope = meta['scope']
        if not isinstance(scope, str) or set(scope.split()) - set(mcp_remote.SCOPES_SUPPORTED):
            raise RegistrationError('invalid_client_metadata',
                                    'scope may name only ' + ' and '.join(
                                        mcp_remote.SCOPES_SUPPORTED) + '.')

    name = meta.get('client_name', '')
    if name is None:
        name = ''
    if not isinstance(name, str):
        raise RegistrationError('invalid_client_metadata', 'client_name must be a string.')
    return {'name': _clean_name(name), 'uris': uris, 'method': method}


def _serialize():
    """Hold the registration lock to the end of the transaction: a Postgres
    advisory lock. On SQLite the first write of the transaction (the expiry
    delete that follows) takes the database's write lock instead."""
    if db.session.get_bind().dialect.name == 'postgresql':
        db.session.execute(text('SELECT pg_advisory_xact_lock(:key)'),
                           {'key': _REGISTER_LOCK})


def _unapproved():
    return OAuthClient.approved_at.is_(None)


def _no_grant():
    return ~exists().where(OAuthGrant.client_pk == OAuthClient.id)


def _unprotected(now):
    return or_(OAuthClient.last_authorize_at.is_(None),
               OAuthClient.last_authorize_at < now - PROTECTED_FOR)


def delete_expired(now):
    """Delete unapproved registrations past OAUTH_UNAPPROVED_TTL."""
    return db.session.execute(
        delete(OAuthClient)
        .where(_unapproved(), OAuthClient.created_at < now - OAUTH_UNAPPROVED_TTL, _no_grant())
        .execution_options(synchronize_session=False)
    ).rowcount


def _make_room(now):
    """Evict the oldest unprotected unapproved registrations until a new one
    fits under UNAPPROVED_CAP. Raises StoreFull when none can go."""
    count = db.session.execute(
        select(func.count()).select_from(OAuthClient).where(_unapproved())
    ).scalar_one()
    need = count - UNAPPROVED_CAP + 1
    for _ in range(3):
        if need <= 0:
            return
        ids = db.session.execute(
            select(OAuthClient.id)
            .where(_unapproved(), _unprotected(now), _no_grant())
            .order_by(OAuthClient.created_at, OAuthClient.id).limit(need)
        ).scalars().all()
        if not ids:
            break
        # The conditions again: an Allow or an /authorize may have reached
        # one of them since the select.
        need -= db.session.execute(
            delete(OAuthClient)
            .where(OAuthClient.id.in_(ids), _unapproved(), _unprotected(now), _no_grant())
            .execution_options(synchronize_session=False)
        ).rowcount
    if need > 0:
        oldest = db.session.execute(
            select(func.min(OAuthClient.last_authorize_at)).where(_unapproved())
        ).scalar_one()
        wait = 60
        if oldest is not None:
            wait = int((oldest + PROTECTED_FOR - now).total_seconds()) + 1
        raise StoreFull(max(1, min(wait, int(PROTECTED_FOR.total_seconds()))))


def register(meta, now=None):
    """Register a client from RFC 7591 metadata and commit it. Returns
    ``(client, secret)``, ``secret`` None for a public client. Raises
    RegistrationError for bad metadata and StoreFull (nothing written) when
    no unapproved registration can be evicted."""
    fields = validate(meta)
    now = now or utcnow()
    try:
        _serialize()
        delete_expired(now)
        _make_room(now)
        secret = None
        client = OAuthClient(
            client_id=secrets.token_urlsafe(24),
            auth_method=fields['method'],
            name=fields['name'],
            redirect_uris=json.dumps(fields['uris']),
            created_at=now,
        )
        if fields['method'] != 'none':
            secret = SECRET_PREFIX + secrets.token_urlsafe(32)
            client.secret_hash = hash_token(secret)
        db.session.add(client)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return client, secret


def response_body(client, secret):
    """The RFC 7591 registration response."""
    body = {
        'client_id': client.client_id,
        'client_id_issued_at': int(client.created_at.timestamp()),
        'client_name': client.name,
        'redirect_uris': redirect_uris(client),
        'grant_types': list(GRANT_TYPES),
        'response_types': ['code'],
        'token_endpoint_auth_method': client.auth_method,
        'scope': ' '.join(mcp_remote.SCOPES_SUPPORTED),
    }
    if secret is not None:
        body['client_secret'] = secret
        body['client_secret_expires_at'] = 0
    return body


def find(client_id):
    """The client with ``client_id``, or None."""
    if not isinstance(client_id, str) or not client_id or len(client_id) > 64:
        return None
    return db.session.execute(
        select(OAuthClient).where(OAuthClient.client_id == client_id)
    ).scalar_one_or_none()


# --------------------------------------------------------------------------
# Protection, the janitor's expiry
# --------------------------------------------------------------------------
def protect(client, ip, now=None):
    """Stamp ``client.last_authorize_at`` for an authorization request from
    ``ip`` that names it, and commit. An unapproved registration is so
    protected from eviction for PROTECTED_FOR, but only within the
    address's share and while fewer than PROTECTED_MAX are protected.
    Returns True when the stamp was written."""
    now = now or utcnow()
    if client.approved_at is None:
        if not limits.may_protect(ip, client.client_id):
            return False
        protected = db.session.execute(
            select(func.count()).select_from(OAuthClient).where(
                _unapproved(), OAuthClient.id != client.id,
                OAuthClient.last_authorize_at >= now - PROTECTED_FOR)
        ).scalar_one()
        if protected >= PROTECTED_MAX:
            return False
    db.session.execute(
        update(OAuthClient).where(OAuthClient.id == client.id)
        .values(last_authorize_at=now).execution_options(synchronize_session=False))
    db.session.commit()
    return True


def sweep(now=None):
    """Delete unapproved registrations past their 24 hours. Commits; returns
    the number deleted."""
    now = now or utcnow()
    try:
        count = delete_expired(now)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return count

