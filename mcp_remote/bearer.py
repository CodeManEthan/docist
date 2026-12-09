"""Who is calling /mcp: the connector's access token, and nothing else.

``/mcp`` reads only ``Authorization: Bearer <access token>``. It never reads
the session cookie, so a page in the person's browser can't be steered into
acting through it, and it never takes an API key; ``/api/v1``, for its part,
never takes a connector token (its keys are looked up in another table).

A token is accepted only when every one of these holds at the moment of the
request, each checked against the database:

  * it is an access token that exists, unexpired (an hour from issue);
  * it was issued for this server's MCP URL (RFC 8707 audience), compared in
    the same canonical form the token endpoint used, so a token minted for
    another resource, or for this server before its MCP URL changed, is
    refused;
  * its grant still exists (Disconnect, a password reset and a reused code
    or refresh token delete it with its tokens) and was used within the
    idle limit;
  * its account exists, is verified and is not disabled.

Any failure is ``invalid_token`` (RFC 6750): the app refreshes or signs in
again. A request with no bearer token at all gets the bare challenge.
"""
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select, update

import mcp_remote
from mcp_remote import oauth
from models import OAUTH_TTL, OAuthGrant, OAuthToken, User, db, hash_token, utcnow

# A grant's last use is stamped at most this often: it feeds only the 30-day
# idle limit and the "last used" line under Connected apps.
STAMP_EVERY = timedelta(minutes=1)
_MAX_TOKEN = 200


@dataclass(frozen=True)
class Caller:
    """Who a /mcp request is from: plain ids, read before the stamp's
    commit, so nothing the commit expires is read again later."""
    grant_id: int
    user_id: int


class BearerError(Exception):
    """A /mcp request to refuse with 401. ``error`` is None when no bearer
    token was sent (RFC 6750 section 3.1: no error code then)."""

    def __init__(self, error=None, description=''):
        super().__init__(description or 'No bearer token.')
        self.error = error
        self.description = description


def token_from(header):
    """The token of an ``Authorization: Bearer <token>`` header, or None
    when the header is absent or of another scheme."""
    scheme, _, token = str(header or '').partition(' ')
    token = token.strip()
    if scheme.strip().lower() != 'bearer' or not token:
        return None
    return token


def _invalid(description):
    return BearerError('invalid_token', description)


def authenticate(header, now=None):
    """The Caller of the request's Authorization header. Raises
    BearerError. Stamps the grant's last use (at most every STAMP_EVERY)
    and commits that stamp, so the request holds no open write after it."""
    now = now or utcnow()
    raw = token_from(header)
    if raw is None:
        raise BearerError()
    if not raw.startswith(oauth.ACCESS_PREFIX) or len(raw) > _MAX_TOKEN:
        raise _invalid('The access token is invalid.')
    token = db.session.execute(
        select(OAuthToken).where(OAuthToken.token_hash == hash_token(raw),
                                 OAuthToken.kind == 'access')).scalar_one_or_none()
    if token is None:
        raise _invalid('The access token is invalid or was revoked.')
    if token.expires_at <= now:
        raise _invalid('The access token has expired.')
    if not oauth.resource_is_current(token.resource):
        raise _invalid('The access token was not issued for this server.')
    if mcp_remote.SCOPE not in (token.scope or '').split():
        raise _invalid('The access token does not carry the docist scope.')
    grant = db.session.get(OAuthGrant, token.grant_id)
    if grant is None:
        raise _invalid('This connection was ended. Connect the app again.')
    if grant.last_used_at + OAUTH_TTL['refresh'] <= now:
        raise _invalid('This connection went unused too long. Connect the app again.')
    user = db.session.get(User, grant.user_id)
    if user is None or user.disabled or not user.is_verified:
        raise _invalid('This account can no longer use connected apps.')
    caller = Caller(grant_id=grant.id, user_id=user.id)
    if grant.last_used_at <= now - STAMP_EVERY:
        db.session.execute(
            update(OAuthGrant)
            .where(OAuthGrant.id == grant.id, OAuthGrant.last_used_at <= now - STAMP_EVERY)
            .values(last_used_at=now).execution_options(synchronize_session=False))
    db.session.commit()
    return caller
