"""Polar billing: settings, the API client, and the account's subscription row.

Polar is the merchant of record for one paid plan, billed monthly.

Settings (read once at start, app.py):

    DOCIST_POLAR_ACCESS_TOKEN   an organization access token
    DOCIST_POLAR_PRODUCT_ID     the one paid product
    DOCIST_POLAR_WEBHOOK_SECRET the webhook endpoint's signing secret
    DOCIST_POLAR_SERVER         ``sandbox`` (default) or ``production``
    DOCIST_PRICE_MONTHLY        the price the pages show (display only)

Billing is on only when the token, the product and the secret are all set,
the server is one of the two Polar environments, and ``DOCIST_BASE_URL`` gives
a public origin (utils/public_url.py). Any other server value keeps billing
off and logs a warning. Return links are built from that origin and never
from a request's Host header. With billing off, /pricing says "Coming soon"
with no price and no button, and checkout and the portal refuse.

A Docist account is matched to a Polar customer only by the account's id,
sent to Polar as the external customer id, never by email. Checkout first
gets or creates the account's own Polar customer by that id and hands Polar
the customer's id, because Polar's checkout would otherwise match the email
typed into it to any customer that has it.

``POST /billing/webhook`` (routes/billing_webhook.py) hands each verified
event to :func:`handle_event`. A still-charging subscription that names no
live account is revoked at Polar at once; if that fails it waits in
``billing_pending_revokes`` and :func:`retry_pending_revokes`, run hourly,
tries again until Polar confirms it.

The SDK (``polar-sdk``) is imported only when a call to Polar runs, and every
call makes its own client, so gunicorn's ``--preload`` forks share nothing.
Tests replace :func:`polar_client` and :func:`sdk_errors` with fakes.

Plans: billing only ever moves a user between ``'free'`` and ``'monthly'``. A
plan an operator set by hand (``flask set-plan``) to anything else is left
alone.
"""
import base64
import binascii
import hashlib
import hmac
import logging
import os
import time
import types
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError

from models import (BillingPendingRevoke, BillingSubscription, ProcessedWebhook, User,
                    db, utcnow)
from utils import public_url

log = logging.getLogger(__name__)

PAID_PLAN = 'monthly'
FREE_PLAN = 'free'
SANDBOX = 'sandbox'
PRODUCTION = 'production'
SERVERS = (SANDBOX, PRODUCTION)
DEFAULT_PRICE = '$4'
CLIENT_TIMEOUT = 10.0   # seconds, per call to Polar
# A revoke made while answering a webhook: Polar wants the answer within
# 10 seconds, so the call gets less than that. A timeout is retried hourly.
WEBHOOK_REVOKE_TIMEOUT = 5.0
SIGNATURE_TOLERANCE = 5 * 60   # seconds either side of now

# Subscription statuses during which the customer has paid access.
RUNNING = ('active', 'trialing')
# A payment failed and Polar is retrying the card: paid access stays.
PAYMENT_FAILED = ('past_due', 'unpaid')
# Statuses in which Polar may still charge the card: the paid ones. Every
# other status (paused, trial_ended, incomplete, canceled, any new one) means
# nothing is being charged, so the account is free.
CHARGING = RUNNING + PAYMENT_FAILED
PAID_STATUSES = CHARGING
# Statuses after which a subscription never charges again.
FINISHED = ('canceled', 'revoked', 'incomplete_expired')

# A pending revoke that has failed this long is logged once a day as an
# error of its own, besides the error each failed attempt logs.
PENDING_ALERT_AFTER = timedelta(hours=24)


class BillingUnavailable(Exception):
    """Billing is off on this instance, so Polar can't be called."""


def init_app(app):
    """Read the billing settings from the environment into ``app.config``."""
    env = os.environ
    server = (env.get('DOCIST_POLAR_SERVER') or SANDBOX).strip().lower()
    app.config['POLAR_SERVER'] = server
    app.config['POLAR_ACCESS_TOKEN'] = (env.get('DOCIST_POLAR_ACCESS_TOKEN') or '').strip()
    app.config['POLAR_PRODUCT_ID'] = (env.get('DOCIST_POLAR_PRODUCT_ID') or '').strip()
    app.config['POLAR_WEBHOOK_SECRET'] = (env.get('DOCIST_POLAR_WEBHOOK_SECRET') or '').strip()
    app.config['PRICE_MONTHLY'] = (env.get('DOCIST_PRICE_MONTHLY') or DEFAULT_PRICE).strip()
    if server not in SERVERS:
        app.logger.warning(
            'DOCIST_POLAR_SERVER is %r; it must be "sandbox" or "production", '
            'so billing is off.', server,
        )
    elif server == SANDBOX and _configured(app.config):
        app.logger.warning(
            'Polar billing is on in the sandbox: a test card buys a paid plan. '
            'Run the sandbox only on a test copy, never on the public site.'
        )


def _configured(config):
    return bool(config.get('POLAR_ACCESS_TOKEN')
                and config.get('POLAR_PRODUCT_ID')
                and config.get('POLAR_WEBHOOK_SECRET'))


def server():
    """The Polar environment this instance talks to, or None if the setting
    names neither."""
    value = current_app.config.get('POLAR_SERVER')
    return value if value in SERVERS else None


def enabled():
    """True when checkout and the customer portal may be offered."""
    return bool(server() is not None
                and _configured(current_app.config)
                and public_url.base_url())


def price():
    """The monthly price the pages show, e.g. ``$4``."""
    return current_app.config.get('PRICE_MONTHLY') or DEFAULT_PRICE


def absolute_url(path):
    """The public origin + ``path``. Only call it while billing is on: the
    origin is then set (enabled() requires it)."""
    origin = public_url.base_url()
    if not origin:
        raise BillingUnavailable('DOCIST_BASE_URL is not set')
    return f'{origin}{path}'


# --------------------------------------------------------------------------
# Calls to Polar
# --------------------------------------------------------------------------
def webhook_secret():
    """The webhook signing secret, or '' when webhooks are not configured.

    The webhook needs only this to authenticate a delivery, so it keeps
    accepting Polar's events even while another setting (DOCIST_BASE_URL,
    say) has switched checkout off: refusing them would let Polar disable
    the endpoint and lose every billing event after it.
    """
    return current_app.config.get('POLAR_WEBHOOK_SECRET') or ''


def polar_client(timeout=None):
    """A Polar API client for this instance's environment. Use it as a context
    manager. The SDK's own default environment is production, so it is always
    named here."""
    if not enabled():
        raise BillingUnavailable('billing is off')
    from polar.v2026_10 import Polar
    config = current_app.config
    return Polar(config['POLAR_ACCESS_TOKEN'], environment=server(),
                 timeout=timeout or CLIENT_TIMEOUT)


def sdk_errors():
    """The SDK's error classes billing tells apart."""
    from polar.v2026_10 import errors
    return types.SimpleNamespace(
        AlreadyCanceledSubscription=errors.AlreadyCanceledSubscription,
        ResourceNotFound=errors.ResourceNotFound,
        HTTPValidationError=errors.HTTPValidationError,
    )


def _account_customer_id(polar, user):
    """The id of the Polar customer whose external id is ``user``'s id,
    created (with the account's email) when there is none yet.

    Two checkouts started at once can both find no customer; the second
    create is then refused with a 422, and the customer the first made is
    looked up again. A 422 for any other reason (another customer already
    has this email) finds nothing on that second lookup, and the 404 is
    raised: the checkout fails and nothing is attached to anyone.
    """
    errors = sdk_errors()
    external_id = str(user.id)
    try:
        return polar.customers.get_external(external_id).id
    except errors.ResourceNotFound:
        pass
    try:
        return polar.customers.create(email=user.email, external_id=external_id).id
    except errors.HTTPValidationError:
        return polar.customers.get_external(external_id).id


def create_checkout_url(user, success_url):
    """Create a Polar checkout for ``user``; return the URL to send them to.

    The checkout is made for the account's own Polar customer (found or
    created by the account's id), so the email someone types at checkout can
    never attach the payment to another account. Any failure is raised and
    no checkout exists.
    """
    with polar_client() as polar:
        customer_id = _account_customer_id(polar, user)
        checkout = polar.checkouts.create(
            products=[current_app.config['POLAR_PRODUCT_ID']],
            customer_id=customer_id,
            success_url=success_url,
        )
    return checkout.url


def create_portal_url(user, return_url):
    """Create a customer-portal session for ``user``; return its URL."""
    with polar_client() as polar:
        session = polar.customer_sessions.create(
            external_customer_id=str(user.id),
            return_url=return_url,
        )
    return session.customer_portal_url


def failure(exc):
    """What the log may say about a failed Polar call: the exception's type
    and, for an answer from Polar, its HTTP status. Never the exception's
    text: Polar's error body can echo the account's email, and a network
    error's text can carry a URL holding the account's id."""
    status = getattr(exc, 'status_code', None)
    name = type(exc).__name__
    return f'{name} (HTTP {status})' if isinstance(status, int) else name


def revoke_subscription(subscription_id, timeout=None):
    """End ``subscription_id`` at Polar now, not at the period's end.

    ``subscriptions.revoke`` is ``DELETE /v1/subscriptions/{id}``. Two answers
    count as a revoked subscription, after which nothing is charged again:

    - success (2xx, the revoked subscription): returns ``'revoked'``;
    - 403 ``AlreadyCanceledSubscription``: returns ``'already'``.

    Every other outcome is a failure and is raised: billing off, 404 (a token
    for another organisation gets it too, while the real subscription keeps
    charging), 409 ``SubscriptionLocked``, 422, 429, 5xx, a network error or a
    timeout. Each failure is logged as an error naming the subscription and
    :func:`failure`'s type and status, so the log shows every revoke that did
    not happen.
    """
    try:
        with polar_client(timeout=timeout) as polar:
            polar.subscriptions.revoke(subscription_id)
    except Exception as exc:
        if not isinstance(exc, BillingUnavailable):
            try:
                if isinstance(exc, sdk_errors().AlreadyCanceledSubscription):
                    return 'already'
            except ImportError:
                pass
        log.error('Polar revoke of subscription %s failed: %s',
                  subscription_id, failure(exc))
        raise
    return 'revoked'


def delete_customer(user_id, anonymize=False):
    """Delete the Polar customer whose external id is ``user_id``.

    ``customers.delete_external`` is ``DELETE /v1/customers/external/{id}``.
    Returns ``'deleted'`` on success, or ``'none'`` when Polar has no customer
    with that external id (404 ``ResourceNotFound``: someone who never
    reached checkout, or a customer already deleted). Both mean nothing at
    Polar carries the id any more. Every other outcome (billing off, 422,
    429, 5xx, network, timeout) is logged as an error and raised. The log
    names neither the user id (the account is being deleted) nor Polar's
    error text, only :func:`failure`'s type and status; the caller knows
    whose customer it was. ``anonymize`` asks Polar to also hash the customer's email and
    name.
    """
    external_id = str(user_id)
    try:
        with polar_client() as polar:
            polar.customers.delete_external(external_id, anonymize=anonymize)
    except Exception as exc:
        if not isinstance(exc, BillingUnavailable):
            try:
                if isinstance(exc, sdk_errors().ResourceNotFound):
                    return 'none'
            except ImportError:
                pass
        log.error('Polar delete of a deleted account\'s customer failed: %s',
                  failure(exc))
        raise
    return 'deleted'


# --------------------------------------------------------------------------
# The stored subscription
# --------------------------------------------------------------------------
def subscription_for(user):
    """The stored subscription row for ``user``, or None."""
    return db.session.get(BillingSubscription, user.id)


def is_ended(row, now=None):
    """True when ``row`` is no subscription, or one that can't charge again.

    Ended means ``revoked``, ``incomplete_expired``, or ``canceled`` with an
    end date that has passed. A ``canceled`` row with no end date is not
    ended: Polar may still hold it as running to the period's end.
    """
    if row is None or (not row.status and not row.polar_subscription_id):
        return True
    if row.status in ('revoked', 'incomplete_expired'):
        return True
    if row.status == 'canceled':
        end = row.ends_at or row.current_period_end
        return end is not None and end <= (now or utcnow())
    return False


def describe(row, now=None):
    """The account page's one-line status for ``row``: ``(kind, date)``.

    kind is ``'renews'``, ``'ends'``, ``'ended'``, ``'payment_failed'``
    (Polar is retrying the card; paid access stays) or None when there is
    nothing to say.
    """
    if row is None or not row.status:
        return None, None
    now = now or utcnow()
    if row.status in PAYMENT_FAILED:
        return 'payment_failed', None
    if row.status in RUNNING and not row.cancel_at_period_end:
        return 'renews', row.current_period_end
    end = row.ends_at or row.current_period_end
    if row.status == 'revoked':
        return 'ended', end
    if row.status in RUNNING or (end is not None and end > now):
        return 'ends', end
    if row.status in ('canceled', 'incomplete_expired'):
        return 'ended', end
    return None, None


# --------------------------------------------------------------------------
# Webhook signatures (Standard Webhooks)
# --------------------------------------------------------------------------
class SignatureError(Exception):
    """The delivery is unsigned, wrongly signed or outside the time window."""


def _signing_keys(secret):
    """The keys to try: a ``whsec_`` secret's base64-decoded bytes first,
    then the secret's own UTF-8 bytes (Polar's older secrets)."""
    keys = [secret.encode()]
    if secret.startswith('whsec_'):
        rest = secret[len('whsec_'):]
        try:
            decoded = base64.b64decode(rest + '=' * (-len(rest) % 4), validate=True)
        except (binascii.Error, ValueError):
            decoded = b''
        if decoded:
            keys.insert(0, decoded)
    return keys


def verify_signature(body, headers, secret, now=None):
    """Check a Standard Webhooks signature over the raw ``body`` bytes.

    Returns the delivery's ``(webhook_id, timestamp)``; raises SignatureError
    when a header is missing, the timestamp is more than five minutes off, or
    no signature matches.
    """
    if not secret:
        raise SignatureError('no secret configured')
    webhook_id = headers.get('webhook-id') or ''
    raw_timestamp = headers.get('webhook-timestamp') or ''
    signatures = headers.get('webhook-signature') or ''
    if not webhook_id or not raw_timestamp or not signatures:
        raise SignatureError('missing signature headers')
    try:
        timestamp = int(raw_timestamp)
    except ValueError:
        raise SignatureError('bad timestamp') from None
    now = time.time() if now is None else now
    if abs(now - timestamp) > SIGNATURE_TOLERANCE:
        raise SignatureError('timestamp outside the tolerance')

    signed = f'{webhook_id}.{timestamp}.'.encode() + body
    for key in _signing_keys(secret):
        expected = hmac.new(key, signed, hashlib.sha256).digest()
        for candidate in signatures.split():
            version, _, value = candidate.partition(',')
            if version != 'v1' or not value:
                continue
            try:
                given = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError):
                continue
            if hmac.compare_digest(expected, given):
                return webhook_id, timestamp
    raise SignatureError('no matching signature')


def sign(body, secret, webhook_id, timestamp):
    """The ``webhook-signature`` header value for a delivery (for tests, and
    for replaying a sample payload against a local server)."""
    signed = f'{webhook_id}.{timestamp}.'.encode() + body
    digest = hmac.new(_signing_keys(secret)[0], signed, hashlib.sha256).digest()
    return 'v1,' + base64.b64encode(digest).decode()


# --------------------------------------------------------------------------
# Event handling
# --------------------------------------------------------------------------
def parse_time(value):
    """An ISO 8601 string from Polar as a naive UTC datetime, or None."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def lock_user(user_id):
    """Lock the ``users`` row ``user_id`` until the session commits or rolls
    back, and return the user, or None when no such user exists (or it was
    deleted while this waited).

    Account deletion and the webhook take this same lock, so an event for an
    account being deleted waits, then finds no user. Postgres takes a row
    lock (``SELECT ... FOR UPDATE``). SQLite has no row locks, so an UPDATE
    that changes nothing takes the database's write lock instead, held the
    same way to the end of the transaction.
    """
    if db.session.get_bind().dialect.name == 'postgresql':
        return db.session.execute(
            select(User).where(User.id == user_id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
    db.session.execute(
        update(User).where(User.id == user_id).values(id=User.id)
        .execution_options(synchronize_session=False))
    return db.session.get(User, user_id, populate_existing=True)


def is_processed(webhook_id):
    """True when the event with ``webhook_id`` has already been handled."""
    return db.session.get(ProcessedWebhook, webhook_id) is not None


def _external_id(data):
    """The external customer id a subscription event carries, or None."""
    customer = data.get('customer') if isinstance(data.get('customer'), dict) else {}
    value = customer.get('external_id') or data.get('external_customer_id')
    return str(value) if value not in (None, '') else None


def _product_id(data):
    """The product a subscription event is about, or None."""
    product = data.get('product') if isinstance(data.get('product'), dict) else {}
    value = data.get('product_id') or product.get('id')
    return str(value) if value not in (None, '') else None


def _user_id(external_id):
    try:
        return int(external_id)
    except (TypeError, ValueError):
        return None


def handle_event(event, webhook_id, fallback_time=None):
    """Handle one verified Polar event and record ``webhook_id``, all in the
    session's transaction. The caller commits, and treats a unique-key clash
    at commit as a duplicate delivery that raced this one.

    Returns ``'duplicate'`` (already handled: the caller rolls back),
    ``'applied'``, ``'stale'`` (older than the state stored) or ``'ignored'``
    (not a subscription event, a subscription to a product other than
    ``DOCIST_POLAR_PRODUCT_ID``, no live account, or a late event about an
    older subscription).

    The user is found only by the external customer id, never by email, and
    its row is locked before anything is read, so the duplicate and stale
    checks see what a deletion or another event for the same user left.
    """
    event_type = str(event.get('type') or '')
    data = event.get('data')
    if not event_type.startswith('subscription.') or not isinstance(data, dict):
        if is_processed(webhook_id):
            return 'duplicate'
        _mark_processed(webhook_id, event_type)
        return 'ignored'

    product_id = _product_id(data)
    if product_id is None or product_id != current_app.config.get('POLAR_PRODUCT_ID'):
        # Another product sold in the same Polar organization: not Docist's
        # to act on, so no plan change, no revoke and no pending row.
        if is_processed(webhook_id):
            return 'duplicate'
        log.info('Polar %s for subscription %s is for product %s, not Docist\'s; '
                 'ignored', event_type, str(data.get('id') or '') or None, product_id)
        _mark_processed(webhook_id, event_type)
        return 'ignored'

    external_id = _external_id(data)
    user_id = _user_id(external_id)
    user = lock_user(user_id) if user_id is not None else None
    if is_processed(webhook_id):
        return 'duplicate'
    if user is None:
        _no_live_user(event_type, data, external_id)
        outcome = 'ignored'
    else:
        outcome = _apply(user, event_type, data, event.get('timestamp'), fallback_time)
    _mark_processed(webhook_id, event_type)
    return outcome


def _mark_processed(webhook_id, event_type):
    db.session.add(ProcessedWebhook(webhook_id=webhook_id, event_type=event_type[:64]))


def _no_live_user(event_type, data, external_id):
    """An event whose external id names no live account (none at all, a
    deleted one, or a checkout that finished after its account was deleted).

    Nothing is applied and no email is matched. A subscription that is still
    charging is revoked at Polar now, so none outlives its account; if the
    revoke fails it is kept in ``billing_pending_revokes`` for the hourly
    retry, and the webhook is still answered with success.
    """
    subscription_id = str(data.get('id') or '') or None
    status = str(data.get('status') or '') or None
    # The external id is a deleted account's user id: not logged.
    log.warning('Polar %s for subscription %s (status %s) names no live account '
                '(%s); ignored', event_type, subscription_id, status,
                'no external id' if external_id is None else 'its external id matches none')
    if subscription_id is None:
        return
    pending = db.session.get(BillingPendingRevoke, subscription_id)
    if status in FINISHED or event_type == 'subscription.revoked':
        if pending is not None:
            db.session.delete(pending)
            log.info('Polar reports subscription %s ended (%s); its pending revoke '
                     'is done', subscription_id, status)
        return
    if status not in CHARGING:
        return
    try:
        result = revoke_subscription(subscription_id, timeout=WEBHOOK_REVOKE_TIMEOUT)
    except Exception as exc:   # logged by revoke_subscription, naming it
        if pending is None:
            pending = BillingPendingRevoke(polar_subscription_id=subscription_id,
                                           created_at=utcnow(), attempts=0)
            db.session.add(pending)
        pending.attempts = (pending.attempts or 0) + 1
        pending.last_attempt_at = utcnow()
        pending.last_error = type(exc).__name__[:64]
        log.error('Polar subscription %s still charges with no account behind it; '
                  'its revoke is retried hourly', subscription_id)
        return
    log.warning('Polar subscription %s with no account behind it is revoked (%s)',
                subscription_id, result)
    if pending is not None:
        db.session.delete(pending)


def _subscription_row(user):
    """The user's subscription row, made if missing. The caller holds the
    user's lock, so no other event for this user creates it meanwhile."""
    row = db.session.get(BillingSubscription, user.id, populate_existing=True)
    if row is None:
        row = BillingSubscription(user_id=user.id)
        db.session.add(row)
    return row


def _apply(user, event_type, data, raw_time, fallback_time):
    """Apply a subscription event to ``user``'s row and plan (lock held)."""
    event_time = parse_time(raw_time)
    if event_time is None and fallback_time is not None:
        event_time = datetime.fromtimestamp(fallback_time, timezone.utc).replace(tzinfo=None)
    event_time = event_time or utcnow()

    row = _subscription_row(user)
    if row.last_event_at is not None and event_time < row.last_event_at:
        return 'stale'

    subscription_id = str(data.get('id') or '') or None
    status = str(data.get('status') or '') or None
    revoked = event_type == 'subscription.revoked'
    if (row.polar_subscription_id and subscription_id
            and subscription_id != row.polar_subscription_id
            and row.status in CHARGING
            and status not in RUNNING):
        # A late event about an older subscription must not end a newer one.
        return 'ignored'

    row.polar_subscription_id = subscription_id or row.polar_subscription_id
    row.status = 'revoked' if revoked else status
    row.current_period_end = parse_time(data.get('current_period_end'))
    row.cancel_at_period_end = bool(data.get('cancel_at_period_end'))
    row.ends_at = parse_time(data.get('ends_at')) or parse_time(data.get('ended_at'))
    row.last_event_at = event_time
    row.updated_at = utcnow()

    # The plan follows the subscription's status in the newest event: paid
    # while Polar is charging the card or retrying it (active, trialing,
    # past_due, unpaid), free on subscription.revoked and on every other
    # status (paused, trial_ended, incomplete, canceled, or one not known
    # here), since nothing is being charged. Only free and monthly are moved.
    plan = user.plan or FREE_PLAN
    if not revoked and status in PAID_STATUSES:
        if plan == FREE_PLAN:
            user.plan = PAID_PLAN
    elif plan == PAID_PLAN:
        user.plan = FREE_PLAN
    return 'applied'


# --------------------------------------------------------------------------
# Pending revokes, retried hourly
# --------------------------------------------------------------------------
def retry_pending_revokes(now=None):
    """Try every pending revoke again. Needs an app context.

    A revoke Polar confirms (success, or "already canceled") deletes its
    row. A failure is logged as an error naming the subscription (by
    :func:`revoke_subscription`) and counted on the row; once a subscription
    has failed for 24 hours, one more error a day says how long, so it can't
    go unnoticed. Each row is written on a connection of its own, never the
    request's session, and with plain conditional statements, so two
    workers retrying at once do no harm.

    Returns ``{'revoked': n, 'failed': n}``.
    """
    counts = {'revoked': 0, 'failed': 0}
    with db.engine.connect() as conn:
        rows = conn.execute(select(
            BillingPendingRevoke.polar_subscription_id, BillingPendingRevoke.created_at,
            BillingPendingRevoke.last_alert_at,
        ).order_by(BillingPendingRevoke.created_at)).all()
    table = BillingPendingRevoke
    for subscription_id, created_at, last_alert_at in rows:
        now_at = now or utcnow()
        try:
            result = revoke_subscription(subscription_id)
        except Exception as exc:
            counts['failed'] += 1
            values = dict(attempts=table.attempts + 1, last_attempt_at=now_at,
                          last_error=type(exc).__name__[:64])
            failing = now_at - (created_at or now_at)
            if failing >= PENDING_ALERT_AFTER and (
                    last_alert_at is None or now_at - last_alert_at >= PENDING_ALERT_AFTER):
                log.error('Polar subscription %s has not been revoked for %d hours and may '
                          'still be charging with no account behind it: revoke it in the '
                          'Polar dashboard', subscription_id,
                          int(failing.total_seconds() // 3600))
                values['last_alert_at'] = now_at
            _write(update(table).where(table.polar_subscription_id == subscription_id)
                   .values(**values))
            continue
        counts['revoked'] += 1
        log.warning('Polar subscription %s with no account behind it is revoked (%s) '
                    'on retry', subscription_id, result)
        _write(delete(table).where(table.polar_subscription_id == subscription_id))
    return counts


def _write(statement):
    try:
        with db.engine.begin() as conn:
            conn.execute(statement)
    except SQLAlchemyError:
        log.exception('could not record a pending Polar revoke')
