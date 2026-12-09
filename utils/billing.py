"""Polar billing: configuration, the API client, webhook signatures and the
state machine that turns subscription events into ``User.plan``.

Sandbox only. Billing is on when ``POLAR_ACCESS_TOKEN``, ``POLAR_PRODUCT_ID``
and ``POLAR_WEBHOOK_SECRET`` are all set and ``POLAR_SERVER`` is ``sandbox``
(the default). Any other ``POLAR_SERVER`` value keeps billing off and logs a
warning, so a production token can never be used by accident. With billing
off, /pricing shows "Coming soon" and the checkout and portal routes refuse.

Plans: billing only ever moves a user between ``'free'`` and ``'monthly'``.
A plan an operator set by hand (``flask set-plan``) to anything else is left
alone by every event.

Webhooks follow the Standard Webhooks scheme Polar uses: an HMAC-SHA256 over
``{webhook-id}.{webhook-timestamp}.{raw body}``, keyed with the secret's
UTF-8 bytes (or, for a ``whsec_`` secret, its base64-decoded value), and a
timestamp no more than five minutes from now. Polar does not promise
delivery order, so each user's newest applied event time is stored and an
older event is recorded as seen but not applied.
"""
import base64
import binascii
import hashlib
import hmac
import logging
import os
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from models import BillingSubscription, ProcessedWebhook, User, db, utcnow

log = logging.getLogger(__name__)

PAID_PLAN = 'monthly'
FREE_PLAN = 'free'
SANDBOX = 'sandbox'
SIGNATURE_TOLERANCE = 5 * 60   # seconds either side of now

# Subscription statuses during which the customer has paid access.
RUNNING = ('active', 'trialing')
# Statuses the account page reports as a failed payment.
PAYMENT_FAILED = ('past_due', 'unpaid')


def init_app(app):
    """Read the billing settings from the environment into ``app.config``."""
    env = os.environ
    server = (env.get('POLAR_SERVER') or SANDBOX).strip().lower()
    app.config['POLAR_SERVER'] = server
    app.config['POLAR_ACCESS_TOKEN'] = (env.get('POLAR_ACCESS_TOKEN') or '').strip()
    app.config['POLAR_PRODUCT_ID'] = (env.get('POLAR_PRODUCT_ID') or '').strip()
    app.config['POLAR_WEBHOOK_SECRET'] = (env.get('POLAR_WEBHOOK_SECRET') or '').strip()
    app.config['PRICE_MONTHLY'] = (env.get('DOCIST_PRICE_MONTHLY') or '$4').strip()
    if server != SANDBOX:
        app.logger.warning(
            'POLAR_SERVER is %r; only "sandbox" is supported, so billing is off.',
            server,
        )


def _config():
    from flask import current_app
    return current_app.config


def enabled():
    """True when checkout and the customer portal may be offered."""
    config = _config()
    return bool(config.get('POLAR_SERVER') == SANDBOX
                and config.get('POLAR_ACCESS_TOKEN')
                and config.get('POLAR_PRODUCT_ID')
                and config.get('POLAR_WEBHOOK_SECRET'))


def webhook_secret():
    """The signing secret, or '' when webhooks are not accepted."""
    config = _config()
    if config.get('POLAR_SERVER') != SANDBOX:
        return ''
    return config.get('POLAR_WEBHOOK_SECRET') or ''


def polar_client():
    """A Polar API client for the sandbox. Use it as a context manager.

    Imported here, not at module load, so an instance without billing never
    loads the SDK. Tests replace this function with a fake.
    """
    from polar.v2026_10 import Polar
    return Polar(_config()['POLAR_ACCESS_TOKEN'], environment=SANDBOX, timeout=10.0)


def create_checkout_url(user, success_url):
    """Create a Polar checkout for ``user``; return the URL to send them to."""
    with polar_client() as polar:
        checkout = polar.checkouts.create(
            products=[_config()['POLAR_PRODUCT_ID']],
            external_customer_id=str(user.id),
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


def revoke_subscription(subscription_id):
    """End ``subscription_id`` at Polar now (not at the period's end).

    ``subscriptions.revoke`` is ``DELETE /v1/subscriptions/{id}`` in the SDK
    (polar/v2026_10/services/subscriptions.py, "Revoke a subscription, i.e
    cancel immediately"). Returns ``'revoked'``, or ``'already'`` when Polar
    answers that it is already revoked (its ``AlreadyCanceledSubscription``,
    a 403): either way nothing will be charged again. Every other failure
    (network, rate limit, 404, 409 locked, 5xx) is raised to the caller.
    """
    try:
        with polar_client() as polar:
            polar.subscriptions.revoke(subscription_id)
    except Exception as exc:
        from polar.v2026_10.errors import AlreadyCanceledSubscription
        if isinstance(exc, AlreadyCanceledSubscription):
            return 'already'
        raise
    return 'revoked'


# --------------------------------------------------------------------------
# Webhook signatures
# --------------------------------------------------------------------------
class SignatureError(Exception):
    """The delivery is unsigned, wrongly signed or outside the time window."""


def _signing_keys(secret):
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

    Returns the delivery's ``(webhook_id, timestamp)``; raises SignatureError.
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
    """The ``webhook-signature`` header value for a delivery (used by tests
    and by anyone replaying a sample payload against a local server)."""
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


def mark_processed(webhook_id, event_type):
    """Record ``webhook_id``; False if it was already recorded. Caller commits."""
    if db.session.get(ProcessedWebhook, webhook_id) is not None:
        return False
    try:
        with db.session.begin_nested():
            db.session.add(ProcessedWebhook(webhook_id=webhook_id,
                                            event_type=(event_type or '')[:64]))
    except IntegrityError:   # a concurrent delivery of the same id won
        return False
    return True


def _user_for(data):
    customer = data.get('customer') if isinstance(data.get('customer'), dict) else {}
    external_id = customer.get('external_id') or data.get('external_customer_id')
    try:
        user_id = int(str(external_id))
    except (TypeError, ValueError):
        return None
    return db.session.get(User, user_id)


def _subscription_row(user):
    row = db.session.execute(
        select(BillingSubscription)
        .where(BillingSubscription.user_id == user.id)
        .with_for_update()
    ).scalar_one_or_none()
    if row is not None:
        return row
    try:
        with db.session.begin_nested():
            row = BillingSubscription(user_id=user.id)
            db.session.add(row)
    except IntegrityError:   # created by a concurrent delivery
        row = db.session.execute(
            select(BillingSubscription)
            .where(BillingSubscription.user_id == user.id)
            .with_for_update()
        ).scalar_one()
    return row


def apply_event(event, fallback_time=None):
    """Apply one verified Polar event. Caller commits.

    Returns what happened: ``'applied'``, ``'stale'`` (older than the state
    already stored) or ``'ignored'`` (not a subscription event, or no such
    user, or about a subscription other than the one on file).

    The plan follows the subscription in the newest event: running
    (``active``/``trialing``, which covers ``subscription.active``,
    ``uncanceled`` and an end-of-period ``canceled``) means monthly;
    ``subscription.revoked`` means free; anything else (``past_due``, an
    immediate cancel waiting for its revoke) keeps the plan as it is.
    Deciding from the subscription's status rather than the event name keeps
    the result right when Polar's ``subscription.updated`` for the same
    change lands before or after the named event.
    """
    event_type = event.get('type') or ''
    data = event.get('data')
    if not event_type.startswith('subscription.') or not isinstance(data, dict):
        return 'ignored'
    user = _user_for(data)
    if user is None:
        log.warning('Polar %s for unknown customer; ignored', event_type)
        return 'ignored'

    event_time = parse_time(event.get('timestamp'))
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
            and row.status in RUNNING + PAYMENT_FAILED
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

    plan = user.plan or FREE_PLAN
    if revoked:
        if plan == PAID_PLAN:
            user.plan = FREE_PLAN
    elif status in RUNNING and plan == FREE_PLAN:
        user.plan = PAID_PLAN
    return 'applied'


def is_ended(row, now=None):
    """True when ``row`` is no subscription, or one that can't charge again.

    ``canceled`` counts as ended only once its end date has passed: until
    then Polar may still hold it as running to the end of the period.
    """
    if row is None or (not row.status and not row.polar_subscription_id):
        return True
    if row.status in ('revoked', 'incomplete_expired'):
        return True
    if row.status == 'canceled':
        end = row.ends_at or row.current_period_end
        return end is None or end <= (now or utcnow())
    return False


def subscription_for(user):
    """The stored subscription row for ``user``, or None."""
    return db.session.get(BillingSubscription, user.id)


def describe(row, now=None):
    """The account page's one-line status for ``row``: (kind, date).

    kind is ``'renews'``, ``'ends'``, ``'ended'``, ``'payment_failed'`` or
    None when there is nothing to say.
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
    if row.status == 'canceled':
        return 'ended', end
    return None, None
