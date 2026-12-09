"""Deleting an account: the one code path behind /account/delete and
``flask delete-user``.

Order matters, so a user can never end up deleted but still being charged:

1. If the user has a subscription that is not ended, revoke it at Polar now
   (``billing.revoke_subscription``). If billing is off, the row has no
   Polar id, or Polar can't be reached or refuses, raise
   :class:`BillingNotCancelled` and touch nothing.
2. Delete, in one database transaction, the user row and every row tied to
   it: API keys, email tokens, the ``u:<id>`` usage rows and the billing
   subscription row. Sessions end with the row: the session check
   (utils/identity.py) finds no user for the cookie's ``uid``.
3. After the commit, remove the user's results in ``output/`` and their
   Packet Builder entries in ``staging/`` (both found by the user's owner
   tag). This is best effort: the files expire on their own anyway.

The caller logs the user out and sends the goodbye email
(:func:`send_goodbye`). docs/DATA.md lists what is deleted and what stays.
"""
import logging
from dataclasses import dataclass, field

from flask import current_app
from sqlalchemy import delete

from models import ApiKey, BillingSubscription, EmailToken, Usage, User, db
from utils import billing, mailer
from utils.cleanup import remove_owned_results
from utils.identity import user_owner_tag
from utils.staging import Store

log = logging.getLogger(__name__)


class BillingNotCancelled(Exception):
    """The live subscription could not be ended, so nothing was deleted."""

    def __init__(self, reason, subscription_id=None):
        super().__init__(reason)
        self.reason = reason
        self.subscription_id = subscription_id


@dataclass
class Report:
    """What :func:`delete_account` did, for the CLI's printout and the email."""
    user_id: int
    email: str
    subscription_id: str = None
    subscription: str = 'none'   # 'none' | 'revoked' | 'already' | 'skipped'
    rows: dict = field(default_factory=dict)
    output_files: int = 0
    staged_entries: int = 0


def _cancel_billing(user, skip_billing):
    """Step 1. Returns ``(outcome, subscription_id)``; raises BillingNotCancelled."""
    row = billing.subscription_for(user)
    if billing.is_ended(row):
        return 'none', None
    sub_id = row.polar_subscription_id
    if skip_billing:
        return 'skipped', sub_id
    if not billing.enabled():
        raise BillingNotCancelled('billing is switched off on this server', sub_id)
    if not sub_id:
        raise BillingNotCancelled('the stored subscription has no Polar id', sub_id)
    try:
        outcome = billing.revoke_subscription(sub_id)
    except Exception as exc:   # any SDK, network or API failure
        log.warning('Revoking Polar subscription %s for user %s failed: %r',
                    sub_id, user.id, exc)
        raise BillingNotCancelled(f'Polar refused or could not be reached ({type(exc).__name__})',
                                  sub_id) from exc
    return outcome, sub_id


def _delete_rows(user):
    """Step 2: one transaction. Returns the number of rows per table.

    Keys, tokens and usage go in the order the old-data cleanup uses
    (``utils.retention.DELETE_ORDER``), so the two never deadlock. Both are
    conditional DELETEs: whichever runs first removes a row and the other
    finds nothing, and the cleanup never touches users or subscriptions."""
    uid = user.id
    counts = {}
    try:
        for name, stmt in (
            ('api_keys', delete(ApiKey).where(ApiKey.user_id == uid)),
            ('email_tokens', delete(EmailToken).where(EmailToken.user_id == uid)),
            ('usage', delete(Usage).where(Usage.subject == f'u:{uid}')),
            ('billing_subscriptions',
             delete(BillingSubscription).where(BillingSubscription.user_id == uid)),
            ('users', delete(User).where(User.id == uid)),
        ):
            counts[name] = db.session.execute(
                stmt.execution_options(synchronize_session=False)).rowcount
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    db.session.expunge_all()   # the user object is gone; never reuse it
    return counts


def _delete_files(user_id):
    """Step 3: best effort; failures are logged, never raised."""
    config = current_app.config
    owner = user_owner_tag(user_id)
    files = entries = 0
    try:
        files = remove_owned_results(config['OUTPUT_FOLDER'], owner)
    except Exception:   # noqa: BLE001 -- the account is already deleted
        log.exception('Removing results of deleted user %s failed', user_id)
    try:
        entries = Store.from_config(config).remove_owned(owner)
    except Exception:   # noqa: BLE001
        log.exception('Removing staged files of deleted user %s failed', user_id)
    return files, entries


def delete_account(user, *, skip_billing=False):
    """Delete ``user`` and everything tied to them; return a :class:`Report`.

    Raises :class:`BillingNotCancelled` (nothing deleted) when a live
    subscription can't be revoked, unless ``skip_billing`` (operator only).
    A database error after a successful revoke is raised too; the account
    then still exists, and a retry finds the subscription already revoked.
    """
    report = Report(user_id=user.id, email=user.email)
    report.subscription, report.subscription_id = _cancel_billing(user, skip_billing)
    report.rows = _delete_rows(user)
    report.output_files, report.staged_entries = _delete_files(report.user_id)
    log.warning('Deleted account %s (subscription: %s)', report.user_id, report.subscription)
    return report


GOODBYE_EMAIL = """\
Your Docist account has been deleted

The Docist account for {email} has been deleted, together with its API keys,
usage history and any files it had on the server.
{billing}
You don't need to do anything. If you didn't ask for this, contact the
operator of this Docist server.
"""

_BILLING_LINES = {
    'revoked': '\nYour subscription was cancelled with immediate effect, so you will\n'
               'not be charged again.\n',
    'already': '\nYour subscription had already been cancelled, so you will not be\n'
               'charged again.\n',
}


def send_goodbye(report):
    """Send the last email. Returns mailer.send's bool; never raises."""
    text = GOODBYE_EMAIL.format(email=report.email,
                                billing=_BILLING_LINES.get(report.subscription, ''))
    return mailer.send(report.email, 'Your Docist account has been deleted', text)
