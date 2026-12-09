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
sent to Polar as the external customer id, never by email.

The SDK (``polar-sdk``) is imported only when a call to Polar runs, and every
call makes its own client, so gunicorn's ``--preload`` forks share nothing.
Tests replace :func:`polar_client` and :func:`sdk_errors` with fakes.

Plans: billing only ever moves a user between ``'free'`` and ``'monthly'``. A
plan an operator set by hand (``flask set-plan``) to anything else is left
alone.
"""
import logging
import os
import types

from flask import current_app

from models import BillingSubscription, db, utcnow
from utils import public_url

log = logging.getLogger(__name__)

PAID_PLAN = 'monthly'
FREE_PLAN = 'free'
SANDBOX = 'sandbox'
PRODUCTION = 'production'
SERVERS = (SANDBOX, PRODUCTION)
DEFAULT_PRICE = '$4'
CLIENT_TIMEOUT = 10.0   # seconds, per call to Polar

# Subscription statuses during which the customer has paid access.
RUNNING = ('active', 'trialing')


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
def polar_client():
    """A Polar API client for this instance's environment. Use it as a context
    manager. The SDK's own default environment is production, so it is always
    named here."""
    if not enabled():
        raise BillingUnavailable('billing is off')
    from polar.v2026_10 import Polar
    config = current_app.config
    return Polar(config['POLAR_ACCESS_TOKEN'], environment=server(),
                 timeout=CLIENT_TIMEOUT)


def sdk_errors():
    """The SDK's error classes billing tells apart."""
    from polar.v2026_10 import errors
    return types.SimpleNamespace(
        AlreadyCanceledSubscription=errors.AlreadyCanceledSubscription,
        ResourceNotFound=errors.ResourceNotFound,
    )


def create_checkout_url(user, success_url):
    """Create a Polar checkout for ``user``; return the URL to send them to.

    The checkout names the user only by id (the external customer id). No
    email is sent, so Polar never ties the checkout to a customer by email.
    """
    with polar_client() as polar:
        checkout = polar.checkouts.create(
            products=[current_app.config['POLAR_PRODUCT_ID']],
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
    """End ``subscription_id`` at Polar now, not at the period's end.

    ``subscriptions.revoke`` is ``DELETE /v1/subscriptions/{id}``. Two answers
    count as a revoked subscription, after which nothing is charged again:

    - success (2xx, the revoked subscription): returns ``'revoked'``;
    - 403 ``AlreadyCanceledSubscription``: returns ``'already'``.

    Every other outcome is a failure and is raised: billing off, 404 (a token
    for another organisation gets it too, while the real subscription keeps
    charging), 409 ``SubscriptionLocked``, 422, 429, 5xx, a network error or a
    timeout. Each failure is logged as an error naming the subscription, so
    the log shows every revoke that did not happen.
    """
    try:
        with polar_client() as polar:
            polar.subscriptions.revoke(subscription_id)
    except Exception as exc:
        if not isinstance(exc, BillingUnavailable):
            try:
                if isinstance(exc, sdk_errors().AlreadyCanceledSubscription):
                    return 'already'
            except ImportError:
                pass
        log.error('Polar revoke of subscription %s failed: %s: %s',
                  subscription_id, type(exc).__name__, exc)
        raise
    return 'revoked'


def delete_customer(user_id, anonymize=False):
    """Delete the Polar customer whose external id is ``user_id``.

    ``customers.delete_external`` is ``DELETE /v1/customers/external/{id}``.
    Returns ``'deleted'`` on success, or ``'none'`` when Polar has no customer
    with that external id (404 ``ResourceNotFound``: someone who never
    reached checkout, or a customer already deleted). Both mean nothing at
    Polar carries the id any more. Every other outcome (billing off, 422,
    429, 5xx, network, timeout) is logged as an error naming the user id and
    raised. ``anonymize`` asks Polar to also hash the customer's email and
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
        log.error('Polar delete of the customer for user %s failed: %s: %s',
                  external_id, type(exc).__name__, exc)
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

    kind is ``'renews'``, ``'ends'``, ``'ended'`` or None when there is
    nothing to say.
    """
    if row is None or not row.status:
        return None, None
    now = now or utcnow()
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
