"""Deleting old account data: daily usage rows, spent email tokens and
revoked API keys, once they are older than DOCIST_DATA_RETENTION_DAYS.

What counts as old, for a limit of N days and the current UTC time ``now``:

    usage          ``day`` is more than N days before today (UTC). Today's
                   row, the only one the daily limit or any page reads
                   (utils/metering.py), is never older than the limit.
    email_tokens   used, and ``used_at`` is more than N days ago; or never
                   used, and ``expires_at`` is more than N days ago. A live
                   token (unused, not expired) never matches.
    api_keys       ``revoked_at`` is more than N days ago. An active key
                   (``revoked_at`` NULL) never matches, however old.

User rows are never touched. Every timestamp used above is already written
by the code that ends a row's life (``EmailToken.issue`` / ``consume``,
``ApiKey.revoke_all`` and the revoke route), so no column is added.

All three deletes run in one transaction on a connection of their own, never
the request's session, so a failure rolls back cleanly and leaves the
request's work alone. The statements are plain conditional DELETEs: two runs
at once (one per gunicorn worker) delete each row at most once between them,
and the later one finds nothing left to do.

A limit of 0 turns this off: nothing is counted or deleted.
"""
from datetime import timedelta

from sqlalchemy import and_, delete, func, or_, select

from models import ApiKey, EmailToken, Usage, db, utcnow

KINDS = ('usage', 'email_tokens', 'api_keys')

# The order the DELETEs run in, and the one order for every other code path
# that deletes from these tables in one transaction (deleting an account
# among them). With one order, two such transactions never take row locks in
# opposite orders, so they can't deadlock each other on Postgres; both are
# conditional DELETEs, so whichever runs first removes a row and the other
# finds nothing.
DELETE_ORDER = ('api_keys', 'email_tokens', 'usage')

# The remote connector's tables, its sign-in's children first and then its
# /files store, in the same spirit: every transaction that deletes from more
# than one of them (account deletion, the connector's own cleanup of expired
# rows) takes them in this order, after DELETE_ORDER's tables when it touches
# those too. They are not part of the 90-day cleanup above, which keeps to
# KINDS.
CONNECTOR_DELETE_ORDER = ('oauth_tokens', 'oauth_codes', 'oauth_grants', 'oauth_clients',
                          'connector_files')


def _conditions(days, now):
    """``{kind: (table, where clause)}`` for rows older than ``days`` days."""
    cutoff = now - timedelta(days=days)
    oldest_day = now.date() - timedelta(days=days)
    return {
        'usage': (Usage, Usage.day < oldest_day),
        'email_tokens': (EmailToken, or_(
            and_(EmailToken.used_at.is_not(None), EmailToken.used_at < cutoff),
            and_(EmailToken.used_at.is_(None), EmailToken.expires_at < cutoff),
        )),
        'api_keys': (ApiKey, and_(ApiKey.revoked_at.is_not(None),
                                  ApiKey.revoked_at < cutoff)),
    }


def purge_old_data(days, now=None, dry_run=False):
    """Delete (or with ``dry_run``, only count) the rows older than ``days``.

    Returns ``{'usage': n, 'email_tokens': n, 'api_keys': n}``. ``days`` of 0
    or less does nothing and returns zeros. Needs an app context. Raises on a
    database error, after rolling the transaction back.
    """
    counts = dict.fromkeys(KINDS, 0)
    if days <= 0:
        return counts
    now = now or utcnow()
    try:
        conditions = _conditions(days, now)
    except OverflowError:
        return counts          # a limit reaching past year 1: nothing is that old
    with db.engine.begin() as conn:
        for kind in DELETE_ORDER:
            model, where = conditions[kind]
            if dry_run:
                counts[kind] = conn.execute(
                    select(func.count()).select_from(model).where(where)
                ).scalar_one()
            else:
                counts[kind] = conn.execute(delete(model).where(where)).rowcount
    return counts
