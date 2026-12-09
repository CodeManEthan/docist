"""The remote connector's stored data for one account, and its removal.

An account's connector rows are its grants (``oauth_grants``, one per Allow)
and each grant's codes and tokens (``oauth_codes``, ``oauth_tokens``). Client
registrations (``oauth_clients``) belong to the apps, not to a person, and
stay; each client's ``last_grant_at`` is stamped when its grants go, so the
rule that deletes a client some time after its last live grant counts from
the deletion.

:func:`remove_user_connector_data` is called by
``utils.account_deletion.delete_account`` inside its one transaction, before
the ``users`` row (Postgres enforces the foreign keys). It deletes rows only
and returns the paths of the account's files for the caller to remove after
the commit, so a rollback never leaves rows naming deleted files; the
connector keeps no files of its own yet, so the list is empty.
"""
from sqlalchemy import delete, select, update

from models import OAuthClient, OAuthCode, OAuthGrant, OAuthToken, db, utcnow
from utils.retention import CONNECTOR_DELETE_ORDER


def _statements(user_id, client_pks):
    """``[(table, statement)]`` for ``user_id``'s rows, in
    CONNECTOR_DELETE_ORDER."""
    grants = select(OAuthGrant.id).where(OAuthGrant.user_id == user_id)
    by_table = {
        'oauth_tokens': delete(OAuthToken).where(OAuthToken.grant_id.in_(grants)),
        'oauth_codes': delete(OAuthCode).where(OAuthCode.grant_id.in_(grants)),
        'oauth_grants': delete(OAuthGrant).where(OAuthGrant.user_id == user_id),
        # Not a delete: the clients only learn that a grant of theirs ended.
        'oauth_clients': update(OAuthClient)
        .where(OAuthClient.id.in_(client_pks))
        .values(last_grant_at=utcnow()),
    }
    statements = [(name, by_table.pop(name)) for name in CONNECTOR_DELETE_ORDER]
    if by_table:   # the order lost a table: never touch them in a second order
        raise RuntimeError(f'CONNECTOR_DELETE_ORDER does not name {sorted(by_table)}')
    return statements


def remove_user_connector_data(user, counts=None):
    """Delete ``user``'s connector tokens, codes and grants, in that order, in
    the session's transaction (the caller commits or rolls back).

    Fills ``counts``, when given, with the rows deleted per table. Returns
    the paths of the account's connector files, to be removed after the
    commit (none yet).
    """
    # Read before anything is deleted, with no lock: the stamp below then
    # touches the clients last, after the grants, as the order says.
    client_pks = sorted(set(db.session.execute(
        select(OAuthGrant.client_pk).where(OAuthGrant.user_id == user.id)).scalars()))
    for name, statement in _statements(user.id, client_pks):
        if name == 'oauth_clients':
            if client_pks:
                db.session.execute(statement.execution_options(synchronize_session=False))
            continue
        deleted = db.session.execute(
            statement.execution_options(synchronize_session=False)).rowcount
        if counts is not None:
            counts[name] = deleted
    return []
