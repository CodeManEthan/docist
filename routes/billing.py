"""Pricing page, Polar checkout and the customer-portal hand-off.

``/pricing`` is public. Checkout needs a signed-in, verified user on the free
plan; the portal needs a signed-in user Polar already knows (one with a
stored subscription). Neither changes the plan: only a signed webhook does.
The ``checkout_id`` Polar appends to the success URL is shown as a "being
confirmed" note on /account and is never trusted.

Return links are built from ``DOCIST_BASE_URL`` (utils/billing.absolute_url),
never from the request. A Polar failure is a message on the page, never a
500.
"""
from flask import Blueprint, current_app, flash, redirect, render_template

from routes.auth import login_required
from routes.legal import REFUND_DAYS
from utils import billing, identity, metering, uploads

bp = Blueprint('billing', __name__)

UNAVAILABLE = "Billing isn't available right now. Please try again in a minute."


@bp.route('/pricing')
def pricing():
    config = current_app.config
    user = identity.current_user()
    return render_template(
        'pricing.html',
        user=user,
        tier=metering.tier(user),
        billing_enabled=billing.enabled(),
        price=billing.price(),
        free_limit=config['LIMIT_FREE'],
        anon_limit=config['LIMIT_ANON'],
        paid_limit=config['LIMIT_PAID'],
        free_upload_mb=uploads.limit_mb(uploads.free_limit_bytes()),
        paid_upload_mb=uploads.limit_mb(uploads.paid_limit_bytes()),
        refund_days=REFUND_DAYS,
    )


@bp.route('/billing/checkout', methods=['POST'])
@login_required
def checkout():
    user = identity.current_user()
    if not billing.enabled():
        flash('The paid plan is coming soon.', 'error')
        return redirect('/pricing')
    if not user.is_verified:
        flash('Verify your email before subscribing.', 'error')
        return redirect('/account')
    if user.is_paid:
        flash('You already have a paid plan. Manage it from Account.', 'ok')
        return redirect('/account')
    try:
        url = billing.create_checkout_url(
            user, billing.absolute_url('/account?checkout_id={CHECKOUT_ID}'))
    except Exception as exc:   # any SDK, network or API failure
        current_app.logger.error('Polar checkout for user %s failed: %s', user.id,
                                 billing.failure(exc))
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
        url = billing.create_portal_url(user, billing.absolute_url('/account'))
    except Exception as exc:   # any SDK, network or API failure
        current_app.logger.error('Polar portal session for user %s failed: %s', user.id,
                                 billing.failure(exc))
        flash(UNAVAILABLE, 'error')
        return redirect('/account')
    return redirect(url, code=303)
