"""Database models: users, API keys, daily usage counters, email tokens,
billing subscriptions, processed billing webhooks, pending revokes, the
remote connector's sign-in clients, grants, codes and tokens, and its /files
store's file rows.

One ``db = SQLAlchemy()`` instance, bound to the app in app.py. The helpers on
each model are the interface the auth, account and metering code builds on.

Commit discipline: Flask-SQLAlchemy rolls back uncommitted work when the app
context ends, so every write is committed explicitly at a named point. The
helpers here only stage changes (``add`` / ``UPDATE``) and leave the commit to
the caller -- except ``ApiKey.lookup``, which commits its own ``last_used_at``
so the stamp survives whatever the request does next.

Timestamps are naive UTC ``DateTime`` values (SQLite has no time zones).
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()

API_KEY_PREFIX = 'dk_'
TOKEN_TTL = {
    'verify': timedelta(hours=48),
    'reset': timedelta(hours=1),
}


def utcnow():
    """The current UTC time as a naive datetime (the form every column stores)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hash_token(raw):
    """sha256 hex of a raw key or token -- the only form kept at rest."""
    return hashlib.sha256((raw or '').encode()).hexdigest()


def database_url(env):
    """The SQLAlchemy URL for ``env`` (a mapping such as ``os.environ``).

    Unset -> a SQLite file that Flask-SQLAlchemy places in ``instance/``.
    ``postgres://`` (Railway's scheme, dropped by SQLAlchemy 2) and a bare
    ``postgresql://`` (which would pick psycopg2, not installed) both become
    ``postgresql+psycopg://``.
    """
    url = (env.get('DATABASE_URL') or '').strip()
    if not url:
        return 'sqlite:///docist.db'
    for scheme in ('postgres://', 'postgresql://'):
        if url.startswith(scheme):
            return 'postgresql+psycopg://' + url[len(scheme):]
    return url


def _initial_epoch():
    """A random starting ``session_epoch``, so a cookie left over from a
    deleted account can never match a later account that gets the same id."""
    return secrets.randbelow(2 ** 30)


class User(db.Model):
    __tablename__ = 'users'
    # SQLite would otherwise hand a deleted account's id to the next sign-up
    # (Postgres sequences never reuse ids). Applies to new databases only.
    __table_args__ = {'sqlite_autoincrement': True}

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(254), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    verified_at = db.Column(db.DateTime, nullable=True)
    plan = db.Column(db.String(20), nullable=False, default='free')
    session_epoch = db.Column(db.Integer, nullable=False, default=_initial_epoch)
    disabled = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    @staticmethod
    def normalize_email(email):
        return (email or '').strip().lower()

    def set_password(self, pw):
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw or '')

    def bump_epoch(self):
        """Invalidate every session issued for this user so far."""
        self.session_epoch = (self.session_epoch or 0) + 1

    @property
    def is_verified(self):
        return self.verified_at is not None

    @property
    def is_paid(self):
        return (self.plan or 'free') != 'free'


class ApiKey(db.Model):
    __tablename__ = 'api_keys'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    label = db.Column(db.String(60), nullable=False, default='')
    prefix = db.Column(db.String(12), nullable=False)
    key_hash = db.Column(db.String(64), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship('User')

    @classmethod
    def issue(cls, user, label):
        """Create a key for ``user``; return ``(raw, key)``. Caller commits.

        The raw key is shown once and never stored: 256 bits of entropy make a
        plain sha256 enough at rest.
        """
        raw = API_KEY_PREFIX + secrets.token_urlsafe(32)
        key = cls(
            user_id=user.id, label=(label or '')[:60], prefix=raw[:12],
            key_hash=hash_token(raw),
        )
        db.session.add(key)
        return raw, key

    @classmethod
    def lookup(cls, raw):
        """The live key for ``raw``, or None if unknown, revoked or its user is
        disabled. Stamps and commits ``last_used_at`` on a hit."""
        if not raw:
            return None
        key = db.session.execute(
            select(cls).join(User, User.id == cls.user_id).where(
                cls.key_hash == hash_token(raw),
                cls.revoked_at.is_(None),
                User.disabled.is_(False),
            )
        ).scalar_one_or_none()
        if key is not None:
            key.last_used_at = utcnow()
            db.session.commit()
        return key

    @classmethod
    def revoke_all(cls, user):
        """Revoke every live key ``user`` holds. Caller commits."""
        db.session.execute(
            update(cls)
            .where(cls.user_id == user.id, cls.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )


class Usage(db.Model):
    """One row per subject per UTC day: how many metered operations succeeded."""
    __tablename__ = 'usage'

    subject = db.Column(db.String(64), primary_key=True)
    day = db.Column(db.Date, primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)

    @classmethod
    def get(cls, subject, day):
        count = db.session.execute(
            select(cls.count).where(cls.subject == subject, cls.day == day)
        ).scalar_one_or_none()
        return count or 0

    @classmethod
    def _bump(cls, subject, day):
        return db.session.execute(
            update(cls)
            .where(cls.subject == subject, cls.day == day)
            .values(count=cls.count + 1)
        ).rowcount

    @classmethod
    def decrement(cls, subject, day):
        """Take one off the counter, never below zero. Caller commits."""
        db.session.execute(
            update(cls)
            .where(cls.subject == subject, cls.day == day, cls.count > 0)
            .values(count=cls.count - 1)
        )

    @classmethod
    def increment(cls, subject, day):
        """Add one to the counter, creating the row on first use. Caller commits.

        UPDATE first; if no row exists, INSERT; if a concurrent request inserted
        it in between, the INSERT's savepoint rolls back and the UPDATE runs
        again. The same statements work on SQLite and Postgres.
        """
        if cls._bump(subject, day):
            return
        try:
            with db.session.begin_nested():
                db.session.add(cls(subject=subject, day=day, count=1))
        except IntegrityError:
            cls._bump(subject, day)


class EmailToken(db.Model):
    __tablename__ = 'email_tokens'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    purpose = db.Column(db.String(10), nullable=False)  # 'verify' | 'reset'
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    user = db.relationship('User')

    @classmethod
    def issue(cls, user, purpose):
        """Create a ``purpose`` token for ``user``; return the raw token.

        A new reset token supersedes every earlier unused one. Caller commits.
        """
        now = utcnow()
        if purpose == 'reset':
            db.session.execute(
                update(cls)
                .where(cls.user_id == user.id, cls.purpose == 'reset',
                       cls.used_at.is_(None))
                .values(used_at=now)
            )
        raw = secrets.token_urlsafe(32)
        db.session.add(cls(
            user_id=user.id, purpose=purpose, token_hash=hash_token(raw),
            expires_at=now + TOKEN_TTL[purpose],
        ))
        return raw

    @classmethod
    def peek(cls, raw, purpose):
        """The user a live token belongs to, without using it up (or None)."""
        token = db.session.execute(
            select(cls).where(
                cls.token_hash == hash_token(raw), cls.purpose == purpose,
                cls.used_at.is_(None), cls.expires_at > utcnow(),
            )
        ).scalar_one_or_none()
        return token.user if token is not None else None

    @classmethod
    def consume(cls, raw, purpose):
        """Use up a live token and return its user, or None. Caller commits.

        The single-use check and the use are one conditional UPDATE, never a
        read followed by a write, so two concurrent consumers cannot both win.
        """
        if not raw:
            return None
        now = utcnow()
        digest = hash_token(raw)
        result = db.session.execute(
            update(cls)
            .where(cls.token_hash == digest, cls.purpose == purpose,
                   cls.used_at.is_(None), cls.expires_at > now)
            .values(used_at=now)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            return None
        token = db.session.execute(
            select(cls).where(cls.token_hash == digest)
        ).scalar_one()
        return token.user


class BillingSubscription(db.Model):
    """One user's Polar subscription, as the newest applied webhook left it.

    A table of its own because ``db.create_all`` never alters ``users``. The
    plan itself still lives in ``User.plan``; this row is what the account
    page shows (renews on, ends on, ended) and what a webhook compares an
    incoming event's time against, so an older event delivered late never
    overwrites a newer one. The user is matched to Polar only by its id,
    sent to Polar as the external customer id.
    """
    __tablename__ = 'billing_subscriptions'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), primary_key=True)
    polar_subscription_id = db.Column(db.String(64), nullable=True)
    status = db.Column(db.String(32), nullable=True)
    current_period_end = db.Column(db.DateTime, nullable=True)
    cancel_at_period_end = db.Column(db.Boolean, nullable=False, default=False)
    ends_at = db.Column(db.DateTime, nullable=True)
    last_event_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class ProcessedWebhook(db.Model):
    """A Polar ``webhook-id`` whose event has been handled, so a redelivery
    is answered ``duplicate`` and changes nothing. The id is stored in the
    same transaction as the event's own changes, so an event whose handling
    failed is handled again when Polar retries it. Holds no personal data."""
    __tablename__ = 'billing_webhook_events'

    webhook_id = db.Column(db.String(255), primary_key=True)
    event_type = db.Column(db.String(64), nullable=False, default='')
    received_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class BillingPendingRevoke(db.Model):
    """A Polar subscription that has to be revoked and is not yet.

    A webhook that finds a still-charging subscription whose account no
    longer exists revokes it at Polar at once; when that call fails, the
    subscription lands here, one row per subscription, and the hourly
    janitor (utils/billing.retry_pending_revokes) tries again until Polar
    confirms it revoked, then deletes the row. Holds Polar's subscription id
    and the retry bookkeeping only: no user id, no email.
    """
    __tablename__ = 'billing_pending_revokes'

    polar_subscription_id = db.Column(db.String(64), primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    last_attempt_at = db.Column(db.DateTime, nullable=True)
    # The failure's kind only (an exception class name), never its message.
    last_error = db.Column(db.String(64), nullable=True)
    # When the once-a-day "still not revoked" error was last logged.
    last_alert_at = db.Column(db.DateTime, nullable=True)


# --------------------------------------------------------------------------
# The remote connector's sign-in: Docist is the OAuth server an assistant's
# app signs in to with a Docist account. Codes, tokens and client secrets are
# kept only as their sha256 (hash_token), never raw. Nothing here is written
# while DOCIST_MCP_REMOTE is off.
#
# The four tables are deleted from children first, in
# utils.retention.CONNECTOR_DELETE_ORDER: tokens, codes, grants, clients.
# --------------------------------------------------------------------------
OAUTH_TTL = {
    'code': timedelta(minutes=5),
    'access': timedelta(hours=1),
    # From the moment it is issued. Every refresh issues a new refresh token
    # and stamps the grant's last_used_at, so an app in use stays connected
    # and one unused this long is disconnected.
    'refresh': timedelta(days=30),
}
# An expired code or token row is deleted this long after it expires.
OAUTH_EXPIRED_KEPT = timedelta(days=1)
# A registration no authorization has approved is deleted this long after it
# was made (and may be evicted sooner when the store of them is full).
OAUTH_UNAPPROVED_TTL = timedelta(hours=24)


class OAuthClient(db.Model):
    """An app registered through dynamic client registration (RFC 7591).

    Holds what the app declared about itself, nothing about a person. It is
    unapproved (``approved_at`` NULL) until an authorization completes with
    an Allow; unapproved registrations live OAUTH_UNAPPROVED_TTL and are the
    only ones evicted when their store is full, oldest ``created_at`` first,
    sparing one an authorization request named lately
    (``last_authorize_at``). An approved client stays while it has a live
    grant; once it has none, it is deleted when ``last_grant_at`` is older
    than DOCIST_DATA_RETENTION_DAYS.
    """
    __tablename__ = 'oauth_clients'

    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.String(64), unique=True, nullable=False)
    # sha256 of the secret, shown once at registration; None for a public client.
    secret_hash = db.Column(db.String(64), nullable=True)
    # 'none' | 'client_secret_basic' | 'client_secret_post'
    auth_method = db.Column(db.String(30), nullable=False, default='none')
    name = db.Column(db.String(100), nullable=False, default='')   # as the app declared it
    redirect_uris = db.Column(db.Text, nullable=False)              # JSON list, 1 to 5
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    # The first Allow that made a grant for it; NULL while unapproved.
    approved_at = db.Column(db.DateTime, nullable=True, index=True)
    # The last authorization request that named it (counted before sign-in).
    last_authorize_at = db.Column(db.DateTime, nullable=True)
    # The last time one of its grants was made or ended: while it has a live
    # grant it is never deleted, so the clock only matters once none is left.
    last_grant_at = db.Column(db.DateTime, nullable=True)


class OAuthGrant(db.Model):
    """One Allow by one account for one client: a connected app on /account.

    Every code and token issued from it belongs to it, so ending the grant
    (Disconnect, a reused code or refresh token, a password reset) deletes
    it with all of them at once; no revoked grant is kept. ``last_used_at``
    is stamped when it is made, on each refresh and
    each call, and the grant counts as disconnected once it is older than
    OAUTH_TTL['refresh'].
    """
    __tablename__ = 'oauth_grants'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    client_pk = db.Column(db.Integer, db.ForeignKey('oauth_clients.id'), nullable=False,
                          index=True)
    redirect_uri = db.Column(db.Text, nullable=False)        # the one the Allow sent back to
    scope = db.Column(db.String(100), nullable=False)
    resource = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_used_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    user = db.relationship('User')
    client = db.relationship('OAuthClient')

    @property
    def idle_until(self):
        """When the grant counts as disconnected if it is not used again."""
        return self.last_used_at + OAUTH_TTL['refresh']


class OAuthCode(db.Model):
    """A one-time authorization code, bound to its grant (client, account,
    resource and scope), the exact redirect URI and the PKCE challenge.
    ``used_at`` is set by the one conditional UPDATE that redeems it."""
    __tablename__ = 'oauth_codes'

    id = db.Column(db.Integer, primary_key=True)
    code_hash = db.Column(db.String(64), unique=True, nullable=False)
    grant_id = db.Column(db.Integer, db.ForeignKey('oauth_grants.id'), nullable=False,
                         index=True)
    redirect_uri = db.Column(db.Text, nullable=False)
    code_challenge = db.Column(db.String(128), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime, nullable=True)

    grant = db.relationship('OAuthGrant')


class OAuthToken(db.Model):
    """An access token or a refresh token of one grant. ``resource`` is the
    MCP URL it was issued for; ``used_at`` marks a refresh token already
    exchanged, kept until it expires so that presenting it again is caught."""
    __tablename__ = 'oauth_tokens'

    id = db.Column(db.Integer, primary_key=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    kind = db.Column(db.String(10), nullable=False)          # 'access' | 'refresh'
    grant_id = db.Column(db.Integer, db.ForeignKey('oauth_grants.id'), nullable=False,
                         index=True)
    resource = db.Column(db.String(500), nullable=False)
    scope = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime, nullable=True)

    grant = db.relationship('OAuthGrant')


# --------------------------------------------------------------------------
# The remote connector's file store (/files, mcp_remote/files.py): the files
# a person puts on Docist for their assistant, and the results its tools make
# from them. Each row names one file in FILES_FOLDER, stored under the row's
# id. Nothing here is written while DOCIST_MCP_REMOTE is off.
# --------------------------------------------------------------------------
class ConnectorFile(db.Model):
    """One file in an account's /files store.

    ``id`` is 128 random bits as 32 hex characters, and is also the file's
    name on disk, so it can't be guessed and names nothing about the file.
    ``name`` is the file's name as shown and downloaded; ``kind`` is
    ``'upload'`` (put there on the /files page) or ``'result'`` (written by
    a tool call). A file is gone once ``expires_at`` passes, whether or not
    the janitor has deleted it yet.
    """
    __tablename__ = 'connector_files'

    id = db.Column(db.String(32), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    bytes = db.Column(db.BigInteger, nullable=False)
    kind = db.Column(db.String(10), nullable=False)          # 'upload' | 'result'
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
