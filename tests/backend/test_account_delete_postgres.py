"""Account deletion and the Polar webhook meeting on a real Postgres.

Both take ``billing.lock_user`` (``SELECT ... FOR UPDATE``) on the user before
anything else, so a webhook event for an account that is being deleted waits
for the deletion's commit, then finds no live user and revokes the
subscription the event names (a checkout that was open at deletion). The
in-memory SQLite the rest of the suite runs on has one shared connection and
can't show this, so this file runs against Postgres:

- ``DOCIST_TEST_POSTGRES_URL``, if set: a database this test may wipe (it
  drops and creates every table);
- otherwise a throwaway cluster started from ``initdb``/``pg_ctl`` on PATH (or
  under /usr/lib/postgresql/*/bin) in a temporary folder, stopped at the end;
- otherwise the tests are skipped.
"""
import glob
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import types

import pytest
from flask import Flask
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import app as flask_app_module
from billing_helpers import AlreadyCanceled, FakePolar, Invalid, NotFound, PRODUCT, SECRET
from models import (BillingPendingRevoke, BillingSubscription, ConnectorFile, OAuthClient,
                    OAuthCode, OAuthGrant, OAuthToken, ProcessedWebhook, User, db, utcnow)
from utils import account_deletion, billing

app = flask_app_module.app

SUB_LIVE = 'sub-live-pg'
SUB_LATE = 'sub-late-pg'
WAIT = 20   # seconds any one step may take before the test gives up


def _pg_bin(name):
    found = shutil.which(name)
    if found:
        return found
    candidates = sorted(glob.glob(f'/usr/lib/postgresql/*/bin/{name}'))
    return candidates[-1] if candidates else None


def _free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture(scope='module')
def pg_url():
    url = os.environ.get('DOCIST_TEST_POSTGRES_URL')
    if url:
        yield url
        return
    initdb, pg_ctl = _pg_bin('initdb'), _pg_bin('pg_ctl')
    if not (initdb and pg_ctl):
        pytest.skip('no Postgres: set DOCIST_TEST_POSTGRES_URL or put initdb on PATH')
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        pytest.skip('initdb refuses to run as root; set DOCIST_TEST_POSTGRES_URL')
    base = tempfile.mkdtemp(prefix='docist-pg-')
    data = os.path.join(base, 'data')
    port = _free_port()
    try:
        subprocess.run([initdb, '-D', data, '-U', 'docist', '--auth=trust', '-E', 'UTF8',
                        '--no-sync'], check=True, capture_output=True, timeout=120)
        subprocess.run([pg_ctl, '-D', data, '-w', '-t', '60', '-l', os.path.join(base, 'log'),
                        '-o', f"-c listen_addresses=127.0.0.1 -c port={port} "
                              "-c unix_socket_directories='' -c fsync=off", 'start'],
                       check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        shutil.rmtree(base, ignore_errors=True)
        pytest.skip(f'could not start a throwaway Postgres: {exc!r}')
    try:
        yield f'postgresql+psycopg://docist@127.0.0.1:{port}/postgres'
    finally:
        subprocess.run([pg_ctl, '-D', data, '-m', 'immediate', '-w', 'stop'],
                       capture_output=True, timeout=60)
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def pg_app(pg_url, tmp_path, monkeypatch):
    """A second Flask app on the same ``db``, bound to Postgres, with
    billing on."""
    pytest.importorskip('psycopg')
    pg = Flask('docist_pg_lock_test')
    skip = {'SQLALCHEMY_DATABASE_URI', 'SQLALCHEMY_ENGINE_OPTIONS', 'SQLALCHEMY_BINDS'}
    pg.config.update({key: value for key, value in app.config.items() if key not in skip})
    pg.config.update(
        SQLALCHEMY_DATABASE_URI=pg_url, SQLALCHEMY_ENGINE_OPTIONS={},
        OUTPUT_FOLDER=str(tmp_path / 'output'), STAGING_FOLDER=str(tmp_path / 'staging'),
        FILES_FOLDER=str(tmp_path / 'files'),
        POLAR_SERVER='sandbox', POLAR_ACCESS_TOKEN='polar_oat_test',
        POLAR_PRODUCT_ID=PRODUCT, POLAR_WEBHOOK_SECRET=SECRET)
    (tmp_path / 'output').mkdir()
    db.init_app(pg)
    monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example')
    with pg.app_context():
        db.drop_all()
        db.create_all()
    try:
        yield pg
    finally:
        with pg.app_context():
            db.session.remove()
            db.drop_all()
            for engine in db.engines.values():
                engine.dispose()


class HeldPolar(FakePolar):
    """The fake Polar client, thread-safe, holding one call open until the
    test releases it."""

    def __init__(self):
        super().__init__()
        self.guard = threading.Lock()
        self.inside = threading.Event()
        self.release = threading.Event()

    def _record(self, name, *args, **kwargs):
        with self.guard:
            return super()._record(name, *args, **kwargs)

    def _revoke(self, subscription_id):
        result = super()._revoke(subscription_id)
        if subscription_id == SUB_LIVE:
            self.inside.set()
            assert self.release.wait(WAIT)
        return result


@pytest.fixture
def held_polar(monkeypatch):
    fake = HeldPolar()
    monkeypatch.setattr(billing, 'polar_client', fake)
    monkeypatch.setattr(billing, 'sdk_errors', lambda: types.SimpleNamespace(
        AlreadyCanceledSubscription=AlreadyCanceled, ResourceNotFound=NotFound,
        HTTPValidationError=Invalid))
    return fake


def _paying_user(pg):
    with pg.app_context():
        user = User(email='gone@x.io', verified_at=utcnow(), plan='monthly')
        user.set_password('pw-12345678')
        db.session.add(user)
        db.session.flush()
        db.session.add(BillingSubscription(user_id=user.id, polar_subscription_id=SUB_LIVE,
                                           status='active', last_event_at=utcnow()))
        db.session.commit()
        return user.id


def _checkout_completed(user_id):
    """The event a checkout that was open at deletion sends once it completes."""
    return {'type': 'subscription.created', 'timestamp': '2026-12-01T12:00:00Z',
            'data': {'id': SUB_LATE, 'status': 'active', 'product_id': PRODUCT,
                     'customer': {'id': 'cus_1', 'external_id': str(user_id)},
                     'current_period_end': '2027-01-01T12:00:00Z',
                     'cancel_at_period_end': False}}


def _waiting_on_a_row_lock(pg):
    """True once some session is waiting on a lock in a ``FOR UPDATE``."""
    with pg.app_context():
        with db.engine.connect() as conn:
            return bool(conn.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND query ILIKE '%FOR UPDATE%'")).scalar())


def _in_thread(pg, fn, results, key, done):
    def run():
        with pg.app_context():
            try:
                results[key] = fn()
            except Exception as exc:   # noqa: BLE001 -- reported by the test
                db.session.rollback()
                results[key] = exc
            finally:
                done.set()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


@pytest.mark.parametrize('skip_billing', [False, True])
def test_a_webhook_during_a_deletion_waits_then_finds_no_user(pg_app, held_polar,
                                                              monkeypatch, skip_billing):
    pg = pg_app
    user_id = _paying_user(pg)
    if skip_billing:
        # No Polar call to hold the deletion in: hold it at the row deletes,
        # still inside the locked transaction.
        rows = account_deletion._delete_rows

        def held_rows(uid):
            held_polar.inside.set()
            assert held_polar.release.wait(WAIT)
            return rows(uid)

        monkeypatch.setattr(account_deletion, '_delete_rows', held_rows)

    results, deleted, handled = {}, threading.Event(), threading.Event()

    def delete():
        return account_deletion.delete_account(db.session.get(User, user_id),
                                               skip_billing=skip_billing)

    def webhook():
        outcome = billing.handle_event(_checkout_completed(user_id), 'msg_pg_1')
        db.session.commit()
        return outcome

    deleting = _in_thread(pg, delete, results, 'delete', deleted)
    try:
        assert held_polar.inside.wait(WAIT), results
        # The deletion now holds the user's lock, inside its Polar call (or its
        # row deletes). The event arrives.
        delivering = _in_thread(pg, webhook, results, 'webhook', handled)
        deadline = time.monotonic() + WAIT
        while not _waiting_on_a_row_lock(pg):
            assert time.monotonic() < deadline, 'the webhook never waited on the lock'
            assert not handled.is_set(), results
            time.sleep(0.05)
        assert not handled.is_set()
    finally:
        held_polar.release.set()
    deleting.join(WAIT)
    delivering.join(WAIT)
    assert deleted.is_set() and handled.is_set()

    report = results['delete']
    assert isinstance(report, account_deletion.Report), report
    assert results['webhook'] == 'ignored'
    expected = [] if skip_billing else [('revoke', (SUB_LIVE,), {}),
                                        ('delete_customer', (str(user_id),),
                                         {'anonymize': True})]
    # The webhook ran only after the commit: it found no user and revoked
    # the late checkout's subscription.
    assert held_polar.calls == expected + [('revoke', (SUB_LATE,), {})]
    with pg.app_context():
        assert db.session.get(User, user_id) is None
        assert db.session.query(BillingSubscription).count() == 0
        assert db.session.get(ProcessedWebhook, 'msg_pg_1') is not None
        assert db.session.query(BillingPendingRevoke).count() == 0


def _connected_user(pg):
    """A user with one connected app: a grant with a code and two tokens."""
    with pg.app_context():
        user = User(email='apps@x.io', verified_at=utcnow())
        user.set_password('pw-12345678')
        client = OAuthClient(client_id='client-pg', name='App', redirect_uris='[]',
                             approved_at=utcnow())
        db.session.add_all([user, client])
        db.session.flush()
        grant = OAuthGrant(user_id=user.id, client_pk=client.id, redirect_uri='https://a/cb',
                           scope='docist', resource='https://mcp.docist.example/mcp')
        db.session.add(grant)
        db.session.flush()
        db.session.add(OAuthCode(code_hash='c' * 64, grant_id=grant.id, redirect_uri='x',
                                 code_challenge='c' * 43, expires_at=utcnow()))
        for kind in ('access', 'refresh'):
            db.session.add(OAuthToken(token_hash=kind[0] * 64, kind=kind, grant_id=grant.id,
                                      resource='r', scope='docist', expires_at=utcnow()))
        db.session.commit()
        return user.id, grant.id


def test_a_connected_app_is_deleted_under_postgres_foreign_keys(pg_app):
    pg = pg_app
    user_id, grant_id = _connected_user(pg)
    with pg.app_context():
        # The keys are enforced: a grant can't go before its tokens.
        with pytest.raises(IntegrityError):
            db.session.execute(text('DELETE FROM oauth_grants WHERE id = :g'),
                               {'g': grant_id})
            db.session.flush()
        db.session.rollback()

        report = account_deletion.delete_account(db.session.get(User, user_id),
                                                 skip_billing=True)
    assert report.rows['oauth_tokens'] == 2
    assert report.rows['oauth_codes'] == 1
    assert report.rows['oauth_grants'] == 1
    with pg.app_context():
        assert db.session.get(User, user_id) is None
        for model in (OAuthGrant, OAuthCode, OAuthToken):
            assert db.session.query(model).count() == 0, model
        client = db.session.query(OAuthClient).one()   # the app's registration stays
        assert client.last_grant_at is not None


def test_connector_files_are_deleted_under_postgres_foreign_keys(pg_app, tmp_path):
    from mcp_remote import files as connector_files
    pg = pg_app
    folder = tmp_path / 'files'
    folder.mkdir()
    user_id, _grant_id = _connected_user(pg)
    with pg.app_context():
        # The key is enforced: no file row for an account that isn't there.
        with pytest.raises(IntegrityError):
            db.session.add(ConnectorFile(id='0' * 32, user_id=user_id + 1000, name='x.pdf',
                                         bytes=1, kind='result', expires_at=utcnow()))
            db.session.flush()
        db.session.rollback()
        row = connector_files.add_result(
            user_id, 'scan-merged.pdf', lambda path: open(path, 'wb').write(b'%PDF-1.4\n'))
        stored = row.id
        assert (folder / stored).is_file()

        report = account_deletion.delete_account(db.session.get(User, user_id),
                                                 skip_billing=True)
    assert report.rows['connector_files'] == 1
    assert report.connector_files == 1
    assert list(folder.iterdir()) == []
    with pg.app_context():
        assert db.session.query(ConnectorFile).count() == 0
        # A call still running for the deleted account: its result is refused
        # and its file removed at once.
        with pytest.raises(connector_files.OwnerGone):
            connector_files.add_result(
                user_id, 'late.pdf', lambda path: open(path, 'wb').write(b'%PDF-1.4\n'))
    assert list(folder.iterdir()) == []


# --- the files janitor beside an account deletion ---------------------------------------------
def _user_with_files(pg, folder, email, count, expired=True):
    """A user with ``count`` /files rows and their files; expired ones by
    default, so the janitor wants the same rows the deletion does. Returns
    ``(user id, file ids)``."""
    from datetime import timedelta
    with pg.app_context():
        user = User(email=email, verified_at=utcnow())
        user.set_password('pw-12345678')
        db.session.add(user)
        db.session.flush()
        now, ids = utcnow(), []
        for n in range(count):
            file_id = os.urandom(16).hex()
            (folder / file_id).write_bytes(b'%PDF-1.4\n')
            ends = now - timedelta(minutes=1) if expired else now + timedelta(hours=1)
            db.session.add(ConnectorFile(id=file_id, user_id=user.id, name=f'f{n}.pdf',
                                         bytes=9, kind='upload', created_at=now,
                                         expires_at=ends))
            ids.append(file_id)
        db.session.commit()
        return user.id, sorted(ids)


def test_the_files_janitor_passes_over_rows_a_deletion_holds(pg_app, tmp_path, monkeypatch):
    from mcp_remote import files as connector_files
    pg = pg_app
    folder = tmp_path / 'files'
    folder.mkdir()
    user_id, mine = _user_with_files(pg, folder, 'gone@x.io', 6)
    _other, theirs = _user_with_files(pg, folder, 'stays@x.io', 3)
    rows = account_deletion._delete_rows
    inside, release = threading.Event(), threading.Event()

    def held_rows(uid):
        out = rows(uid)          # the user's file rows are now deleted and locked
        inside.set()
        assert release.wait(WAIT)
        return out

    monkeypatch.setattr(account_deletion, '_delete_rows', held_rows)
    results, deleted, swept = {}, threading.Event(), threading.Event()
    deleting = _in_thread(pg, lambda: account_deletion.delete_account(
        db.session.get(User, user_id), skip_billing=True), results, 'delete', deleted)
    try:
        assert inside.wait(WAIT), results
        # The deletion holds the user's rows to its commit. The janitor runs
        # now and must not wait for them.
        sweeping = _in_thread(pg, lambda: connector_files.sweep(pg.config), results,
                              'sweep', swept)
        assert swept.wait(WAIT), 'the janitor waited on rows the deletion holds'
        assert not deleted.is_set()
    finally:
        release.set()
    deleting.join(WAIT)
    sweeping.join(WAIT)
    assert deleted.is_set()
    assert results['sweep'] == {'expired': 3, 'lost': 0, 'orphans': 0}, results
    report = results['delete']
    assert isinstance(report, account_deletion.Report), report
    assert report.rows['connector_files'] == 6 and report.connector_files == 6
    assert list(folder.iterdir()) == []
    with pg.app_context():
        assert db.session.query(ConnectorFile).count() == 0
    assert len(mine) == 6 and len(theirs) == 3


def test_a_deletion_waits_for_the_files_janitor_then_finishes(pg_app, tmp_path, monkeypatch):
    from mcp_remote import files as connector_files
    pg = pg_app
    folder = tmp_path / 'files'
    folder.mkdir()
    user_id, mine = _user_with_files(pg, folder, 'gone@x.io', 4)
    chunks = connector_files._chunks
    inside, release = threading.Event(), threading.Event()

    def held_chunks(items):
        items = list(items)
        if items and not inside.is_set():   # the expired rows are locked: hold here
            inside.set()
            assert release.wait(WAIT)
        return chunks(items)

    monkeypatch.setattr(connector_files, '_chunks', held_chunks)
    results, deleted, swept = {}, threading.Event(), threading.Event()
    sweeping = _in_thread(pg, lambda: connector_files.sweep(pg.config), results, 'sweep',
                          swept)
    try:
        assert inside.wait(WAIT), results
        deleting = _in_thread(pg, lambda: account_deletion.delete_account(
            db.session.get(User, user_id), skip_billing=True), results, 'delete', deleted)
        deadline = time.monotonic() + WAIT
        while not _waiting_on_a_row_lock(pg):
            assert time.monotonic() < deadline, 'the deletion never waited on the rows'
            assert not deleted.is_set(), results
            time.sleep(0.05)
    finally:
        release.set()
    sweeping.join(WAIT)
    deleting.join(WAIT)
    assert swept.is_set() and deleted.is_set()
    assert results['sweep'] == {'expired': 4, 'lost': 0, 'orphans': 0}, results
    report = results['delete']
    assert isinstance(report, account_deletion.Report), report
    assert report.rows['connector_files'] == 0 and report.rows['users'] == 1
    assert list(folder.iterdir()) == []
    with pg.app_context():
        assert db.session.get(User, user_id) is None
        assert db.session.query(ConnectorFile).count() == 0
    assert len(mine) == 4


def test_the_files_janitor_and_deletions_run_at_once_without_a_deadlock(pg_app, tmp_path):
    from mcp_remote import files as connector_files
    pg = pg_app
    folder = tmp_path / 'files'
    folder.mkdir()
    for attempt in range(8):
        users = [_user_with_files(pg, folder, f'u{attempt}-{n}@x.io', 60)[0] for n in range(3)]
        start, results, threads = threading.Barrier(5), {}, []

        def released(fn):
            def run():
                start.wait()
                return fn()
            return run

        for n, user_id in enumerate(users):
            threads.append(_in_thread(pg, released(
                lambda uid=user_id: account_deletion.delete_account(
                    db.session.get(User, uid), skip_billing=True)),
                results, f'delete{n}', threading.Event()))
        for n in range(2):
            threads.append(_in_thread(pg, released(lambda: connector_files.sweep(pg.config)),
                                      results, f'sweep{n}', threading.Event()))
        for thread in threads:
            thread.join(120)
        assert not any(thread.is_alive() for thread in threads), results
        failures = {key: value for key, value in results.items()
                    if isinstance(value, Exception)}
        assert not failures, (attempt, failures)
        swept = sum(results[f'sweep{n}']['expired'] for n in range(2))
        deleted = sum(results[f'delete{n}'].rows['connector_files'] for n in range(3))
        assert swept + deleted == 180, (attempt, results)
        assert list(folder.iterdir()) == []
        with pg.app_context():
            assert db.session.query(ConnectorFile).count() == 0
            assert db.session.query(User).count() == 0
