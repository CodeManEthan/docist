"""The remote connector's sign-in tables, their removal with an account, the
switch that keeps them out of sight, and the privacy page's Connected apps
section, which shows only while the switch is on.

Account deletion with these rows, the schema-walk guard included, is in
test_account_delete.py; the same deletion under Postgres's foreign keys is in
test_account_delete_postgres.py.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, inspect

import app as flask_app_module
from models import (OAUTH_EXPIRED_KEPT, OAUTH_TTL, ConnectorFile, OAuthClient, OAuthCode,
                    OAuthGrant, OAuthToken, User, db, hash_token, utcnow)
from routes import legal
from utils import retention
from utils.connector_data import remove_user_connector_data

ROOT = Path(__file__).resolve().parents[2]
app = flask_app_module.app
OAUTH_TABLES = ('oauth_clients', 'oauth_grants', 'oauth_codes', 'oauth_tokens')


def _db(fn):
    with app.app_context():
        return fn()


def connect_app(user_id, tag, client=None):
    """Give ``user_id`` one connected app: a client (new unless ``client``,
    a client pk, is given), a grant, a spent and a live code, and an access
    and a refresh token. Returns ``{'client': pk, 'grant': id}``."""
    def _work():
        now = utcnow()
        if client is None:
            row = OAuthClient(client_id=f'client-{tag}', name=f'App {tag}',
                              redirect_uris=json.dumps([f'https://{tag}.example/cb']),
                              approved_at=now, last_grant_at=now - timedelta(days=5))
            db.session.add(row)
            db.session.flush()
            client_pk = row.id
        else:
            client_pk = client
        grant = OAuthGrant(user_id=user_id, client_pk=client_pk,
                           redirect_uri=f'https://{tag}.example/cb', scope='docist',
                           resource='https://mcp.docist.example/mcp')
        db.session.add(grant)
        db.session.flush()
        for n, used in ((1, now), (2, None)):
            db.session.add(OAuthCode(
                code_hash=hash_token(f'code-{tag}-{grant.id}-{n}'), grant_id=grant.id,
                redirect_uri=grant.redirect_uri, code_challenge='c' * 43,
                expires_at=now + OAUTH_TTL['code'], used_at=used))
        for kind in ('access', 'refresh'):
            db.session.add(OAuthToken(
                token_hash=hash_token(f'{kind}-{tag}-{grant.id}'), kind=kind,
                grant_id=grant.id, resource=grant.resource, scope='docist',
                expires_at=now + OAUTH_TTL[kind]))
        db.session.commit()
        return {'client': client_pk, 'grant': grant.id}
    return _db(_work)


def put_file(files_dir, user_id, name='scan.pdf', kind='upload', content=b'%PDF-1.4\n',
             created=None, expires=None):
    """Give ``user_id`` one /files file: its row and its file in
    ``files_dir``. Returns the file's id."""
    def _work():
        now = utcnow()
        file_id = os.urandom(16).hex()
        start = created or now
        (Path(files_dir) / file_id).write_bytes(content)
        db.session.add(ConnectorFile(id=file_id, user_id=user_id, name=name,
                                     bytes=len(content), kind=kind, created_at=start,
                                     expires_at=expires or start + timedelta(hours=24)))
        db.session.commit()
        return file_id
    return _db(_work)


def connector_counts(user_id):
    """The user's rows in each table that holds them."""
    def _work():
        grants = [g.id for g in OAuthGrant.query.filter_by(user_id=user_id)]
        return {
            'oauth_grants': len(grants),
            'oauth_codes': OAuthCode.query.filter(OAuthCode.grant_id.in_(grants)).count(),
            'oauth_tokens': OAuthToken.query.filter(OAuthToken.grant_id.in_(grants)).count(),
        }
    return _db(_work)


# --- the tables --------------------------------------------------------------

def test_create_all_makes_the_four_tables_and_leaves_users_alone(client):
    def _work():
        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        users = {c['name'] for c in inspector.get_columns('users')}
        fks = {t: {(fk['referred_table'], tuple(fk['constrained_columns']))
                   for fk in inspector.get_foreign_keys(t)} for t in OAUTH_TABLES}
        return tables, users, fks
    tables, users, fks = _db(_work)
    assert set(OAUTH_TABLES) <= tables
    assert users == {'id', 'email', 'password_hash', 'verified_at', 'plan',
                     'session_epoch', 'disabled', 'created_at'}
    assert fks == {
        'oauth_clients': set(),
        'oauth_grants': {('users', ('user_id',)), ('oauth_clients', ('client_pk',))},
        'oauth_codes': {('oauth_grants', ('grant_id',))},
        'oauth_tokens': {('oauth_grants', ('grant_id',))},
    }


def test_codes_tokens_and_secrets_are_kept_only_as_hashes():
    hashed = {'oauth_clients': 'secret_hash', 'oauth_codes': 'code_hash',
              'oauth_tokens': 'token_hash'}
    for model in (OAuthClient, OAuthGrant, OAuthCode, OAuthToken):
        columns = set(model.__table__.columns.keys())
        # No column that could hold a raw code, token or secret.
        assert not columns & {'code', 'token', 'secret', 'client_secret',
                              'access_token', 'refresh_token'}, model
        if model.__tablename__ in hashed:
            column = model.__table__.columns[hashed[model.__tablename__]]
            assert column.type.length == 64   # a sha256 hex digest
    assert OAuthCode.__table__.columns['code_hash'].unique
    assert OAuthToken.__table__.columns['token_hash'].unique


def test_clients_carry_what_eviction_and_the_unused_rule_need():
    columns = set(OAuthClient.__table__.columns.keys())
    assert {'approved_at', 'created_at', 'last_authorize_at', 'last_grant_at'} <= columns
    # An unapproved registration has no approval time.
    assert OAuthClient.__table__.columns['approved_at'].nullable


def test_a_grant_stores_its_last_use_and_goes_idle_after_the_refresh_lifetime(client,
                                                                             make_user):
    user = make_user()
    ids = connect_app(user.id, 'a')

    def _work():
        grant = db.session.get(OAuthGrant, ids['grant'])
        assert grant.last_used_at is not None
        assert grant.idle_until == grant.last_used_at + OAUTH_TTL['refresh']
        # No revoked grant is kept, so there is no column to mark one.
        assert 'revoked_at' not in OAuthGrant.__table__.columns.keys()
    _db(_work)


def test_lifetimes():
    assert OAUTH_TTL == {'code': timedelta(minutes=5), 'access': timedelta(hours=1),
                         'refresh': timedelta(days=30)}
    assert OAUTH_EXPIRED_KEPT == timedelta(days=1)


# --- the one deletion order ---------------------------------------------------

def test_the_connector_order_names_every_connector_table_children_first():
    order = retention.CONNECTOR_DELETE_ORDER
    assert sorted(order) == sorted(OAUTH_TABLES + ('connector_files',))
    assert order[-1] == 'connector_files'   # after the sign-in rows
    assert not set(order) & set(retention.DELETE_ORDER)
    position = {table: i for i, table in enumerate(order)}
    for model in (OAuthClient, OAuthGrant, OAuthCode, OAuthToken, ConnectorFile):
        for fk in model.__table__.foreign_keys:
            parent = fk.column.table.name
            if parent in position:   # a child is deleted before its parent
                assert position[model.__tablename__] < position[parent], (model, parent)


# --- remove_user_connector_data -----------------------------------------------

def test_removes_one_users_rows_in_order_and_keeps_the_rest(client, make_user):
    gone, kept = make_user(email='gone@x.io'), make_user(email='kept@x.io')
    first = connect_app(gone.id, 'a')
    connect_app(gone.id, 'a2', client=first['client'])   # a second Allow, same app
    shared = connect_app(kept.id, 'b', client=first['client'])
    other = connect_app(gone.id, 'c')
    gone_files = sorted([put_file(client.files_dir, gone.id),
                         put_file(client.files_dir, gone.id, 'out.pdf', kind='result',
                                  expires=utcnow() - timedelta(hours=1))])
    kept_file = put_file(client.files_dir, kept.id)
    kept_before = connector_counts(kept.id)
    statements = []

    def record(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith(('DELETE', 'UPDATE')):
            statements.append(statement.split()[0].upper() + ' '
                              + re.search(r'(oauth_\w+|connector_files)', statement).group(1))

    def _work():
        user = db.session.get(User, gone.id)
        counts = {}
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            files = remove_user_connector_data(user, counts)
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        db.session.commit()
        return files, counts
    files, counts = _db(_work)

    # Every file of the account, expired too, for removal after the commit;
    # nothing is removed from disk here.
    assert files == [str(client.files_dir / file_id) for file_id in gone_files]
    assert all(os.path.isfile(path) for path in files)
    assert counts == {'oauth_tokens': 6, 'oauth_codes': 6, 'oauth_grants': 3,
                      'connector_files': 2}
    assert statements == ['DELETE oauth_tokens', 'DELETE oauth_codes',
                          'DELETE oauth_grants', 'UPDATE oauth_clients',
                          'DELETE connector_files']
    assert set(connector_counts(gone.id).values()) == {0}
    assert connector_counts(kept.id) == kept_before
    assert _db(lambda: [r.id for r in ConnectorFile.query]) == [kept_file]

    def _clients():
        rows = {c.id: c for c in OAuthClient.query}
        return (set(rows), rows[shared['client']].last_grant_at,
                rows[other['client']].last_grant_at)
    pks, shared_stamp, other_stamp = _db(_clients)
    # Registrations belong to the apps and stay; each learns its grant ended.
    assert pks == {first['client'], other['client']}
    assert utcnow() - shared_stamp < timedelta(minutes=1)
    assert utcnow() - other_stamp < timedelta(minutes=1)


def test_nothing_to_remove(client, make_user):
    user = make_user()
    statements = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    def _work():
        counts = {}
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            files = remove_user_connector_data(db.session.get(User, user.id), counts)
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        return files, counts
    files, counts = _db(_work)
    assert files == []
    assert counts == {'oauth_tokens': 0, 'oauth_codes': 0, 'oauth_grants': 0,
                      'connector_files': 0}
    assert not any(s.lstrip().upper().startswith('UPDATE') for s in statements)


def test_it_leaves_the_commit_to_the_caller(client, make_user):
    user = make_user()
    connect_app(user.id, 'a')

    def _work():
        remove_user_connector_data(db.session.get(User, user.id))
        db.session.rollback()
    _db(_work)
    assert connector_counts(user.id) == {'oauth_grants': 1, 'oauth_codes': 2,
                                         'oauth_tokens': 2}


# --- the switch -----------------------------------------------------------------

@pytest.mark.parametrize('value, expected', [(None, False), ('', False), ('1', True),
                                             ('on', True), ('0', False)])
def test_the_switch_is_off_unless_set(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv('DOCIST_MCP_REMOTE', raising=False)
    else:
        monkeypatch.setenv('DOCIST_MCP_REMOTE', value)
    assert flask_app_module._env_flag('DOCIST_MCP_REMOTE') is expected


def _started_config(extra):
    env = {k: v for k, v in os.environ.items() if k != 'DOCIST_MCP_REMOTE'}
    env.update(DATABASE_URL='sqlite://', PYTHONPATH=str(ROOT), **extra)
    with tempfile.TemporaryDirectory() as cwd:
        done = subprocess.run(
            [sys.executable, '-c', "import app; print(app.app.config['MCP_REMOTE'])"],
            cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()[-1]


def test_startup_reads_the_switch_once():
    assert _started_config({}) == 'False'
    assert _started_config({'DOCIST_MCP_REMOTE': '1',
                            'DOCIST_BASE_URL': 'https://docist.example'}) == 'True'
    # On only with an issuer: the flag alone is not enough.
    assert _started_config({'DOCIST_MCP_REMOTE': '1', 'DOCIST_BASE_URL': ''}) == 'False'


# --- /privacy ---------------------------------------------------------------------

def _privacy(client):
    resp = client.get('/privacy')
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def _retention(body, name):
    return re.findall(r'<span data-retention="%s">([^<]*)</span>' % name, body)


def test_switch_off_privacy_says_nothing_about_connected_apps(client, monkeypatch):
    monkeypatch.setitem(app.config, 'MCP_REMOTE', False)
    body = _privacy(client)
    assert 'id="connected-apps"' not in body
    assert 'Connected apps' not in body and 'connected apps' not in body
    assert not _retention(body, 'oauth-idle')


def test_the_switch_is_off_in_the_test_app():
    assert app.config['MCP_REMOTE'] is False


def test_switch_on_privacy_says_what_a_connected_app_keeps(client, monkeypatch):
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    body = _privacy(client)
    section = body[body.index('id="connected-apps"'):body.index('id="delete"')]
    text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', section))
    for phrase in ("app's name", 'address Docist sends you back to', 'last used',
                   'never the code or token itself', 'never sees your password',
                   'Resetting your password disconnects every app',
                   'until you disconnect it'):
        assert phrase in text, phrase
    assert _retention(body, 'oauth-code') == ['5 minutes']
    assert _retention(body, 'oauth-access') == ['1 hour']
    assert _retention(body, 'oauth-idle') == ['30 days']
    assert _retention(body, 'oauth-expired') == ['1 day']
    # And the deletion list names them.
    delete = body[body.index('id="delete"'):body.index('id="payments"')]
    assert 'your connected apps, with their sign-in codes and tokens' in delete


def test_switch_on_numbers_come_from_the_lifetimes(client, monkeypatch):
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setattr(legal, 'OAUTH_TTL', {'code': timedelta(minutes=10),
                                             'access': timedelta(hours=2),
                                             'refresh': timedelta(days=1)})
    monkeypatch.setattr(legal, 'OAUTH_EXPIRED_KEPT', timedelta(days=3))
    body = _privacy(client)
    assert _retention(body, 'oauth-code') == ['10 minutes']
    assert _retention(body, 'oauth-access') == ['2 hours']
    assert _retention(body, 'oauth-idle') == ['1 day']
    assert _retention(body, 'oauth-expired') == ['3 days']


def test_data_md_states_the_same_lifetimes():
    text = (ROOT / 'docs' / 'DATA.md').read_text(encoding='utf-8')
    section = text[text.index('## Connected apps'):text.index('## Deleting an account')]
    assert 'DOCIST_MCP_REMOTE' in section
    minutes = int(OAUTH_TTL['code'].total_seconds() // 60)
    hours = int(OAUTH_TTL['access'].total_seconds() // 3600)
    days = OAUTH_TTL['refresh'].days
    assert f'for {minutes} minutes' in section
    assert f'for {hours} hour' in section
    assert f'for {days}\ndays' in section or f'for {days} days' in section
    assert f'unused for {days} days' in section
    assert OAUTH_EXPIRED_KEPT == timedelta(days=1) and 'a day after they expire' in section
    summary = text[text.index('## Summary'):text.index('## Accounts')]
    for table in OAUTH_TABLES:
        assert f'`{table}`' in summary, table
