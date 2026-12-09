"""Deleting an account: the one code path behind /account/delete and
``flask delete-user``.

Order matters, so a user can never end up deleted but still being charged:

0. Lock the user's row (``billing.lock_user``: ``SELECT ... FOR UPDATE`` on
   Postgres) and hold it to the commit. The Polar webhook takes the same lock
   before it applies an event, so an event for this user that arrives while
   the deletion runs waits, then finds no live user and follows the webhook's
   no-live-account rule (a subscription that still charges is revoked).
1. Polar, all or nothing. If the user's subscription has not ended, revoke it
   (Polar's "already canceled" counts as done). Then, with billing on, delete
   the Polar customer whose external id is the user's id, asking Polar to
   anonymise its email and name; "no such customer" counts as done. Any
   failure raises :class:`BillingNotCancelled` and nothing is deleted. With
   billing off, a user with any subscription row is refused the same way,
   since Polar can't be reached; a user with none has nothing at Polar.
2. One transaction deletes every row that references the user, children
   first: the tables of ``utils.retention.DELETE_ORDER`` in that order (the
   90-day cleanup deletes from them in the same order, so the two never take
   row locks in opposite orders), then the remote connector's tokens, codes,
   grants and /files rows (``utils.connector_data.remove_user_connector_data``,
   in ``CONNECTOR_DELETE_ORDER``, which also returns the paths of the
   account's /files files), then ``billing_subscriptions``, then ``users``.
   Any failure rolls back the lot and raises :class:`DeletionFailed`. A table added later with a foreign key to
   ``users.id`` adds its rows here; tests/backend/test_account_delete.py
   walks the schema and fails on any such table left non-empty.
3. After the commit, best effort: the user's results in ``output/`` and
   Packet Builder entries in ``staging/``, found by the user's owner tag,
   and the user's /files store, by the paths step 2 collected before its
   rows went. No file goes before the commit, so a rollback never leaves
   rows naming deleted files. A failure is logged; the files expire anyway,
   and the /files janitor removes any file no row names.

The caller logs the user out and sends the goodbye email
(:func:`send_goodbye`). docs/DATA.md lists what is deleted and what stays.
"""
import logging
from dataclasses import dataclass, field

from flask import current_app
from sqlalchemy import delete

from mcp_remote import files as connector_files
from models import ApiKey, BillingSubscription, EmailToken, Usage, User, db
from utils import billing, mailer
from utils.cleanup import remove_owned_results
from utils.connector_data import remove_user_connector_data
from utils.identity import user_owner_tag
from utils.retention import DELETE_ORDER
from utils.staging import Store

log = logging.getLogger(__name__)


class BillingNotCancelled(Exception):
    """Polar could not be brought to a state with nothing left charging or
    carrying the account's id, so no row was deleted.

    ``subscription`` says what happened to the subscription before the
    failure: ``'revoked'`` or ``'already'`` when it is cancelled at Polar
    (the customer delete is what failed), ``'none'`` otherwise.
    """

    def __init__(self, reason, subscription_id=None, subscription='none'):
        super().__init__(reason)
        self.reason = reason
        self.subscription_id = subscription_id
        self.subscription = subscription

    @property
    def cancelled(self):
        return self.subscription in ('revoked', 'already')


class DeletionFailed(Exception):
    """The database refused, after any Polar step had run: the account and
    every row of it are still there. ``subscription`` is as on
    :class:`BillingNotCancelled`; a retry finds Polar's "already canceled"
    and "no such customer", both of which count as done."""

    def __init__(self, subscription='none'):
        super().__init__('the account could not be deleted')
        self.subscription = subscription

    @property
    def cancelled(self):
        return self.subscription in ('revoked', 'already')


class AccountGone(Exception):
    """The user was deleted by another request while this one waited."""


@dataclass
class Report:
    """What :func:`delete_account` did, for the CLI's printout and the email."""
    user_id: int
    email: str
    subscription_id: str = None
    # 'none' | 'revoked' | 'already' | 'skipped'
    subscription: str = 'none'
    # 'none' (billing off, or Polar had no such customer) | 'deleted' | 'skipped'
    customer: str = 'none'
    rows: dict = field(default_factory=dict)
    output_files: int = 0
    staged_entries: int = 0
    connector_files: int = 0


# The rows step 2 deletes, children first: the cleanup's tables in its
# DELETE_ORDER, then (after the connector's rows, see _delete_rows) the rest.
def _row_deletes(user_id):
    """``(cleanup, rest)``: two lists of ``(table, statement)``."""
    by_table = {
        'api_keys': delete(ApiKey).where(ApiKey.user_id == user_id),
        'email_tokens': delete(EmailToken).where(EmailToken.user_id == user_id),
        'usage': delete(Usage).where(Usage.subject == f'u:{user_id}'),
    }
    cleanup = [(name, by_table.pop(name)) for name in DELETE_ORDER]
    if by_table:   # DELETE_ORDER lost a table: never delete in a second order
        raise RuntimeError(f'DELETE_ORDER does not name {sorted(by_table)}')
    rest = [
        ('billing_subscriptions',
         delete(BillingSubscription).where(BillingSubscription.user_id == user_id)),
        ('users', delete(User).where(User.id == user_id)),
    ]
    return cleanup, rest


def _cancel_billing(user, skip_billing):
    """Step 1. Returns ``(subscription, subscription_id, customer)``; raises
    :class:`BillingNotCancelled`. Runs under the user's lock."""
    row = db.session.get(BillingSubscription, user.id, populate_existing=True)
    sub_id = row.polar_subscription_id if row is not None else None
    live = not billing.is_ended(row)
    if skip_billing:
        return ('skipped' if live else 'none'), sub_id, 'skipped'
    if not billing.enabled():
        if row is not None:
            raise BillingNotCancelled('billing is switched off on this server', sub_id)
        return 'none', None, 'none'

    outcome = 'none'
    if live:
        if not sub_id:
            raise BillingNotCancelled('the stored subscription has no Polar id', sub_id)
        try:
            outcome = billing.revoke_subscription(sub_id)
        except Exception as exc:   # logged by revoke_subscription, naming it
            raise BillingNotCancelled(
                f'Polar did not cancel the subscription ({billing.failure(exc)})',
                sub_id) from exc
    try:
        customer = billing.delete_customer(user.id, anonymize=True)
    except Exception as exc:   # logged by delete_customer
        raise BillingNotCancelled(
            f'Polar did not delete the customer ({billing.failure(exc)})',
            sub_id, subscription=outcome) from exc
    return outcome, sub_id, customer


def _delete_rows(user_id):
    """Step 2's deletes, in the session's transaction (the caller commits).
    Returns ``(counts, paths)``: the number of rows per table, in the order
    they ran, and the paths of the account's /files files, for step 3."""
    counts = {}
    cleanup, rest = _row_deletes(user_id)

    def _run(statements):
        for name, statement in statements:
            counts[name] = db.session.execute(
                statement.execution_options(synchronize_session=False)).rowcount

    _run(cleanup)
    user = db.session.get(User, user_id)   # the row step 0 locked
    paths = remove_user_connector_data(user, counts)
    _run(rest)
    return counts, paths


def _delete_files(user_id, paths):
    """Step 3: best effort; failures are logged, never raised. Returns
    ``(results, staged entries, /files files)`` removed."""
    config = current_app.config
    owner = user_owner_tag(user_id)
    files = entries = stored = 0
    try:
        files = remove_owned_results(config['OUTPUT_FOLDER'], owner)
    except Exception:   # noqa: BLE001 -- the account is already deleted
        log.exception('Removing results of deleted account %s failed', user_id)
    try:
        entries = Store.from_config(config).remove_owned(owner)
    except Exception:   # noqa: BLE001
        log.exception('Removing staged files of deleted account %s failed', user_id)
    try:
        stored = connector_files.remove_paths(paths)
    except Exception:   # noqa: BLE001
        log.exception('Removing /files files of deleted account %s failed', user_id)
    return files, entries, stored


def delete_account(user, *, skip_billing=False):
    """Delete ``user`` and everything tied to them; return a :class:`Report`.

    Raises :class:`BillingNotCancelled` (no row deleted) when Polar can't be
    brought along, unless ``skip_billing`` (operator only: Polar is not
    called at all, and the webhook's no-live-account rule still revokes
    anything that charges later). Raises :class:`DeletionFailed` when the
    database refuses, and :class:`AccountGone` when another request deleted
    the user first. In every raised case the session is rolled back, which
    releases the user's lock.
    """
    report = Report(user_id=user.id, email=user.email)
    paths = []
    try:
        locked = billing.lock_user(report.user_id)   # step 0, held to the commit
        if locked is None:
            raise AccountGone(report.user_id)
        report.subscription, report.subscription_id, report.customer = (
            _cancel_billing(locked, skip_billing))
        report.rows, paths = _delete_rows(report.user_id)
        db.session.commit()
    except BillingNotCancelled as exc:
        db.session.rollback()
        log.warning('Account %s not deleted: %s', report.user_id, exc.reason)
        raise
    except AccountGone:
        db.session.rollback()
        raise
    except Exception as exc:
        db.session.rollback()
        log.exception('Deleting account %s failed in the database', report.user_id)
        raise DeletionFailed(report.subscription) from exc
    db.session.expunge_all()   # the user object is gone; never reuse it
    report.output_files, report.staged_entries, report.connector_files = (
        _delete_files(report.user_id, paths))
    log.warning('Deleted account %s (subscription: %s, Polar customer: %s)',
                report.user_id, report.subscription, report.customer)
    return report


def _contact_clause():
    contact = mailer.contact_address()
    return f'write to {contact}' if contact else "write to the address on Docist's privacy page"


def refusal_message(exc):
    """What the account page says when :func:`delete_account` raised ``exc``
    (:class:`BillingNotCancelled` or :class:`DeletionFailed`)."""
    if exc.cancelled:
        return ("Your subscription was cancelled, so you won't be charged again, but your "
                "account was not deleted. Try again in a few minutes, or "
                f"{_contact_clause()}.")
    if isinstance(exc, BillingNotCancelled):
        return ("Your subscription couldn't be cancelled just now, so nothing was deleted. "
                f"Try again later, or {_contact_clause()}.")
    return ("Your account couldn't be deleted just now. Nothing was removed; try again in "
            f"a few minutes, or {_contact_clause()}.")


GOODBYE_EMAIL = """\
Your Docist account has been deleted

The Docist account for {email} has been deleted, together with its API keys,
usage history and any files it had on the server.
{billing}
This is the last email Docist sends to this address. If you didn't ask for
this, or have a question, {contact}.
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
                                billing=_BILLING_LINES.get(report.subscription, ''),
                                contact=_contact_clause())
    return mailer.send(report.email, 'Your Docist account has been deleted', text,
                       kind='goodbye')
