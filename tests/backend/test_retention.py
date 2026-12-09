"""Old account records: usage rows, spent email tokens and revoked API keys
are deleted once older than DATA_RETENTION_DAYS (utils/retention.py).

Rows are written straight into the database with fixed timestamps and the
cleanup is called with a fixed ``now``, so "just inside" and "just outside"
the limit are exact.
"""
import logging
import time
from datetime import date, datetime, timedelta

import pytest

import app as flask_app_module
from models import ApiKey, EmailToken, Usage, User, db
from utils import metering, retention
from utils.cleanup import RetentionJanitor
from utils.retention import purge_old_data

app = flask_app_module.app

NOW = datetime(2026, 6, 15, 12, 0, 0)
TODAY = NOW.date()
SECOND = timedelta(seconds=1)


def days_ago(n):
    return NOW - timedelta(days=n)


@pytest.fixture
def user_id(make_user):
    return make_user().id


def add(*rows):
    with app.app_context():
        db.session.add_all(rows)
        db.session.commit()
        for row in rows:          # load and detach, so tests can read them
            db.session.refresh(row)
            db.session.expunge(row)


_serial = iter(range(10 ** 6))


def token(user_id, used_at=None, expires_at=None, purpose="reset"):
    n = next(_serial)
    return EmailToken(user_id=user_id, purpose=purpose, token_hash=f"t{n:063d}",
                      expires_at=expires_at, used_at=used_at,
                      created_at=(expires_at or used_at) - timedelta(hours=1))


def key(user_id, revoked_at=None, created_at=None):
    n = next(_serial)
    return ApiKey(user_id=user_id, prefix="dk_x", key_hash=f"k{n:063d}",
                  created_at=created_at or days_ago(4000), revoked_at=revoked_at)


def usage(day, subject="ip:abc", count=1):
    return Usage(subject=subject, day=day, count=count)


def snapshot():
    """Every row of the four tables, as comparable tuples."""
    with app.app_context():
        def rows(model, *cols):
            return sorted(tuple(getattr(r, c) for c in cols)
                          for r in db.session.execute(db.select(model)).scalars())
        return {
            "usage": rows(Usage, "subject", "day", "count"),
            "email_tokens": rows(EmailToken, "token_hash"),
            "api_keys": rows(ApiKey, "key_hash"),
            "users": rows(User, "id", "email"),
        }


def purge(days=90, **kw):
    with app.app_context():
        return purge_old_data(days, now=NOW, **kw)


# --- each kind, just inside and just outside the limit ------------------------

def test_usage_rows_just_inside_kept_just_outside_deleted(client):
    add(usage(TODAY), usage(TODAY - timedelta(days=1)),
        usage(TODAY - timedelta(days=90)),       # exactly the limit: kept
        usage(TODAY - timedelta(days=91)),       # one day past: deleted
        usage(TODAY - timedelta(days=400), subject="u:7"))
    assert purge() == {"usage": 2, "email_tokens": 0, "api_keys": 0}
    assert [r[1] for r in snapshot()["usage"]] == sorted(
        [TODAY, TODAY - timedelta(days=1), TODAY - timedelta(days=90)])


@pytest.mark.parametrize("purpose", ["verify", "reset"])
def test_used_tokens_by_use_time(client, user_id, purpose):
    inside = token(user_id, purpose=purpose, used_at=days_ago(90) + SECOND,
                   expires_at=days_ago(89))
    outside = token(user_id, purpose=purpose, used_at=days_ago(90) - SECOND,
                    expires_at=days_ago(89))
    add(inside, outside)
    assert purge()["email_tokens"] == 1
    assert snapshot()["email_tokens"] == [(inside.token_hash,)]


@pytest.mark.parametrize("purpose", ["verify", "reset"])
def test_unused_expired_tokens_by_expiry(client, user_id, purpose):
    inside = token(user_id, purpose=purpose, expires_at=days_ago(90) + SECOND)
    outside = token(user_id, purpose=purpose, expires_at=days_ago(90) - SECOND)
    add(inside, outside)
    assert purge()["email_tokens"] == 1
    assert snapshot()["email_tokens"] == [(inside.token_hash,)]


def test_revoked_keys_by_revoke_time(client, user_id):
    inside = key(user_id, revoked_at=days_ago(90) + SECOND)
    outside = key(user_id, revoked_at=days_ago(90) - SECOND)
    add(inside, outside)
    assert purge()["api_keys"] == 1
    assert snapshot()["api_keys"] == [(inside.key_hash,)]


# --- live rows are never touched ----------------------------------------------

def test_live_tokens_untouched_however_old(client, user_id):
    live = token(user_id, expires_at=NOW + timedelta(hours=1))
    live.created_at = days_ago(5000)
    add(live)
    assert purge(days=1) == {"usage": 0, "email_tokens": 0, "api_keys": 0}
    assert snapshot()["email_tokens"] == [(live.token_hash,)]


def test_active_keys_untouched_however_old(client, user_id):
    active = key(user_id, created_at=days_ago(5000))
    active.last_used_at = days_ago(4000)
    add(active)
    assert purge(days=1)["api_keys"] == 0
    assert snapshot()["api_keys"] == [(active.key_hash,)]


def test_users_are_never_deleted(client, make_user):
    user = make_user(email="old@x.io")
    with app.app_context():
        db.session.get(User, user.id).created_at = days_ago(5000)
        db.session.commit()
    add(key(user.id, revoked_at=days_ago(500)),
        token(user.id, expires_at=days_ago(500)),
        usage(TODAY - timedelta(days=500), subject=f"u:{user.id}"))
    before = snapshot()["users"]
    assert purge() == {"usage": 1, "email_tokens": 1, "api_keys": 1}
    assert snapshot()["users"] == before


# --- the limit itself -----------------------------------------------------------

def _old_rows(user_id, age):
    add(usage(TODAY - timedelta(days=age)),
        token(user_id, expires_at=days_ago(age)),
        key(user_id, revoked_at=days_ago(age)))


@pytest.mark.parametrize("days", [0, -1])
def test_limit_zero_does_nothing(client, user_id, days):
    _old_rows(user_id, 10000)
    before = snapshot()
    assert purge(days=days) == {"usage": 0, "email_tokens": 0, "api_keys": 0}
    assert purge(days=days, dry_run=True) == {"usage": 0, "email_tokens": 0, "api_keys": 0}
    assert snapshot() == before


def test_changed_limit(client, user_id):
    _old_rows(user_id, 40)
    assert purge(days=60) == {"usage": 0, "email_tokens": 0, "api_keys": 0}
    assert purge(days=30) == {"usage": 1, "email_tokens": 1, "api_keys": 1}


def test_huge_limit_deletes_nothing(client, user_id):
    _old_rows(user_id, 5000)
    assert purge(days=10 ** 7) == {"usage": 0, "email_tokens": 0, "api_keys": 0}


def test_dry_run_counts_and_changes_nothing(client, user_id):
    _old_rows(user_id, 100)
    _old_rows(user_id, 200)
    add(usage(TODAY))
    before = snapshot()
    assert purge(dry_run=True) == {"usage": 2, "email_tokens": 2, "api_keys": 2}
    assert snapshot() == before


def test_two_cleanups_back_to_back(client, user_id):
    _old_rows(user_id, 100)
    add(usage(TODAY), key(user_id))
    assert purge() == {"usage": 1, "email_tokens": 1, "api_keys": 1}
    after_first = snapshot()
    assert purge() == {"usage": 0, "email_tokens": 0, "api_keys": 0}
    assert snapshot() == after_first


def test_default_now_is_the_current_time(client, user_id):
    with app.app_context():
        add(usage(date.today() - timedelta(days=400)), usage(metering.today()))
        assert purge_old_data(90)["usage"] == 1


# --- today's limit and the account page are unaffected -------------------------

def test_todays_counting_unchanged_after_cleanup(client, metered, tmp_path, builders):
    pdf = builders.pdf(tmp_path / "doc.pdf", pages=1)

    def merge():
        return client.post("/upload", data={"files[]": (open(pdf, "rb"), "doc.pdf")},
                           content_type="multipart/form-data")

    assert merge().status_code == 200
    with app.app_context():
        subject = db.session.execute(db.select(Usage.subject)).scalar_one()
    today = metering.today()
    add(*(usage(today - timedelta(days=n), subject=subject, count=9)
          for n in (91, 200, 1000)))
    with app.app_context():
        assert purge_old_data(90)["usage"] == 3
        assert Usage.get(subject, today) == 1
    response = merge()                       # the 2nd of 2: allowed, counted
    assert response.status_code == 200
    assert response.headers["X-Docist-Usage-Remaining"] == "0"
    assert merge().status_code == 429        # the wall is where it was


def test_account_page_same_after_cleanup(client, metered, make_user, login):
    user = make_user()
    login(client, user)
    today = metering.today()
    add(usage(today, subject=f"u:{user.id}", count=2),
        usage(today - timedelta(days=100), subject=f"u:{user.id}", count=3),
        key(user.id, revoked_at=days_ago(500)))
    live = key(user.id)
    live.label = "my live key"
    add(live)
    before = client.get("/account").get_data(as_text=True)
    with app.app_context():
        assert purge_old_data(90) == {"usage": 1, "email_tokens": 0, "api_keys": 1}
    after = client.get("/account").get_data(as_text=True)
    strip = lambda html: "\n".join(l for l in html.splitlines() if "csrf" not in l)
    assert strip(after) == strip(before)
    assert "my live key" in after


# --- the command ----------------------------------------------------------------

def _cli(*args):
    return app.test_cli_runner().invoke(args=["cleanup-data", *args])


def test_cli_dry_run_then_delete(client, user_id, monkeypatch):
    monkeypatch.setitem(app.config, "DATA_RETENTION_DAYS", 90)
    _old_rows(user_id, 10000)
    add(usage(date.today()))
    before = snapshot()
    result = _cli("--dry-run")
    assert result.exit_code == 0, result.output
    assert "would delete" in result.output
    assert "usage rows:     1" in result.output
    assert "email tokens:   1" in result.output
    assert "revoked keys:   1" in result.output
    assert snapshot() == before

    result = _cli()
    assert result.exit_code == 0, result.output
    assert "Older than 90 days, deleted:" in result.output
    assert "usage rows:     1" in result.output
    assert len(snapshot()["usage"]) == 1
    assert "usage rows:     0" in _cli().output


def test_cli_when_off(client, user_id, monkeypatch):
    monkeypatch.setitem(app.config, "DATA_RETENTION_DAYS", 0)
    _old_rows(user_id, 10000)
    before = snapshot()
    result = _cli()
    assert result.exit_code == 0
    assert "cleanup is off" in result.output
    assert snapshot() == before


# --- the automatic run -------------------------------------------------------------

def test_janitor_is_throttled(client, user_id, monkeypatch):
    monkeypatch.setitem(app.config, "DATA_RETENTION_DAYS", 90)
    janitor = RetentionJanitor(interval=3600)
    log = logging.getLogger("test")
    _old_rows(user_id, 1000)
    with app.app_context():
        assert janitor.maybe_purge(app.config, log, now=10_000) == {
            "usage": 1, "email_tokens": 1, "api_keys": 1}
        _old_rows(user_id, 1000)
        assert janitor.maybe_purge(app.config, log, now=10_000 + 3599) is None
        assert janitor.maybe_purge(app.config, log, now=10_000 + 3600)["usage"] == 1


class RecordingLogger:
    def __init__(self):
        self.errors = []

    def exception(self, msg, *args):
        self.errors.append(msg % args)

    def info(self, msg, *args):
        pass


def test_janitor_failure_is_logged_not_raised(client, monkeypatch):
    def boom(days):
        raise RuntimeError("database gone")
    monkeypatch.setattr(retention, "purge_old_data", boom)
    janitor = RetentionJanitor(interval=3600)
    log = RecordingLogger()
    assert janitor.maybe_purge(app.config, log, now=10_000) is None
    assert log.errors == ["data retention cleanup failed"]
    # Not retried on the very next request, only after the interval.
    assert janitor.maybe_purge(app.config, log, now=10_001) is None
    assert len(log.errors) == 1


def test_request_survives_a_failing_cleanup(client, monkeypatch):
    # The before-request hook runs the janitor outside tests; a broken cleanup
    # must still let the page load.
    calls = []

    def boom(days):
        calls.append(days)
        raise RuntimeError("database gone")
    monkeypatch.setattr(retention, "purge_old_data", boom)
    monkeypatch.setattr(flask_app_module._janitor, "_last_run", time.time())
    monkeypatch.setattr(flask_app_module._staging_janitor, "_last_run", time.time())
    monkeypatch.setattr(flask_app_module._retention_janitor, "_last_run", 0.0)
    monkeypatch.setitem(app.config, "TESTING", False)
    response = client.get("/privacy")
    assert response.status_code == 200
    assert calls == [app.config["DATA_RETENTION_DAYS"]]


# --- the setting -------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (None, 90), ("", 90), ("30", 30), (" 7 ", 7), ("0", 0),
    ("-5", 90), ("ninety", 90), ("1.5", 90),
])
def test_setting_parsing(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("DOCIST_DATA_RETENTION_DAYS", raising=False)
    else:
        monkeypatch.setenv("DOCIST_DATA_RETENTION_DAYS", raw)
    assert flask_app_module._env_days("DOCIST_DATA_RETENTION_DAYS", 90) == expected


def test_setting_default_is_90():
    import inspect
    source = inspect.getsource(flask_app_module)
    assert ("app.config['DATA_RETENTION_DAYS'] = "
            "_env_days('DOCIST_DATA_RETENTION_DAYS', 90)") in source


# --- the privacy page ----------------------------------------------------------------

def _records(body):
    import re
    return re.findall(r'<span data-retention="records">([^<]*)</span>', body)


@pytest.mark.parametrize("days, text", [(90, "90 days"), (30, "30 days"), (1, "1 day")])
def test_privacy_page_states_the_configured_limit(client, monkeypatch, days, text):
    monkeypatch.setitem(app.config, "DATA_RETENTION_DAYS", days)
    body = client.get("/privacy").get_data(as_text=True)
    assert _records(body) == [text, text]
    assert "not deleted" not in body
    assert "turned off" not in body


def test_privacy_page_when_cleanup_is_off(client, monkeypatch):
    monkeypatch.setitem(app.config, "DATA_RETENTION_DAYS", 0)
    body = client.get("/privacy").get_data(as_text=True)
    assert _records(body) == []
    assert "These daily counts are not deleted: this server has turned that cleanup off." in body
    assert "This server has turned off the cleanup of old records" in body


# --- the delete order ------------------------------------------------------------

def test_delete_order_covers_every_kind_once():
    # DELETE_ORDER is the one order every deleter of these tables uses.
    assert sorted(retention.DELETE_ORDER) == sorted(retention.KINDS)
    assert len(set(retention.DELETE_ORDER)) == len(retention.DELETE_ORDER)
    assert retention.DELETE_ORDER == ("api_keys", "email_tokens", "usage")


def test_privacy_page_default_is_90_days(client):
    body = client.get("/privacy").get_data(as_text=True)
    assert app.config["DATA_RETENTION_DAYS"] == 90
    assert _records(body) == ["90 days", "90 days"]


# --- the cleanup and account deletion never fight ------------------------------

def test_cleanup_and_account_deletion_delete_in_the_same_order(user_id):
    from utils import account_deletion
    with app.app_context():
        report = account_deletion.delete_account(db.session.get(User, user_id))
    assert tuple(report.rows)[:3] == retention.DELETE_ORDER
    # Then the connector's sign-in and file rows in their own order, then the rest.
    connector = tuple(t for t in retention.CONNECTOR_DELETE_ORDER if t != "oauth_clients")
    assert tuple(report.rows)[3:7] == connector
    assert tuple(report.rows)[7:] == ("billing_subscriptions", "users")
    assert set(retention.DELETE_ORDER) == set(retention.KINDS)


def _old_and_new_rows(uid):
    add(usage(TODAY - timedelta(days=200), subject=f"u:{uid}"),
        usage(TODAY, subject=f"u:{uid}"),
        token(uid, used_at=days_ago(200), expires_at=days_ago(199)),
        token(uid, used_at=None, expires_at=NOW + timedelta(hours=1)),
        key(uid, revoked_at=days_ago(200)),
        key(uid))


@pytest.mark.parametrize("cleanup_first", [True, False])
def test_cleanup_and_deletion_in_either_order(make_user, cleanup_first):
    from utils import account_deletion
    gone, kept = make_user("gone@x.io").id, make_user("kept@x.io").id
    _old_and_new_rows(gone)
    _old_and_new_rows(kept)
    with app.app_context():
        if cleanup_first:
            assert purge_old_data(90, now=NOW) == {"usage": 2, "email_tokens": 2, "api_keys": 2}
        account_deletion.delete_account(db.session.get(User, gone))
        after = purge_old_data(90, now=NOW)
        assert after == ({"usage": 0, "email_tokens": 0, "api_keys": 0} if cleanup_first
                         else {"usage": 1, "email_tokens": 1, "api_keys": 1})
    state = snapshot()
    assert [u[1] for u in state["users"]] == ["kept@x.io"]
    assert {s for s, _d, _c in state["usage"]} == {f"u:{kept}"}
    assert len(state["email_tokens"]) == 1 and len(state["api_keys"]) == 1
