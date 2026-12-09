"""Deleting an account: /account/delete and ``flask delete-user``.

Polar is never called: ``utils.billing.polar_client`` is replaced by a fake
like the one in test_billing.py, with a ``subscriptions.revoke`` that records
the id and can be told to fail. Outgoing mail is captured by patching
``utils.mailer.send``.
"""
import json
import types
from datetime import date, timedelta

import pytest
from polar.v2026_10.errors import AlreadyCanceledSubscription

import app as flask_app_module
from conftest import login
from models import (ApiKey, BillingSubscription, EmailToken, ProcessedWebhook,
                    Usage, User, db, utcnow)
from routes import auth as auth_routes
from test_billing import SECRET, T0, deliver, event
from utils import billing, mailer
from utils.identity import user_owner_tag

PASSWORD = 'pw-12345678'
SUB_ID = 'sub-live-0001'
STAGE_IDS = {'a': 'A' * 22, 'b': 'B' * 22}

app = flask_app_module.app


def _db(fn):
    with app.app_context():
        return fn()


class FakePolar:
    """The SDK client's shape as far as deletion uses it."""

    def __init__(self):
        self.revoked = []
        self.fail = None   # an exception instance to raise from revoke
        self.subscriptions = types.SimpleNamespace(revoke=self._revoke)

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _revoke(self, subscription_id):
        if self.fail is not None:
            raise self.fail
        self.revoked.append(subscription_id)
        return types.SimpleNamespace(id=subscription_id, status='canceled')


def _already_canceled():
    # The SDK's own 403 error; built without a response body.
    return AlreadyCanceledSubscription.__new__(AlreadyCanceledSubscription)


@pytest.fixture
def fake_polar(monkeypatch):
    fake = FakePolar()
    monkeypatch.setattr(billing, 'polar_client', fake)
    return fake


@pytest.fixture
def billing_on(client):
    keys = ('POLAR_SERVER', 'POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID', 'POLAR_WEBHOOK_SECRET')
    saved = {key: app.config.get(key) for key in keys}
    app.config.update(POLAR_SERVER='sandbox', POLAR_ACCESS_TOKEN='polar_oat_test',
                      POLAR_PRODUCT_ID='prod-monthly-0001', POLAR_WEBHOOK_SECRET=SECRET)
    try:
        yield client
    finally:
        app.config.update(saved)


@pytest.fixture
def billing_off(client):
    keys = ('POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID', 'POLAR_WEBHOOK_SECRET')
    saved = {key: app.config.get(key) for key in keys}
    app.config.update({key: '' for key in keys})
    try:
        yield client
    finally:
        app.config.update(saved)


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def fake_send(to, subject, text):
        sent.append((to, subject, text))
        return True

    monkeypatch.setattr(mailer, 'send', fake_send)
    return sent


# --------------------------------------------------------------------------
# A user with something in every place DATA.md lists
# --------------------------------------------------------------------------
def _stage_entry(client, stage_id, owner, subject):
    entry = client.staging_dir / stage_id
    entry.mkdir(parents=True)
    (entry / 'doc.pdf').write_bytes(b'%PDF-1.4\n')
    (entry / 'meta.json').write_text(json.dumps({
        'id': stage_id, 'owner': owner, 'subject': subject, 'key': 'k',
        'name': 'secret.pdf', 'type': 'pdf', 'bytes': 9, 'created': 0, 'holders': {},
    }))


def populate(client, user, tag, subscription_status=None):
    """Give ``user`` a key, tokens, usage, results, a staged file and,
    optionally, a subscription row. Returns the raw API key."""
    def _work():
        db_user = db.session.get(User, user.id)
        raw, _key = ApiKey.issue(db_user, f'key {tag}')
        EmailToken.issue(db_user, 'verify')
        EmailToken.issue(db_user, 'reset')
        Usage.increment(f'u:{user.id}', date.today())
        Usage.increment(f'u:{user.id}', date.today() - timedelta(days=1))
        if subscription_status:
            db.session.add(BillingSubscription(
                user_id=user.id, polar_subscription_id=f'{SUB_ID}-{tag}',
                status=subscription_status, current_period_end=utcnow() + timedelta(days=20),
                last_event_at=utcnow() - timedelta(days=10)))
        db.session.commit()
        return raw, user_owner_tag(user.id)

    raw, owner = _db(_work)
    (client.output_dir / f'{owner}{"0" * 32}_{tag}-merged.pdf').write_bytes(b'%PDF')
    _stage_entry(client, STAGE_IDS[tag], owner, f'u:{user.id}')
    return raw


def counts(user_id):
    """Rows tied to ``user_id`` in every table DATA.md names."""
    def _work():
        return {
            'users': db.session.query(User).filter_by(id=user_id).count(),
            'api_keys': db.session.query(ApiKey).filter_by(user_id=user_id).count(),
            'email_tokens': db.session.query(EmailToken).filter_by(user_id=user_id).count(),
            'usage': db.session.query(Usage).filter_by(subject=f'u:{user_id}').count(),
            'billing_subscriptions':
                db.session.query(BillingSubscription).filter_by(user_id=user_id).count(),
        }
    return _db(_work)


def files_of(client, user_id):
    owner = _db(lambda: user_owner_tag(user_id))
    results = [p.name for p in client.output_dir.iterdir() if p.name.startswith(owner)]
    staged = []
    for entry in client.staging_dir.iterdir():
        meta = entry / 'meta.json'
        if meta.is_file() and json.loads(meta.read_text())['owner'] == owner:
            staged.append(entry.name)
    return results, staged


def _delete(client, password=PASSWORD):
    return client.post('/account/delete', data={'password': password})


@pytest.fixture
def victim(client, make_user, login):
    user = make_user(email='gone@x.io')
    login(client, user)
    return user


# --------------------------------------------------------------------------
# The form
# --------------------------------------------------------------------------
class TestForm:
    def test_account_page_has_the_section(self, client, victim):
        html = client.get('/account').get_data(as_text=True)
        assert 'Delete my account' in html
        assert 'action="/account/delete"' in html
        assert 'name="password"' in html

    def test_live_subscription_is_mentioned(self, billing_on, make_user, login):
        user = make_user()
        populate(billing_on, user, 'a', subscription_status='active')
        login(billing_on, user)
        html = billing_on.get('/account').get_data(as_text=True)
        assert 'Your subscription is cancelled at once' in html

    def test_signed_out_is_sent_to_login(self, client, make_user):
        user = make_user()
        response = _delete(client)
        assert response.status_code == 302 and '/login' in response.headers['Location']
        assert counts(user.id)['users'] == 1

    def test_needs_csrf(self, csrf_on, victim):
        response = _delete(csrf_on)
        assert response.status_code == 400
        assert counts(victim.id)['users'] == 1


class TestWrongPassword:
    def test_wrong_password_deletes_nothing(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        response = _delete(billing_on, password='not-my-password')
        assert response.status_code == 302 and response.headers['Location'] == '/account'
        assert counts(victim.id) == before
        assert fake_polar.revoked == [] and outbox == []
        page = billing_on.get('/account').get_data(as_text=True)
        assert 'That password is wrong' in page

    def test_wrong_passwords_hit_the_login_throttle(self, client, victim):
        app.config['AUTH_THROTTLE_FORCE'] = True
        auth_routes.reset_throttles()
        try:
            for _ in range(5):
                assert _delete(client, password='nope-nope-nope').status_code == 302
            response = _delete(client)   # even the right password, once over
            assert response.status_code == 429
            assert counts(victim.id)['users'] == 1
            # The same per-email window as sign-in.
            signin = client.post('/login', data={'email': 'gone@x.io', 'password': PASSWORD})
            assert signin.status_code == 429
        finally:
            app.config.pop('AUTH_THROTTLE_FORCE', None)
            auth_routes.reset_throttles()


# --------------------------------------------------------------------------
# Deleting
# --------------------------------------------------------------------------
class TestDelete:
    def test_no_subscription(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a')
        response = _delete(billing_on)
        assert response.status_code == 302 and response.headers['Location'] == '/'
        assert fake_polar.revoked == []
        assert set(counts(victim.id).values()) == {0}
        home = billing_on.get('/').get_data(as_text=True)
        assert 'Your account and its data have been deleted.' in home
        assert 'subscription was cancelled' not in home
        assert len(outbox) == 1

    def test_confirmation_shows_on_the_landing_page_too(self, billing_on, fake_polar,
                                                       victim, outbox, monkeypatch):
        # With DOCIST_LANDING on, / is the landing page; it shows the flash.
        monkeypatch.setitem(app.config, 'LANDING_PAGE', True)
        populate(billing_on, victim, 'a')
        assert _delete(billing_on).headers['Location'] == '/'
        home = billing_on.get('/').get_data(as_text=True)
        assert 'landing.css' in home
        assert 'Your account and its data have been deleted.' in home
        to, subject, text = outbox[0]
        assert to == 'gone@x.io' and 'deleted' in subject
        assert 'has been deleted' in text and 'subscription' not in text

    def test_active_subscription_is_revoked_then_deleted(self, billing_on, fake_polar,
                                                         victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        response = _delete(billing_on)
        assert response.headers['Location'] == '/'
        assert fake_polar.revoked == [f'{SUB_ID}-a']
        assert set(counts(victim.id).values()) == {0}
        home = billing_on.get('/').get_data(as_text=True)
        assert 'Your subscription was cancelled.' in home
        assert 'cancelled with immediate effect' in outbox[0][2]

    @pytest.mark.parametrize('status', ['past_due', 'trialing', 'unpaid'])
    def test_other_live_statuses_are_revoked(self, billing_on, fake_polar, victim, outbox,
                                             status):
        populate(billing_on, victim, 'a', subscription_status=status)
        _delete(billing_on)
        assert fake_polar.revoked == [f'{SUB_ID}-a']
        assert counts(victim.id)['users'] == 0

    def test_already_revoked_at_polar_counts_as_cancelled(self, billing_on, fake_polar,
                                                          victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        fake_polar.fail = _already_canceled()
        _delete(billing_on)
        assert counts(victim.id)['users'] == 0
        assert 'already been cancelled' in outbox[0][2]

    def test_ended_subscription_needs_no_polar(self, billing_off, fake_polar, victim, outbox):
        populate(billing_off, victim, 'a', subscription_status='revoked')
        _delete(billing_off)
        assert fake_polar.revoked == []
        assert set(counts(victim.id).values()) == {0}

    @pytest.mark.parametrize('failure', [RuntimeError('network down'), TimeoutError()])
    def test_polar_failure_leaves_everything(self, billing_on, fake_polar, victim, outbox,
                                             failure):
        populate(billing_on, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        files_before = files_of(billing_on, victim.id)
        fake_polar.fail = failure
        response = _delete(billing_on)
        assert response.headers['Location'] == '/account'
        assert counts(victim.id) == before
        assert files_of(billing_on, victim.id) == files_before
        assert _db(lambda: db.session.get(BillingSubscription, victim.id).status) == 'active'
        assert outbox == []
        page = billing_on.get('/account')   # still signed in
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert "couldn&#39;t be cancelled" in html and 'nothing was deleted' in html
        assert 'Manage billing' in html

    def test_billing_off_with_live_subscription_refuses(self, billing_off, fake_polar,
                                                        victim, outbox):
        populate(billing_off, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        _delete(billing_off)
        assert fake_polar.revoked == []
        assert counts(victim.id) == before
        assert outbox == []

    def test_send_failure_keeps_the_deletion(self, client, victim, monkeypatch):
        monkeypatch.setattr(mailer, 'send', lambda *a: False)
        response = _delete(client)
        assert response.headers['Location'] == '/'
        assert counts(victim.id)['users'] == 0

    def test_everything_goes_and_others_stay(self, billing_on, fake_polar, make_user,
                                             login, outbox):
        gone = make_user(email='gone@x.io')
        kept = make_user(email='kept@x.io')
        populate(billing_on, gone, 'a', subscription_status='active')
        populate(billing_on, kept, 'b', subscription_status='active')
        kept_before = counts(kept.id)
        kept_files = files_of(billing_on, kept.id)
        assert all(kept_files) and all(files_of(billing_on, gone.id))
        login(billing_on, gone)

        _delete(billing_on)

        assert set(counts(gone.id).values()) == {0}
        assert files_of(billing_on, gone.id) == ([], [])
        assert counts(kept.id) == kept_before
        assert files_of(billing_on, kept.id) == kept_files
        assert fake_polar.revoked == [f'{SUB_ID}-a']
        # The webhook dedupe table is not per user and is left alone.
        assert _db(lambda: ProcessedWebhook.query.count()) == 0

    def test_old_session_cookie_stops_working(self, client, victim):
        other_browser = app.test_client()
        login(other_browser, victim)
        assert other_browser.get('/account').status_code == 200
        _delete(client)
        for browser in (client, other_browser):
            response = browser.get('/account')
            assert response.status_code == 302 and '/login' in response.headers['Location']

    def test_api_key_is_refused(self, client, victim):
        raw = populate(client, victim, 'a')
        auth = {'Authorization': f'Bearer {raw}'}
        assert client.get('/api/v1/formats', headers=auth).status_code == 200
        _delete(client)
        response = client.get('/api/v1/formats', headers=auth)
        assert response.status_code == 401
        assert response.get_json() == {'error': 'Invalid or revoked API key.'}

    def test_late_webhook_is_acknowledged_and_recreates_nothing(self, billing_on, fake_polar,
                                                                victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        _delete(billing_on)
        for kind, status in (('canceled', 'canceled'), ('revoked', 'canceled')):
            response = deliver(billing_on, event(kind, victim.id, T0, status=status,
                                                 sub_id=f'{SUB_ID}-a'))
            assert response.status_code == 202
            assert response.get_json() == {'status': 'ignored'}
        assert set(counts(victim.id).values()) == {0}
        assert _db(lambda: BillingSubscription.query.count()) == 0

    def test_same_address_can_sign_up_again(self, client, victim, outbox):
        old_id, old_epoch = victim.id, victim.session_epoch
        _delete(client)
        response = client.post('/signup', data={
            'email': 'gone@x.io', 'password': 'another-pass-1', 'confirm': 'another-pass-1'})
        assert response.status_code == 302 and response.headers['Location'] == '/account'
        new = _db(lambda: db.session.execute(
            db.select(User).where(User.email == 'gone@x.io')).scalar_one())
        assert new.id != old_id and not new.is_verified and new.plan == 'free'
        assert client.get('/account').status_code == 200
        # A cookie from the deleted account never opens the new one.
        stale = app.test_client()
        login(stale, types.SimpleNamespace(id=old_id, session_epoch=old_epoch))
        assert stale.get('/account').status_code == 302


# --------------------------------------------------------------------------
# flask delete-user
# --------------------------------------------------------------------------
class TestCli:
    def _run(self, *args):
        return app.test_cli_runner().invoke(args=['delete-user', *args])

    def test_deletes_and_reports(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        result = self._run('GONE@x.io', '--yes')
        assert result.exit_code == 0, result.output
        assert f'Revoked Polar subscription {SUB_ID}-a.' in result.output
        assert 'users 1' in result.output and 'api_keys 1' in result.output
        assert 'Removed 1 result file(s) and 1 staged' in result.output
        assert 'goodbye email sent' in result.output
        assert fake_polar.revoked == [f'{SUB_ID}-a']
        assert set(counts(victim.id).values()) == {0}
        assert files_of(billing_on, victim.id) == ([], [])
        assert len(outbox) == 1

    def test_refuses_when_polar_fails(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        fake_polar.fail = RuntimeError('network down')
        result = self._run('gone@x.io', '--yes')
        assert result.exit_code != 0
        assert 'Not deleted' in result.output and f'{SUB_ID}-a' in result.output
        assert counts(victim.id) == before
        assert outbox == []

    def test_refuses_when_billing_is_off(self, billing_off, fake_polar, victim, outbox):
        populate(billing_off, victim, 'a', subscription_status='active')
        result = self._run('gone@x.io', '--yes')
        assert result.exit_code != 0 and 'switched off' in result.output
        assert counts(victim.id)['users'] == 1

    def test_skip_billing_deletes_without_polar(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        fake_polar.fail = RuntimeError('network down')
        result = self._run('gone@x.io', '--yes', '--skip-billing')
        assert result.exit_code == 0, result.output
        assert 'was NOT cancelled' in result.output
        assert fake_polar.revoked == []
        assert set(counts(victim.id).values()) == {0}
        assert 'subscription' not in outbox[0][2]

    def test_asks_first(self, client, victim, outbox):
        result = app.test_cli_runner().invoke(args=['delete-user', 'gone@x.io'], input='n\n')
        assert result.exit_code != 0
        assert counts(victim.id)['users'] == 1
        result = app.test_cli_runner().invoke(args=['delete-user', 'gone@x.io'], input='y\n')
        assert result.exit_code == 0, result.output
        assert counts(victim.id)['users'] == 0

    def test_unknown_email(self, client):
        result = self._run('nobody@x.io', '--yes')
        assert result.exit_code != 0 and 'No user' in result.output


# --------------------------------------------------------------------------
# Which stored subscriptions still need cancelling
# --------------------------------------------------------------------------
@pytest.mark.parametrize('status, end_in_days, ended', [
    ('active', 20, False),
    ('trialing', 20, False),
    ('past_due', 20, False),
    ('unpaid', 20, False),
    ('incomplete', 20, False),
    ('canceled', 5, False),     # Polar may still run it to the period's end
    ('canceled', -1, True),
    ('revoked', 20, True),
    ('incomplete_expired', 20, True),
])
def test_is_ended(status, end_in_days, ended):
    row = BillingSubscription(polar_subscription_id='sub', status=status,
                              current_period_end=utcnow() + timedelta(days=end_in_days))
    assert billing.is_ended(row) is ended


def test_no_row_or_empty_row_is_ended():
    assert billing.is_ended(None)
    assert billing.is_ended(BillingSubscription(status=None, polar_subscription_id=None))


def test_privacy_page_explains_deletion(client):
    html = client.get('/privacy').get_data(as_text=True)
    assert 'There is no delete button yet' not in html
    assert 'href="/account#delete"' in html
    assert 'Delete my account' in html
    assert 'cancelled first, immediately' in html
