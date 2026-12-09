"""The remote connector's stored data for one account, and its removal.

An account's connector rows are its grants (``oauth_grants``, one per Allow),
each grant's codes and tokens (``oauth_codes``, ``oauth_tokens``), and its
/files store's rows (``connector_files``, mcp_remote/files.py). Client
registrations (``oauth_clients``) belong to the apps, not to a person, and
stay; each client's ``last_grant_at`` is stamped when its grants go, so the
rule that deletes a client some time after its last live grant counts from
the deletion.

:func:`remove_user_connector_data` is called by
``utils.account_deletion.delete_account`` inside its one transaction, before
the ``users`` row (Postgres enforces the foreign keys), with the user's row
locked. It deletes rows only and returns the paths of the account's files
for the caller to remove after the commit, so a rollback never leaves rows
naming deleted files. A file whose row is written while the lock is held
waits for it, then finds the account gone and is deleted by its writer
(mcp_remote/files.py). The file rows are locked in id order before they are
deleted, as the files janitor locks them, and the janitor passes over rows
locked here, so the two can't deadlock.
"""
from sqlalchemy import delete, select, update

from mcp_remote import files as connector_files
from models import (ConnectorFile, OAuthClient, OAuthCode, OAuthGrant, OAuthToken, db,
                    utcnow)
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
        'connector_files': delete(ConnectorFile).where(ConnectorFile.user_id == user_id),
    }
    statements = [(name, by_table.pop(name)) for name in CONNECTOR_DELETE_ORDER]
    if by_table:   # the order lost a table: never touch them in a second order
        raise RuntimeError(f'CONNECTOR_DELETE_ORDER does not name {sorted(by_table)}')
    return statements


def remove_user_connector_data(user, counts=None):
    """Delete ``user``'s connector tokens, codes and grants, then its file
    rows, in that order, in the session's transaction (the caller commits or
    rolls back).

    Fills ``counts``, when given, with the rows deleted per table. Returns
    the paths of the account's files, read before their rows go, for the
    caller to remove after the commit.
    """
    # Read before anything is deleted, with no lock: the stamp below then
    # touches the clients last among the sign-in tables, as the order says.
    client_pks = sorted(set(db.session.execute(
        select(OAuthGrant.client_pk).where(OAuthGrant.user_id == user.id)).scalars()))
    paths = []
    for name, statement in _statements(user.id, client_pks):
        if name == 'oauth_clients':
            if client_pks:
                db.session.execute(statement.execution_options(synchronize_session=False))
            continue
        if name == 'connector_files':
            # The rows locked in id order before the delete, the order the
            # files janitor takes them in, and their paths read as they are.
            paths = connector_files.user_file_paths(user.id, lock=True)
        deleted = db.session.execute(
            statement.execution_options(synchronize_session=False)).rowcount
        if counts is not None:
            counts[name] = deleted
    return paths
