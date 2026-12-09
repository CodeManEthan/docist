"""Pricing page, Polar checkout and the customer-portal hand-off.

``/pricing`` is public. Checkout needs a signed-in, verified user; the portal
needs a signed-in user Polar already knows (one with a stored subscription).
Neither changes the plan: only a signed webhook does that
(routes/billing_webhook.py). The ``checkout_id`` Polar appends to the success
URL is shown as a "being confirmed" note on /account and is never trusted.
"""
import os

from flask import Blueprint, current_app, flash, redirect, render_template, request

from routes.auth import login_required
from utils import billing, identity, metering

bp = Blueprint('billing', __name__)

UNAVAILABLE = "Billing isn't available right now. Please try again in a minute."


def absolute_url(path):
    """``DOCIST_BASE_URL`` + ``path``, else this request's root + ``path``."""
    base = (os.environ.get('DOCIST_BASE_URL') or '').strip().rstrip('/')
    if not base:
        base = request.url_root.rstrip('/')
    return f'{base}{path}'


def _mb(limit_bytes):
    return int(limit_bytes // (1024 * 1024))


@bp.route('/pricing')
def pricing():
    config = current_app.config
    user = identity.current_user()
    return render_template(
        'pricing.html',
        user=user,
        tier=metering.tier(user),
        billing_enabled=billing.enabled(),
        price=config['PRICE_MONTHLY'],
        free_limit=config['LIMIT_FREE'],
        anon_limit=config['LIMIT_ANON'],
        paid_limit=config['LIMIT_PAID'],
        upload_mb=_mb(config['MAX_CONTENT_LENGTH']),
        paid_upload_mb=_mb(config['MAX_CONTENT_LENGTH_PAID']),
        refund_days=int(config['REFUND_DAYS']),
    )


@bp.route('/billing/checkout', methods=['POST'])
@login_required
def checkout():
    user = identity.current_user()
    if not billing.enabled():
        flash('Paid plans are coming soon.', 'error')
        return redirect('/pricing')
    if not user.is_verified:
        flash('Verify your email before subscribing.', 'error')
        return redirect('/account')
    if user.is_paid:
        flash('You already have a paid plan. Manage it from Account.', 'ok')
        return redirect('/account')
    try:
        url = billing.create_checkout_url(
            user, absolute_url('/account?checkout_id={CHECKOUT_ID}'))
    except Exception:   # any SDK, network or API failure
        current_app.logger.exception('Polar checkout creation failed')
        flash(UNAVAILABLE, 'error')
        return redirect('/pricing')
    return redirect(url, code=303)


@bp.route('/billing/portal', methods=['POST'])
@login_required
def portal():
    user = identity.current_user()
    if not billing.enabled() or billing.subscription_for(user) is None:
        flash('There is no billing account to manage yet.', 'error')
        return redirect('/account')
    try:
        url = billing.create_portal_url(user, absolute_url('/account'))
    except Exception:   # any SDK, network or API failure
        current_app.logger.exception('Polar customer session creation failed')
        flash(UNAVAILABLE, 'error')
        return redirect('/account')
    return redirect(url, code=303)
