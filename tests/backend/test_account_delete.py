"""Deleting an account: /account/delete and ``flask delete-user``.

Polar is never called: billing_helpers' fake client stands in for the SDK and
records every call (``fake_polar.script`` makes a call fail). Outgoing mail
is captured by patching ``utils.mailer.send``. The lock deletion shares with
the webhook is shown here through a seam (the order of lock, Polar calls and
commit); test_account_delete_postgres.py shows it on a real Postgres.
"""
import json
import re
import types
from datetime import date, timedelta

import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import OperationalError

import app as flask_app_module
from billing_helpers import (AlreadyCanceled, NotFound, billing_off,  # noqa: F401
                             billing_on, fake_polar)
from conftest import login
from test_connector_data import connect_app, connector_counts, put_file
from models import (ApiKey, BillingSubscription, ConnectorFile, EmailToken, ProcessedWebhook,
                    Usage, User, db, utcnow)
from routes import auth as auth_routes
from test_billing_webhook import _event, _post
from utils import account_deletion, billing, mailer
from utils.identity import user_owner_tag

PASSWORD = 'pw-12345678'
SUB_ID = 'sub-live-0001'
STAGE_IDS = {'a': 'A' * 22, 'b': 'B' * 22}

app = flask_app_module.app


def _db(fn):
    with app.app_context():
        return fn()


class Outbox(list):
    def __init__(self):
        super().__init__()
        self.kinds = []


@pytest.fixture
def outbox(monkeypatch):
    sent = Outbox()

    def fake_send(to, subject, body, kind=None):
        sent.append((to, subject, body))
        sent.kinds.append(kind)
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


def populate(client, user, tag, subscription_status=None, **subscription):
    """Give ``user`` a key, tokens, usage, a connected app (grant, codes and
    tokens), a result, a staged file, an upload and a result on /files and,
    optionally, a subscription row. Returns the raw API key."""
    def _work():
        db_user = db.session.get(User, user.id)
        raw, _key = ApiKey.issue(db_user, f'key {tag}')
        EmailToken.issue(db_user, 'verify')
        EmailToken.issue(db_user, 'reset')
        Usage.increment(f'u:{user.id}', date.today())
        Usage.increment(f'u:{user.id}', date.today() - timedelta(days=1))
        if subscription_status:
            fields = dict(current_period_end=utcnow() + timedelta(days=20),
                          last_event_at=utcnow() - timedelta(days=10))
            fields.update(subscription)
            db.session.add(BillingSubscription(
                user_id=user.id, polar_subscription_id=f'{SUB_ID}-{tag}',
                status=subscription_status, **fields))
        db.session.commit()
        return raw, user_owner_tag(user.id)

    raw, owner = _db(_work)
    connect_app(user.id, tag)
    put_file(client.files_dir, user.id, f'{tag}-scan.pdf')
    put_file(client.files_dir, user.id, f'{tag}-scan-merged.pdf', kind='result')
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
            'connector_files':
                db.session.query(ConnectorFile).filter_by(user_id=user_id).count(),
        }
    return {**_db(_work), **connector_counts(user_id)}


def files_of(client, user_id):
    """``(results, staged entries, /files files)`` of ``user_id`` on disk."""
    owner = _db(lambda: user_owner_tag(user_id))
    stored_ids = _db(lambda: [row.id for row in ConnectorFile.query.filter_by(user_id=user_id)])
    results = sorted(p.name for p in client.output_dir.iterdir() if p.name.startswith(owner))
    staged = []
    for entry in sorted(client.staging_dir.iterdir()):
        meta = entry / 'meta.json'
        if meta.is_file() and json.loads(meta.read_text())['owner'] == owner:
            staged.append(entry.name)
    stored = sorted(file_id for file_id in stored_ids if (client.files_dir / file_id).is_file())
    return results, staged, stored


def _delete(client, password=PASSWORD):
    return client.post('/account/delete', data={'password': password})


def _flashes(client):
    with client.session_transaction() as sess:
        return [message for _category, message in sess.get('_flashes', [])]


@pytest.fixture
def victim(client, make_user):
    user = make_user(email='gone@x.io')
    login(client, user)
    return user


# --------------------------------------------------------------------------
# The form
# --------------------------------------------------------------------------
class TestForm:
    def test_account_page_has_the_section(self, client, victim):
        html = client.get('/account').get_data(as_text=True)
        assert 'id="delete"' in html and 'Delete my account' in html
        assert 'action="/account/delete"' in html
        assert 'name="password"' in html and 'btn-danger' in html
        assert 'Your subscription is cancelled at once' not in html

    def test_live_subscription_is_mentioned(self, billing_on, make_user):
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
        assert fake_polar.calls == [] and outbox == []
        page = billing_on.get('/account').get_data(as_text=True)
        assert 'That password is wrong' in page

    def test_every_attempt_hits_the_login_throttle(self, client, victim):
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
        # Nothing to revoke; the customer delete runs (Polar answers 204 or 404).
        assert fake_polar.calls == [
            ('delete_customer', (str(victim.id),), {'anonymize': True})]
        assert set(counts(victim.id).values()) == {0}
        home = billing_on.get('/').get_data(as_text=True)
        assert 'Your account and its data have been deleted.' in home
        assert 'subscription was cancelled' not in home
        to, subject, body = outbox[0]
        assert len(outbox) == 1 and to == 'gone@x.io' and 'deleted' in subject
        assert 'has been deleted' in body and 'subscription' not in body

    def test_confirmation_shows_on_the_landing_page_when_it_is_on(
            self, billing_on, fake_polar, victim, outbox, monkeypatch):
        monkeypatch.setitem(app.config, 'LANDING_PAGE', True)
        populate(billing_on, victim, 'a')
        response = _delete(billing_on)
        assert response.status_code == 302 and response.headers['Location'] == '/'
        home = billing_on.get('/').get_data(as_text=True)
        flash = home.index('Your account and its data have been deleted.')
        assert home.index('class="landing-flash"') < flash < home.index('class="landing-hero"')

    def test_active_subscription_is_revoked_then_the_customer_deleted(
            self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        response = _delete(billing_on)
        assert response.headers['Location'] == '/'
        assert fake_polar.calls == [
            ('revoke', (f'{SUB_ID}-a',), {}),
            ('delete_customer', (str(victim.id),), {'anonymize': True})]
        assert set(counts(victim.id).values()) == {0}
        home = billing_on.get('/').get_data(as_text=True)
        assert 'Your subscription was cancelled.' in home
        assert 'cancelled with immediate effect' in outbox[0][2]

    @pytest.mark.parametrize('status', ['trialing', 'past_due', 'unpaid'])
    def test_other_live_statuses_are_revoked(self, billing_on, fake_polar, victim, outbox,
                                             status):
        populate(billing_on, victim, 'a', subscription_status=status)
        _delete(billing_on)
        assert fake_polar.names() == ['revoke', 'delete_customer']
        assert counts(victim.id)['users'] == 0

    def test_canceled_with_no_end_date_is_revoked(self, billing_on, fake_polar, victim,
                                                  outbox):
        # Polar may still run it to a period end the row doesn't know.
        populate(billing_on, victim, 'a', subscription_status='canceled',
                 current_period_end=None, ends_at=None)
        _delete(billing_on)
        assert fake_polar.names() == ['revoke', 'delete_customer']
        assert counts(victim.id)['users'] == 0

    def test_canceled_running_to_its_end_is_revoked(self, billing_on, fake_polar, victim,
                                                    outbox):
        populate(billing_on, victim, 'a', subscription_status='canceled',
                 ends_at=utcnow() + timedelta(days=5))
        _delete(billing_on)
        assert fake_polar.names() == ['revoke', 'delete_customer']

    @pytest.mark.parametrize('status, fields', [
        ('revoked', {}),
        ('incomplete_expired', {}),
        ('canceled', {'ends_at': utcnow() - timedelta(days=1)}),
    ])
    def test_ended_subscription_needs_no_revoke(self, billing_on, fake_polar, victim, outbox,
                                                status, fields):
        populate(billing_on, victim, 'a', subscription_status=status, **fields)
        _delete(billing_on)
        assert fake_polar.names() == ['delete_customer']
        assert set(counts(victim.id).values()) == {0}
        assert 'subscription' not in outbox[0][2]

    def test_already_revoked_at_polar_counts_as_cancelled(self, billing_on, fake_polar,
                                                          victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        fake_polar.script['revoke'] = [AlreadyCanceled()]
        _delete(billing_on)
        assert counts(victim.id)['users'] == 0
        assert 'already been cancelled' in outbox[0][2]

    def test_no_such_customer_at_polar_passes(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a')
        fake_polar.script['delete_customer'] = [NotFound()]
        assert _delete(billing_on).headers['Location'] == '/'
        assert set(counts(victim.id).values()) == {0}

    @pytest.mark.parametrize('failure', [RuntimeError('network down'), TimeoutError(),
                                         NotFound()])
    def test_revoke_failure_leaves_everything(self, billing_on, fake_polar, victim, outbox,
                                              failure):
        # A 404 refuses too: a token for another organisation gets 404s
        # while the real subscription keeps charging.
        populate(billing_on, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        files_before = files_of(billing_on, victim.id)
        fake_polar.script['revoke'] = [failure]
        response = _delete(billing_on)
        assert response.headers['Location'] == '/account'
        assert fake_polar.names() == ['revoke']
        assert counts(victim.id) == before
        assert files_of(billing_on, victim.id) == files_before
        assert _db(lambda: db.session.get(BillingSubscription, victim.id).status) == 'active'
        assert outbox == []
        page = billing_on.get('/account')   # still signed in
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert "couldn&#39;t be cancelled just now, so nothing was deleted" in html

    def test_customer_delete_refused_leaves_everything(self, billing_on, fake_polar, victim,
                                                       outbox):
        populate(billing_on, victim, 'a')
        before = counts(victim.id)
        files_before = files_of(billing_on, victim.id)
        fake_polar.script['delete_customer'] = [RuntimeError('500')]
        assert _delete(billing_on).headers['Location'] == '/account'
        assert counts(victim.id) == before
        assert files_of(billing_on, victim.id) == files_before
        assert outbox == []
        assert billing_on.get('/account').status_code == 200

    def test_customer_refused_after_the_revoke_says_it_was_cancelled(
            self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        fake_polar.script['delete_customer'] = [RuntimeError('500')]
        _delete(billing_on)
        assert counts(victim.id) == before
        message = _flashes(billing_on)[0]
        assert message.startswith("Your subscription was cancelled, so you won't be charged")
        assert 'account was not deleted' in message and 'nothing' not in message.lower()

    def test_database_failure_after_the_revoke_says_it_was_cancelled(
            self, billing_on, fake_polar, victim, outbox, monkeypatch):
        populate(billing_on, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        files_before = files_of(billing_on, victim.id)

        def broken(user_id):
            raise OperationalError('DELETE', {}, Exception('database is gone'))

        working = account_deletion._delete_rows
        monkeypatch.setattr(account_deletion, '_delete_rows', broken)
        assert _delete(billing_on).headers['Location'] == '/account'
        assert counts(victim.id) == before
        assert files_of(billing_on, victim.id) == files_before
        assert outbox == []
        message = _flashes(billing_on)[0]
        assert "Your subscription was cancelled, so you won't be charged again" in message
        assert 'account was not deleted' in message
        assert 'Nothing was removed' not in message

        # A retry: Polar says already canceled and no such customer.
        monkeypatch.setattr(account_deletion, '_delete_rows', working)
        fake_polar.script.update(revoke=[AlreadyCanceled()], delete_customer=[NotFound()])
        assert _delete(billing_on).headers['Location'] == '/'
        assert set(counts(victim.id).values()) == {0}

    def test_database_failure_without_billing_says_nothing_was_removed(
            self, client, victim, outbox, monkeypatch):
        monkeypatch.setattr(account_deletion, '_delete_rows', lambda user_id: 1 / 0)
        _delete(client)
        assert counts(victim.id)['users'] == 1
        assert _flashes(client)[0].startswith(
            "Your account couldn't be deleted just now. Nothing was removed")

    @pytest.mark.parametrize('status, fields', [
        ('active', {}),
        ('revoked', {}),
        ('canceled', {'ends_at': utcnow() - timedelta(days=1)}),
    ])
    def test_billing_off_with_any_subscription_row_refuses(
            self, billing_off, fake_polar, victim, outbox, status, fields):
        # The Polar customer can't be removed while billing is off.
        populate(billing_off, victim, 'a', subscription_status=status, **fields)
        before = counts(victim.id)
        assert _delete(billing_off).headers['Location'] == '/account'
        assert fake_polar.calls == []
        assert counts(victim.id) == before
        assert outbox == []

    def test_billing_off_without_a_row_deletes(self, billing_off, fake_polar, victim, outbox):
        populate(billing_off, victim, 'a')
        assert _delete(billing_off).headers['Location'] == '/'
        assert fake_polar.calls == []
        assert set(counts(victim.id).values()) == {0}

    def test_send_failure_keeps_the_deletion(self, client, victim, monkeypatch):
        monkeypatch.setattr(mailer, 'send', lambda *a, **k: False)
        response = _delete(client)
        assert response.headers['Location'] == '/'
        assert counts(victim.id)['users'] == 0

    def test_failed_goodbye_logs_no_address(self, client, victim, monkeypatch, caplog):
        # The privacy page says the deletion is logged by account number
        # only; a goodbye email that fails must not put the address back.
        import smtplib
        address = _db(lambda: db.session.get(User, victim.id).email)

        def refuse(*a, **k):
            raise smtplib.SMTPRecipientsRefused({address: (550, f'<{address}> no such user'.encode())})

        monkeypatch.setattr(mailer.smtplib, 'SMTP', refuse)
        monkeypatch.setenv('DOCIST_EMAIL_BACKEND', 'smtp')
        monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example')
        monkeypatch.setenv('DOCIST_SMTP_HOST', 'smtp.example')
        with caplog.at_level('DEBUG'):
            assert _delete(client).headers['Location'] == '/'
        assert counts(victim.id)['users'] == 0
        assert address not in caplog.text
        assert 'Email not sent (goodbye, smtp backend): SMTPRecipientsRefused' in caplog.text

    def test_goodbye_email_names_the_contact_address(self, client, victim, outbox,
                                                     monkeypatch):
        monkeypatch.setitem(app.config, 'CONTACT_EMAIL', 'support@docist.example')
        _delete(client)
        body = outbox[0][2]
        assert outbox.kinds == ['goodbye']
        assert 'write to support@docist.example' in body
        assert 'operator of this Docist server' not in body

    def test_everything_goes_and_others_stay(self, billing_on, fake_polar, make_user,
                                             outbox):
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
        assert files_of(billing_on, gone.id) == ([], [], [])
        assert sorted(p.name for p in billing_on.files_dir.iterdir()) == kept_files[2]
        assert counts(kept.id) == kept_before
        assert files_of(billing_on, kept.id) == kept_files
        assert fake_polar.calls == [
            ('revoke', (f'{SUB_ID}-a',), {}),
            ('delete_customer', (str(gone.id),), {'anonymize': True})]
        # The webhook dedupe table is not per user and is left alone.
        assert _db(lambda: ProcessedWebhook.query.count()) == 0

    def test_ip_usage_rows_stay(self, client, victim, outbox):
        _db(lambda: (Usage.increment('ip:0123456789abcdef', date.today()),
                     db.session.commit()))
        _delete(client)
        assert _db(lambda: Usage.query.filter_by(subject='ip:0123456789abcdef').count()) == 1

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

    def test_a_deletion_that_lost_the_race_finds_the_account_gone(self, client, victim,
                                                                  outbox, monkeypatch):
        # Another request deleted the user while this one waited for the lock.
        monkeypatch.setattr(billing, 'lock_user', lambda user_id: None)
        response = _delete(client)
        assert response.headers['Location'] == '/'
        assert outbox == []
        assert client.get('/account').status_code == 302


class TestWebhooksAfterDeletion:
    def test_late_events_are_ignored_and_recreate_nothing(self, billing_on, fake_polar,
                                                          victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        _delete(billing_on)
        for kind, status in (('subscription.canceled', 'canceled'),
                             ('subscription.revoked', 'revoked')):
            response = _post(billing_on, _event(kind, sub=f'{SUB_ID}-a', status=status,
                                                external_id=str(victim.id)))
            assert response.status_code == 202
            assert response.get_json() == {'status': 'ignored'}
        assert set(counts(victim.id).values()) == {0}
        assert _db(lambda: BillingSubscription.query.count()) == 0

    def test_a_checkout_completed_after_deletion_is_revoked(self, billing_on, fake_polar,
                                                            victim, outbox):
        # A checkout open when the account was deleted completes afterwards.
        _delete(billing_on)
        fake_polar.calls.clear()
        response = _post(billing_on, _event('subscription.created', sub='sub_late',
                                            status='active', external_id=str(victim.id)))
        assert response.status_code == 202
        assert fake_polar.calls == [('revoke', ('sub_late',), {})]
        assert _db(lambda: db.session.get(User, victim.id)) is None
        assert _db(lambda: BillingSubscription.query.count()) == 0


class TestTheLock:
    """Step 0 through a seam: the user's lock is taken before any call to
    Polar, and the transaction holding it ends only with the commit that
    deletes the rows (or the rollback of a refusal). The webhook takes the
    same lock first (test_billing_webhook.py); the two meeting on a real
    database is test_account_delete_postgres.py."""

    @pytest.fixture
    def trace(self, monkeypatch, fake_polar):
        steps = []
        real_lock = billing.lock_user

        def lock(user_id):
            steps.append('lock')
            return real_lock(user_id)

        monkeypatch.setattr(billing, 'lock_user', lock)
        real_delete_rows = account_deletion._delete_rows

        def delete_rows(user_id):
            steps.append('rows')
            return real_delete_rows(user_id)

        monkeypatch.setattr(account_deletion, '_delete_rows', delete_rows)
        real_record = fake_polar._record

        def record(name, *args, **kwargs):
            steps.append(name)
            return real_record(name, *args, **kwargs)

        monkeypatch.setattr(fake_polar, '_record', record)

        def on_commit(_session):
            steps.append('commit')

        def on_rollback(_session):
            steps.append('rollback')

        event.listen(db.session, 'after_commit', on_commit)
        event.listen(db.session, 'after_rollback', on_rollback)
        try:
            yield steps
        finally:
            event.remove(db.session, 'after_commit', on_commit)
            event.remove(db.session, 'after_rollback', on_rollback)

    def test_lock_first_and_held_to_the_one_commit(self, billing_on, victim, outbox, trace):
        populate(billing_on, victim, 'a', subscription_status='active')
        trace.clear()
        _delete(billing_on)
        start = trace.index('lock')
        assert trace[start:start + 5] == ['lock', 'revoke', 'delete_customer', 'rows',
                                          'commit']
        assert counts(victim.id)['users'] == 0

    def test_a_refusal_rolls_back_and_frees_the_lock(self, billing_on, fake_polar, victim,
                                                     outbox, trace):
        populate(billing_on, victim, 'a', subscription_status='active')
        fake_polar.script['revoke'] = [RuntimeError('down')]
        trace.clear()
        _delete(billing_on)
        start = trace.index('lock')
        assert trace[start:start + 3] == ['lock', 'revoke', 'rollback']
        assert 'commit' not in trace[start:start + 3]

    def test_skip_billing_still_takes_the_lock(self, billing_on, victim, outbox, trace):
        populate(billing_on, victim, 'a', subscription_status='active')
        trace.clear()
        with app.app_context():
            account_deletion.delete_account(db.session.get(User, victim.id),
                                            skip_billing=True)
        assert trace == ['lock', 'rows', 'commit']


class TestSignUpAgain:
    def test_same_address_signs_up_as_a_new_account(self, client, victim, outbox):
        old_id, old_epoch = victim.id, victim.session_epoch
        _delete(client)
        response = client.post('/signup', data={
            'email': 'gone@x.io', 'password': 'another-pass-1', 'confirm': 'another-pass-1'})
        assert response.status_code == 302 and response.headers['Location'] == '/account'
        new = _db(lambda: db.session.execute(
            select(User).where(User.email == 'gone@x.io')).scalar_one())
        assert new.id > old_id and not new.is_verified and new.plan == 'free'
        assert client.get('/account').status_code == 200
        # A cookie from the deleted account never opens the new one.
        stale = app.test_client()
        login(stale, types.SimpleNamespace(id=old_id, session_epoch=old_epoch))
        assert stale.get('/account').status_code == 302

    def test_the_highest_id_is_not_reused(self, client, make_user, outbox):
        first = make_user(email='first@x.io')
        last = make_user(email='last@x.io')
        login(client, last)
        _delete(client)
        assert make_user(email='next@x.io').id > last.id > first.id

    def test_a_new_checkout_binds_the_new_account_only(self, billing_on, fake_polar,
                                                       victim, outbox):
        old_id = victim.id
        populate(billing_on, victim, 'a', subscription_status='active')
        _delete(billing_on)
        billing_on.post('/signup', data={
            'email': 'gone@x.io', 'password': 'another-pass-1', 'confirm': 'another-pass-1'})
        new_id = _db(lambda: db.session.execute(
            select(User.id).where(User.email == 'gone@x.io')).scalar_one())

        def _verify():
            db.session.get(User, new_id).verified_at = utcnow()
            db.session.commit()
        _db(_verify)
        fake_polar.calls.clear()

        response = billing_on.post('/billing/checkout')
        assert response.status_code == 303
        # Polar no longer has a customer under the old id; a new one is made
        # under the new id, and the checkout is that customer's.
        assert fake_polar.names() == ['get_customer', 'create_customer', 'checkout']
        assert fake_polar.calls[0][1] == (str(new_id),)
        assert fake_polar.calls[1][2]['external_id'] == str(new_id)
        assert fake_polar.calls[2][2]['customer_id'] == f'cus_{new_id}'

        paid = _post(billing_on, _event('subscription.active', sub='sub_new',
                                        external_id=str(new_id)))
        assert paid.get_json() == {'status': 'applied'}
        stray = _post(billing_on, _event('subscription.updated', sub=f'{SUB_ID}-a',
                                         status='canceled', external_id=str(old_id)))
        assert stray.get_json() == {'status': 'ignored'}
        assert _db(lambda: db.session.get(User, new_id).plan) == 'monthly'
        assert _db(lambda: db.session.get(User, old_id)) is None
        assert _db(lambda: [row.user_id for row in BillingSubscription.query]) == [new_id]


# --------------------------------------------------------------------------
# The guard: every table that points at users is emptied
# --------------------------------------------------------------------------
# The tables populate() fills for a user. A new table with a foreign key to
# users.id has to be filled here and emptied by account_deletion.
POPULATED = {'api_keys', 'email_tokens', 'billing_subscriptions', 'oauth_grants',
             'connector_files'}


def _user_linked_tables():
    """``{table: [columns]}`` for every foreign key to ``users.id`` in the
    database as created."""
    def _walk():
        inspector = inspect(db.engine)
        linked = {}
        for table in inspector.get_table_names():
            for fk in inspector.get_foreign_keys(table):
                if fk['referred_table'] == 'users' and fk['referred_columns'] == ['id']:
                    linked.setdefault(table, []).extend(fk['constrained_columns'])
        return linked
    return _db(_walk)


def _dangling():
    """``{(table, column): n}`` for every foreign key whose value names no
    row in its parent table. SQLite here does not enforce foreign keys, so
    this is what catches a child row (a token of a deleted grant) left
    behind, as Postgres would refuse it."""
    def _walk():
        inspector = inspect(db.engine)
        found = {}
        for table in inspector.get_table_names():
            for fk in inspector.get_foreign_keys(table):
                for column, parent_column in zip(fk['constrained_columns'],
                                                 fk['referred_columns']):
                    parent = fk['referred_table']
                    n = db.session.execute(text(
                        f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" IS NOT NULL '
                        f'AND "{column}" NOT IN (SELECT "{parent_column}" FROM "{parent}")'
                    )).scalar()
                    if n:
                        found[(table, column)] = n
        return found
    return _db(_walk)


def _rows_for(table, columns, user_id):
    def _count():
        where = ' OR '.join(f'"{column}" = :uid' for column in columns)
        return db.session.execute(
            text(f'SELECT COUNT(*) FROM "{table}" WHERE {where}'), {'uid': user_id}).scalar()
    return _db(_count)


def test_schema_walk_guard(billing_on, fake_polar, victim, outbox):
    linked = _user_linked_tables()
    assert {'api_keys', 'email_tokens', 'billing_subscriptions'} <= set(linked)
    unfilled = set(linked) - POPULATED
    assert not unfilled, (
        f'{sorted(unfilled)} point at users.id: fill them in populate() and delete '
        'their rows in utils/account_deletion.py')
    populate(billing_on, victim, 'a', subscription_status='active')
    for table, columns in linked.items():
        assert _rows_for(table, columns, victim.id) > 0, table

    _delete(billing_on)

    left = {table: _rows_for(table, columns, victim.id) for table, columns in linked.items()}
    assert set(left.values()) == {0}, left
    # Nor any row below them: a grant's codes and tokens went with it.
    assert _dangling() == {}
    assert counts(victim.id)['usage'] == 0   # usage names the user by subject, not a key


def test_the_guard_sees_tokens_left_behind_by_a_deleted_grant(client, victim):
    ids = connect_app(victim.id, 'a')
    assert _dangling() == {}
    _db(lambda: (db.session.execute(text('DELETE FROM oauth_grants WHERE id = :g'),
                                    {'g': ids['grant']}), db.session.commit()))
    assert _dangling() == {('oauth_codes', 'grant_id'): 2, ('oauth_tokens', 'grant_id'): 2}


# --------------------------------------------------------------------------
# The connector's rows: in the one transaction, before the users row
# --------------------------------------------------------------------------
def test_connector_rows_go_in_order_inside_the_transaction(billing_on, fake_polar, victim,
                                                           outbox):
    populate(billing_on, victim, 'a', subscription_status='active')
    steps = []

    def record(conn, cursor, statement, *args):
        word = statement.lstrip().split()[0].upper()
        if word in ('DELETE', 'UPDATE') and 'billing_webhook' not in statement:
            table = re.search(r'(?:FROM|UPDATE)\s+"?(\w+)', statement).group(1)
            steps.append(f'{word} {table}')

    def on_commit(_session):
        steps.append('commit')

    engine = _db(lambda: db.engine)
    event.listen(engine, 'before_cursor_execute', record)
    event.listen(db.session, 'after_commit', on_commit)
    try:
        _delete(billing_on)
    finally:
        event.remove(engine, 'before_cursor_execute', record)
        event.remove(db.session, 'after_commit', on_commit)
    start = steps.index('DELETE api_keys')
    assert steps[start:start + 11] == [
        'DELETE api_keys', 'DELETE email_tokens', 'DELETE usage',
        'DELETE oauth_tokens', 'DELETE oauth_codes', 'DELETE oauth_grants',
        'UPDATE oauth_clients', 'DELETE connector_files', 'DELETE billing_subscriptions',
        'DELETE users', 'commit']
    assert set(counts(victim.id).values()) == {0}


def test_a_failure_after_the_connector_rows_rolls_them_back(billing_on, fake_polar, victim,
                                                            outbox, monkeypatch):
    populate(billing_on, victim, 'a', subscription_status='active')
    before = counts(victim.id)
    assert before['oauth_tokens'] == 2
    real = account_deletion.remove_user_connector_data

    def then_fail(user, counts_=None):
        real(user, counts_)
        raise OperationalError('DELETE', {}, Exception('database is gone'))

    monkeypatch.setattr(account_deletion, 'remove_user_connector_data', then_fail)
    files_before = files_of(billing_on, victim.id)
    assert _delete(billing_on).headers['Location'] == '/account'
    assert counts(victim.id) == before
    assert files_of(billing_on, victim.id) == files_before
    assert 'account was not deleted' in _flashes(billing_on)[0]


def test_connector_files_go_only_after_the_commit(client, victim, outbox, monkeypatch):
    populate(client, victim, 'a')
    stored = files_of(client, victim.id)[2]
    assert len(stored) == 2
    on_disk_at_commit = []

    def on_commit(_session):
        on_disk_at_commit.append(sorted(p.name for p in client.files_dir.iterdir()))

    event.listen(db.session, 'after_commit', on_commit)
    try:
        _delete(client)
    finally:
        event.remove(db.session, 'after_commit', on_commit)
    assert on_disk_at_commit and on_disk_at_commit[0] == stored
    assert list(client.files_dir.iterdir()) == []
    assert counts(victim.id)['connector_files'] == 0


def test_a_rolled_back_deletion_leaves_every_connector_file(client, victim, outbox,
                                                            monkeypatch):
    populate(client, victim, 'a')
    before = files_of(client, victim.id)
    real = account_deletion.remove_user_connector_data

    def then_fail(user, counts_=None):
        paths = real(user, counts_)
        assert len(paths) == 2   # read before the rows went
        raise OperationalError('DELETE', {}, Exception('database is gone'))

    monkeypatch.setattr(account_deletion, 'remove_user_connector_data', then_fail)
    _delete(client)
    assert counts(victim.id)['connector_files'] == 2
    assert files_of(client, victim.id) == before


def test_a_failed_file_removal_after_the_commit_keeps_the_deletion(client, victim, outbox,
                                                                   monkeypatch, caplog):
    from mcp_remote import files as connector_files
    populate(client, victim, 'a')

    def broken(paths):
        raise OSError('disk gone')

    monkeypatch.setattr(connector_files, 'remove_paths', broken)
    assert _delete(client).headers['Location'] == '/'
    assert counts(victim.id)['users'] == 0
    assert 'Removing /files files of deleted account' in caplog.text


# --------------------------------------------------------------------------
# flask delete-user
# --------------------------------------------------------------------------
class TestCli:
    def _run(self, *args, **kwargs):
        return app.test_cli_runner().invoke(args=['delete-user', *args], **kwargs)

    def test_deletes_and_reports(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        result = self._run('GONE@x.io', '--yes')
        assert result.exit_code == 0, result.output
        assert f'Revoked Polar subscription {SUB_ID}-a.' in result.output
        assert 'Deleted the Polar customer' in result.output
        assert 'users 1' in result.output and 'api_keys 1' in result.output
        assert ('Removed 1 result file(s), 1 staged Packet Builder file(s) and '
                '2 /files file(s).') in result.output
        assert 'goodbye email sent' in result.output
        assert fake_polar.names() == ['revoke', 'delete_customer']
        assert set(counts(victim.id).values()) == {0}
        assert files_of(billing_on, victim.id) == ([], [], [])
        assert len(outbox) == 1

    def test_refuses_when_polar_fails(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        before = counts(victim.id)
        fake_polar.script['revoke'] = [RuntimeError('network down')]
        result = self._run('gone@x.io', '--yes')
        assert result.exit_code != 0
        assert 'Not deleted' in result.output and f'{SUB_ID}-a' in result.output
        assert counts(victim.id) == before
        assert outbox == []

    def test_says_when_the_subscription_was_cancelled_anyway(self, billing_on, fake_polar,
                                                             victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        fake_polar.script['delete_customer'] = [RuntimeError('500')]
        result = self._run('gone@x.io', '--yes')
        assert result.exit_code != 0
        assert 'The subscription IS cancelled at Polar' in result.output
        assert counts(victim.id)['users'] == 1

    def test_refuses_when_billing_is_off(self, billing_off, fake_polar, victim, outbox):
        populate(billing_off, victim, 'a', subscription_status='revoked')
        result = self._run('gone@x.io', '--yes')
        assert result.exit_code != 0 and 'switched off' in result.output
        assert counts(victim.id)['users'] == 1

    def test_skip_billing_deletes_without_polar(self, billing_on, fake_polar, victim, outbox):
        populate(billing_on, victim, 'a', subscription_status='active')
        result = self._run('gone@x.io', '--yes', '--skip-billing')
        assert result.exit_code == 0, result.output
        assert 'was NOT cancelled' in result.output
        assert f'external id {victim.id}' in result.output
        assert fake_polar.calls == []
        assert set(counts(victim.id).values()) == {0}
        assert 'subscription' not in outbox[0][2]

    def test_database_failure(self, client, victim, outbox, monkeypatch):
        monkeypatch.setattr(account_deletion, '_delete_rows', lambda user_id: 1 / 0)
        result = self._run('gone@x.io', '--yes')
        assert result.exit_code != 0 and 'the database refused' in result.output
        assert counts(victim.id)['users'] == 1

    def test_asks_first(self, client, victim, outbox):
        result = self._run('gone@x.io', input='n\n')
        assert result.exit_code != 0
        assert counts(victim.id)['users'] == 1
        result = self._run('gone@x.io', input='y\n')
        assert result.exit_code == 0, result.output
        assert counts(victim.id)['users'] == 0

    def test_unknown_email(self, client):
        result = self._run('nobody@x.io', '--yes')
        assert result.exit_code != 0 and 'No user' in result.output
