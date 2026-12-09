"""The registration cap on a real Postgres, where several workers register at
once. The in-memory SQLite of the rest of the suite has one shared
connection and can't show a race. Skipped without Postgres, as
test_account_delete_postgres.py describes."""
import threading
from datetime import timedelta

import pytest
from flask import Flask
from sqlalchemy import func, select

import app as flask_app_module
from mcp_remote import clients
from models import OAuthClient, db, utcnow
from test_account_delete_postgres import pg_url  # noqa: F401 - the Postgres fixture

app = flask_app_module.app
THREADS = 8


@pytest.fixture
def pg_app(pg_url, monkeypatch):  # noqa: F811
    pytest.importorskip('psycopg')
    pg = Flask('docist_pg_register_test')
    skip = {'SQLALCHEMY_DATABASE_URI', 'SQLALCHEMY_ENGINE_OPTIONS', 'SQLALCHEMY_BINDS'}
    pg.config.update({k: v for k, v in app.config.items() if k not in skip})
    pg.config.update(SQLALCHEMY_DATABASE_URI=pg_url, SQLALCHEMY_ENGINE_OPTIONS={},
                     MCP_REMOTE=True, OAUTH_ISSUER='https://docist.example')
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

    start, results = threading.Barrier(THREADS), []

    def worker():
        with pg_app.app_context():
            start.wait(20)
            try:
                client, _ = clients.register({'redirect_uris': ['https://b.example/cb']})
                results.append(client.client_id)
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
    assert all(isinstance(r, str) for r in results), results
    with pg_app.app_context():
        count = db.session.execute(
            select(func.count()).select_from(OAuthClient)
            .where(OAuthClient.approved_at.is_(None))).scalar_one()
        kept = set(db.session.execute(select(OAuthClient.client_id)).scalars())
    assert count == 4
    assert not any(cid.startswith('old-') for cid in kept)
