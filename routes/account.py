"""The account page: plan, billing and usage, password, sessions, API keys,
and deleting the account.

Everything here needs a signed-in user (``login_required`` sends anyone else
to /login). API keys need a verified email too, so a throwaway signup can't
mint keys. A new key's raw value is rendered once, in the response to the
POST that created it; only its sha256 is stored, so it can never be shown
again. Every handler commits its writes before returning.
"""
from datetime import datetime, timezone

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request

from models import ApiKey, db
from routes.auth import THROTTLED, _throttled, login_required, password_problem
from utils import account_deletion, billing, identity, mailer, metering

bp = Blueprint('account', __name__)

MAX_KEYS = 5
LABEL_MAX = 60


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _live_keys(user):
    return db.session.execute(
        db.select(ApiKey)
        .where(ApiKey.user_id == user.id, ApiKey.revoked_at.is_(None))
        .order_by(ApiKey.created_at, ApiKey.id)
    ).scalars().all()


def render_account(status=200, new_key=None, new_key_label=None, error=None):
    """Render the account page for the current user."""
    user = identity.current_user()
    subscription = billing.subscription_for(user)
    billing_kind, billing_date = billing.describe(subscription)
    return render_template(
        'account.html',
        billing_enabled=billing.enabled(),
        has_billing=subscription is not None,
        has_live_subscription=not billing.is_ended(subscription),
        billing_kind=billing_kind,
        billing_date=billing_date,
        # Polar's return from checkout; a note only, the webhook sets the plan.
        checkout_pending=bool(request.args.get('checkout_id')) and not user.is_paid,
        user=user,
        usage=metering.usage_summary(user),
        keys=_live_keys(user),
        max_keys=MAX_KEYS,
        new_key=new_key,
        new_key_label=new_key_label,
        error=error,
        mail_configured=mailer.configured(),
    ), status


@bp.route('/account')
@login_required
def account():
    return render_account()


@bp.route('/account/password', methods=['POST'])
@login_required
def change_password():
    user = identity.current_user()
    if not user.check_password(request.form.get('current', '')):
        flash('Your current password is wrong, so nothing changed.', 'error')
        return redirect('/account')
    new = request.form.get('password', '')
    problem = password_problem(new, request.form.get('confirm', ''))
    if problem:
        flash(problem, 'error')
        return redirect('/account')

    # A voluntary change signs out other sessions but keeps API keys.
    user.set_password(new)
    user.bump_epoch()
    db.session.commit()
    identity.login_user(user)
    flash('Password changed. Every other session is signed out.', 'ok')
    return redirect('/account')


@bp.route('/account/signout-all', methods=['POST'])
@login_required
def signout_all():
    user = identity.current_user()
    user.bump_epoch()
    db.session.commit()
    identity.login_user(user)
    flash('Signed out everywhere else. This browser stays signed in.', 'ok')
    return redirect('/account')


@bp.route('/account/keys', methods=['POST'])
@login_required
def create_key():
    user = identity.current_user()
    if not user.is_verified:
        flash('Verify your email before creating API keys.', 'error')
        return redirect('/account')
    if len(_live_keys(user)) >= MAX_KEYS:
        flash(f'You already have {MAX_KEYS} keys. Revoke one to make room.', 'error')
        return redirect('/account')

    label = ' '.join((request.form.get('label') or '').split())[:LABEL_MAX]
    raw, _key = ApiKey.issue(user, label or 'API key')
    db.session.commit()
    # Rendered, not redirected: this response is the only place the raw
    # key ever appears.
    return render_account(new_key=raw, new_key_label=label or 'API key')


@bp.route('/account/keys/<int:key_id>/revoke', methods=['POST'])
@login_required
def revoke_key(key_id):
    user = identity.current_user()
    key = db.session.get(ApiKey, key_id)
    if key is None or key.user_id != user.id:
        abort(404)
    if key.revoked_at is None:
        key.revoked_at = _now()
        db.session.commit()
    flash(f'Revoked key {key.prefix}…', 'ok')
    return redirect('/account')


BILLING_NOT_CANCELLED = (
    "Your subscription couldn't be cancelled just now, so nothing was deleted. "
    "Try again in a few minutes, or cancel it first with Manage billing."
)


@bp.route('/account/delete', methods=['POST'])
@login_required
def delete_account():
    """Delete the signed-in account after the password is typed again.

    Wrong passwords count against the same throttles as sign-in (per IP and
    per email), on top of the app-wide POST rate limit.
    """
    user = identity.current_user()
    if _throttled(('login_ip', identity.client_ip()), ('login_email', user.email)):
        return render_account(status=429, error=THROTTLED)
    if not user.check_password(request.form.get('password', '')):
        flash('That password is wrong, so your account was not deleted.', 'error')
        return redirect('/account')

    try:
        report = account_deletion.delete_account(user)
    except account_deletion.BillingNotCancelled:
        flash(BILLING_NOT_CANCELLED, 'error')
        return redirect('/account')
    except Exception:   # the database refused: the account is still there
        current_app.logger.exception('Deleting account %s failed', user.id)
        flash("Your account couldn't be deleted just now. Nothing was removed; "
              "please try again.", 'error')
        return redirect('/account')

    identity.logout_user()
    account_deletion.send_goodbye(report)
    flash('Your account and its data have been deleted.'
          + (' Your subscription was cancelled.'
             if report.subscription in ('revoked', 'already') else ''), 'ok')
    return redirect('/')
