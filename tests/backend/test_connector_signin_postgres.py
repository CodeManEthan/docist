"""The sign-in server's races on a real Postgres, where several workers act
at once: registrations into a full store, one code or refresh token
redeemed twice at the same moment, and a refresh during an account
deletion. The in-memory SQLite of the rest of the suite has one shared
connection and can't show a race. Skipped without Postgres, as
test_account_delete_postgres.py describes."""
import secrets
import threading
import time
from datetime import timedelta

import pytest
from flask import Flask
from sqlalchemy import func, select
from werkzeug.datastructures import MultiDict

import app as flask_app_module
from mcp_remote import clients, oauth
from models import OAuthClient, OAuthGrant, OAuthToken, User, db, utcnow
from utils import account_deletion
from utils.billing import lock_user
from test_account_delete_postgres import pg_url  # noqa: F401 - the Postgres fixture

app = flask_app_module.app
THREADS = 8
SLOW = 120   # seconds a race may take on a loaded machine before the test gives up


@pytest.fixture
def pg_app(pg_url, tmp_path, monkeypatch):  # noqa: F811
    pytest.importorskip('psycopg')
    pg = Flask('docist_pg_register_test')
    skip = {'SQLALCHEMY_DATABASE_URI', 'SQLALCHEMY_ENGINE_OPTIONS', 'SQLALCHEMY_BINDS'}
    pg.config.update({k: v for k, v in app.config.items() if k not in skip})
    pg.config.update(SQLALCHEMY_DATABASE_URI=pg_url, SQLALCHEMY_ENGINE_OPTIONS={},
                     MCP_REMOTE=True, OAUTH_ISSUER='https://docist.example',
                     OUTPUT_FOLDER=str(tmp_path / 'output'),
                     STAGING_FOLDER=str(tmp_path / 'staging'),
                     FILES_FOLDER=str(tmp_path / 'files'))
    (tmp_path / 'output').mkdir()
    db.init_app(pg)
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


def test_concurrent_registrations_into_a_full_store_keep_the_cap(pg_app, monkeypatch):
    monkeypatch.setattr(clients, 'UNAPPROVED_CAP', 4)
    now = utcnow()
    with pg_app.app_context():
        for n in range(4):
            db.session.add(OAuthClient(client_id=f'old-{n}', name='old',
                                       redirect_uris='["https://a.example/cb"]',
                                       created_at=now - timedelta(hours=4 - n)))
        db.session.commit()

    # Released together; generous waits, since a loaded machine can be slow
    # to start threads or open connections. Every thread records what
    # happened to it, a barrier that broke included, so a failure says why.
    start, results = threading.Barrier(THREADS, timeout=SLOW), []

    def worker():
        try:
            with pg_app.app_context():
                try:
                    start.wait()
                    client, _ = clients.register({'redirect_uris': ['https://b.example/cb']})
                    results.append(client.client_id)
                finally:
                    db.session.remove()
        except BaseException as exc:   # noqa: BLE001 - reported below
            results.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + SLOW
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    running = sum(thread.is_alive() for thread in threads)
    assert not running, f'{running} registrations still running after {SLOW} s: {results}'
    assert len(results) == THREADS, results
    assert all(isinstance(r, str) for r in results), results
    with pg_app.app_context():
        count = db.session.execute(
            select(func.count()).select_from(OAuthClient)
            .where(OAuthClient.approved_at.is_(None))).scalar_one()
        kept = set(db.session.execute(select(OAuthClient.client_id)).scalars())
    assert count == 4
    assert not any(cid.startswith('old-') for cid in kept)


# --- codes and refresh tokens redeemed at the same moment ------------------------------------
REDIRECT = 'https://app.example/cb'


def _connected(pg):
    """A verified user, a public client and a fresh code: (user id, client
    id, code, verifier)."""
    verifier = secrets.token_urlsafe(48)
    with pg.app_context():
        user = User(email='race@x.io', verified_at=utcnow())
        user.set_password('pw-12345678')
        client = OAuthClient(client_id='race-client', name='Race',
                             redirect_uris=f'["{REDIRECT}"]', created_at=utcnow())
        db.session.add_all([user, client])
        db.session.commit()
        req = oauth.AuthRequest(client=client, redirect_uri=REDIRECT, state=None,
                                code_challenge=oauth.s256(verifier),
                                resource='https://docist.example/mcp', scope='docist',
                                fields={})
        code = oauth.issue_code(user.id, req)
        return user.id, client.client_id, code, verifier


def _code_form(code, verifier):
    return MultiDict({'grant_type': 'authorization_code', 'code': code,
                      'redirect_uri': REDIRECT, 'code_verifier': verifier})


def _at_once(pg, call):
    """Run ``call(client)`` in THREADS threads released together; return
    what each returned or raised."""
    start, results = threading.Barrier(THREADS), []

    def worker():
        with pg.app_context():
            client = clients.find('race-client')
            start.wait(20)
            try:
                results.append(call(client))
            except Exception as exc:   # noqa: BLE001 - reported below
                results.append(exc)
            finally:
                db.session.remove()

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert len(results) == THREADS
    return results


def _rows(pg):
    with pg.app_context():
        return {model.__tablename__: db.session.execute(
            select(func.count()).select_from(model)).scalar_one()
            for model in (OAuthGrant, OAuthToken)}


def test_one_code_redeemed_at_once_by_many_gives_one_pair_then_ends_it(pg_app):
    _, _, code, verifier = _connected(pg_app)
    results = _at_once(pg_app, lambda client: oauth.exchange_code(
        client, _code_form(code, verifier)))
    won = [r for r in results if isinstance(r, dict)]
    lost = [r for r in results if not isinstance(r, dict)]
    assert len(won) == 1
    assert all(isinstance(r, oauth.OAuthError) and r.error == 'invalid_grant' for r in lost)
    # The second redemption ended the grant and the pair the first one got.
    assert _rows(pg_app) == {'oauth_grants': 0, 'oauth_tokens': 0}


def test_one_refresh_token_presented_at_once_by_many_rotates_once_then_ends_it(pg_app):
    _, _, code, verifier = _connected(pg_app)
    with pg_app.app_context():
        first = oauth.exchange_code(clients.find('race-client'), _code_form(code, verifier))
    form = MultiDict({'grant_type': 'refresh_token', 'refresh_token': first['refresh_token']})
    results = _at_once(pg_app, lambda client: oauth.refresh(client, form))
    won = [r for r in results if isinstance(r, dict)]
    lost = [r for r in results if not isinstance(r, dict)]
    assert len(won) == 1
    assert all(isinstance(r, oauth.OAuthError) and r.error == 'invalid_grant' for r in lost)
    assert _rows(pg_app) == {'oauth_grants': 0, 'oauth_tokens': 0}


def test_a_refresh_during_an_account_deletion_waits_then_finds_nothing(pg_app):
    user_id, _, code, verifier = _connected(pg_app)
    with pg_app.app_context():
        first = oauth.exchange_code(clients.find('race-client'), _code_form(code, verifier))
    form = MultiDict({'grant_type': 'refresh_token', 'refresh_token': first['refresh_token']})
    looked_up, outcome = threading.Event(), []

    def refresh():
        with pg_app.app_context():
            client = clients.find('race-client')
            looked_up.set()
            try:
                outcome.append(oauth.refresh(client, form))
            except Exception as exc:   # noqa: BLE001 - checked below
                outcome.append(exc)
            finally:
                db.session.remove()

    with pg_app.app_context():
        user = lock_user(user_id)   # what delete_account holds from its start
        thread = threading.Thread(target=refresh)
        thread.start()
        assert looked_up.wait(20)
        thread.join(1.5)
        assert thread.is_alive() and not outcome, 'the refresh did not wait for the lock'
        report = account_deletion.delete_account(user, skip_billing=True)
    thread.join(30)
    assert not thread.is_alive()
    assert report.rows['oauth_grants'] == 1
    assert isinstance(outcome[0], oauth.OAuthError) and outcome[0].error == 'invalid_grant'
    assert _rows(pg_app) == {'oauth_grants': 0, 'oauth_tokens': 0}
    with pg_app.app_context():
        assert db.session.get(User, user_id) is None


def test_an_allow_during_an_account_deletion_waits_then_makes_nothing(pg_app):
    user_id, _, _, verifier = _connected(pg_app)
    outcome, started = [], threading.Event()

    def allow():
        with pg_app.app_context():
            client = clients.find('race-client')
            req = oauth.AuthRequest(client=client, redirect_uri=REDIRECT, state=None,
                                    code_challenge=oauth.s256(verifier),
                                    resource='https://docist.example/mcp', scope='docist',
                                    fields={})
            started.set()
            try:
                outcome.append(oauth.issue_code(user_id, req))
            except Exception as exc:   # noqa: BLE001 - checked below
                outcome.append(exc)
            finally:
                db.session.remove()

    with pg_app.app_context():
        user = lock_user(user_id)
        thread = threading.Thread(target=allow)
        thread.start()
        assert started.wait(20)
        thread.join(1.5)
        assert thread.is_alive() and not outcome
        account_deletion.delete_account(user, skip_billing=True)
    thread.join(30)
    assert isinstance(outcome[0], oauth.OAuthError) and outcome[0].error == 'access_denied'
    assert _rows(pg_app) == {'oauth_grants': 0, 'oauth_tokens': 0}
