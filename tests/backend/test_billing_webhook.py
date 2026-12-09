"""POST /billing/webhook and the hourly retry of pending revokes.

Deliveries are signed with the test secret exactly as Polar signs them
(Standard Webhooks). Polar is never called: the fake client from
billing_helpers records every revoke.
"""
import base64
import json
import logging
import time
from datetime import datetime, timedelta
from itertools import count

import pytest
from sqlalchemy import event as sa_event

import app as flask_app_module
from models import BillingPendingRevoke, BillingSubscription, ProcessedWebhook, User, db
from utils import billing
from utils.cleanup import PendingRevokeJanitor

from billing_helpers import (  # noqa: F401 (fixtures)
    PRODUCT, SECRET, AlreadyCanceled, _add_row, _db, _user, billing_off, billing_on,
    fake_polar)

_ids = count(1)


def _event(event_type='subscription.active', sub='sub_1', status='active',
           external_id=None, at='2026-12-01T12:00:00Z', email=None, **data):
    customer = {'id': 'cus_1', 'external_id': external_id, 'email': email}
    payload = {'id': sub, 'status': status, 'customer': customer, 'product_id': PRODUCT,
               'current_period_end': '2027-01-01T12:00:00Z', 'cancel_at_period_end': False}
    payload.update(data)
    return {'type': event_type, 'timestamp': at, 'data': payload}


def _post(client, event, webhook_id=None, secret=SECRET, sent_at=None, body=None):
    webhook_id = webhook_id or f'msg_{next(_ids)}'
    body = json.dumps(event).encode() if body is None else body
    sent_at = int(time.time()) if sent_at is None else sent_at
    headers = {
        'webhook-id': webhook_id,
        'webhook-timestamp': str(sent_at),
        'webhook-signature': billing.sign(body, secret, webhook_id, sent_at),
    }
    return client.post('/billing/webhook', data=body, headers=headers,
                       content_type='application/json')


def _status(response):
    return response.status_code, response.get_json().get('status')


def _row(user_id):
    return _db(lambda: db.session.get(BillingSubscription, user_id))


def _pending():
    return _db(lambda: {
        row.polar_subscription_id: (row.attempts, row.last_error)
        for row in db.session.execute(db.select(BillingPendingRevoke)).scalars()
    })


def _processed():
    return _db(lambda: set(db.session.execute(
        db.select(ProcessedWebhook.webhook_id)).scalars()))


def _messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


@pytest.fixture
def hook(billing_on, fake_polar):
    return billing_on


# --------------------------------------------------------------------------
# Signatures and the shape of a delivery
# --------------------------------------------------------------------------
class TestDelivery:
    def test_404_while_no_secret_is_set(self, billing_off):
        assert _post(billing_off, _event()).status_code == 404

    def test_a_good_signature_is_accepted(self, hook, make_user):
        user = make_user()
        assert _status(_post(hook, _event(external_id=str(user.id)))) == (202, 'applied')

    @pytest.mark.parametrize('drop', ['webhook-id', 'webhook-timestamp', 'webhook-signature'])
    def test_a_missing_header_is_403(self, hook, drop):
        body = json.dumps(_event()).encode()
        now = int(time.time())
        headers = {'webhook-id': 'msg_x', 'webhook-timestamp': str(now),
                   'webhook-signature': billing.sign(body, SECRET, 'msg_x', now)}
        del headers[drop]
        response = hook.post('/billing/webhook', data=body, headers=headers)
        assert response.status_code == 403
        assert _processed() == set()

    def test_a_wrong_secret_is_403(self, hook):
        assert _post(hook, _event(), secret='not-the-secret').status_code == 403

    def test_a_tampered_body_is_403(self, hook):
        body = json.dumps(_event()).encode()
        now = int(time.time())
        response = hook.post('/billing/webhook', data=body + b' ', headers={
            'webhook-id': 'msg_t', 'webhook-timestamp': str(now),
            'webhook-signature': billing.sign(body, SECRET, 'msg_t', now)})
        assert response.status_code == 403

    @pytest.mark.parametrize('offset', [-301, 301])
    def test_a_timestamp_more_than_five_minutes_off_is_403(self, hook, offset):
        assert _post(hook, _event(), sent_at=int(time.time()) + offset).status_code == 403

    def test_a_whsec_secret_is_used_decoded(self, hook, make_user):
        key = b'standard-webhooks-key'
        secret = 'whsec_' + base64.b64encode(key).decode()
        flask_app_module.app.config['POLAR_WEBHOOK_SECRET'] = secret
        user = make_user()
        assert _post(hook, _event(external_id=str(user.id)),
                     secret=secret).status_code == 202

    @pytest.mark.parametrize('body', [b'not json', b'[1, 2]'])
    def test_signed_but_not_a_json_object_is_400(self, hook, body):
        assert _post(hook, None, body=body).status_code == 400

    def test_needs_no_csrf_token(self, hook, csrf_on, make_user):
        user = make_user()
        assert _post(csrf_on, _event(external_id=str(user.id))).status_code == 202

    def test_keeps_working_while_checkout_is_off(self, hook, make_user, monkeypatch):
        # DOCIST_BASE_URL gone: checkout is off, but Polar's events still land,
        # so Polar never sees failures and never turns the endpoint off.
        monkeypatch.delenv('DOCIST_BASE_URL')
        with flask_app_module.app.app_context():
            assert billing.enabled() is False
        user = make_user()
        assert _status(_post(hook, _event(external_id=str(user.id)))) == (202, 'applied')
        assert _user(user.id).plan == 'monthly'

    def test_a_non_subscription_event_is_ignored_and_stored(self, hook):
        assert _status(_post(hook, {'type': 'order.created', 'data': {}},
                             webhook_id='msg_order')) == (202, 'ignored')
        assert _processed() == {'msg_order'}


# --------------------------------------------------------------------------
# Handled once
# --------------------------------------------------------------------------
class TestOnce:
    def test_a_redelivery_is_200_duplicate_and_changes_nothing(self, hook, make_user):
        user = make_user()
        assert _post(hook, _event(external_id=str(user.id)),
                     webhook_id='msg_a').status_code == 202
        # Same id, different content: it is never applied.
        again = _event('subscription.revoked', status='canceled', external_id=str(user.id),
                       at='2026-12-02T12:00:00Z')
        assert _status(_post(hook, again, webhook_id='msg_a')) == (200, 'duplicate')
        assert _user(user.id).plan == 'monthly'

    def test_a_racing_duplicate_is_200_not_500(self, hook, make_user, monkeypatch):
        # Both deliveries got past the check before either committed: the
        # second's insert of the id clashes at commit.
        user = make_user()
        assert _post(hook, _event(external_id=str(user.id)),
                     webhook_id='msg_r').status_code == 202
        real = billing.is_processed
        calls = []

        def missed_once(webhook_id):
            calls.append(webhook_id)
            return False if len(calls) == 1 else real(webhook_id)
        monkeypatch.setattr(billing, 'is_processed', missed_once)
        assert _status(_post(hook, _event(external_id=str(user.id)),
                             webhook_id='msg_r')) == (200, 'duplicate')
        assert _processed() == {'msg_r'}

    def test_an_event_that_failed_is_not_stored_and_is_handled_on_retry(
            self, hook, make_user, monkeypatch):
        user = make_user()
        real_apply = billing._apply

        def broken(*args, **kwargs):
            raise RuntimeError('database went away')
        monkeypatch.setattr(billing, '_apply', broken)
        with pytest.raises(RuntimeError):
            _post(hook, _event(external_id=str(user.id)), webhook_id='msg_f')
        assert _processed() == set()
        assert _user(user.id).plan == 'free'
        monkeypatch.setattr(billing, '_apply', real_apply)
        assert _status(_post(hook, _event(external_id=str(user.id)),
                             webhook_id='msg_f')) == (202, 'applied')
        assert _processed() == {'msg_f'}
        assert _user(user.id).plan == 'monthly'

    def test_the_user_is_locked_before_the_duplicate_check(self, hook, make_user,
                                                           monkeypatch):
        user = make_user()
        order = []
        real_lock, real_seen = billing.lock_user, billing.is_processed
        monkeypatch.setattr(billing, 'lock_user',
                            lambda uid: order.append('lock') or real_lock(uid))
        monkeypatch.setattr(billing, 'is_processed',
                            lambda wid: order.append('seen') or real_seen(wid))
        _post(hook, _event(external_id=str(user.id)))
        assert order[:2] == ['lock', 'seen']


class TestLock:
    def test_takes_the_write_lock_on_sqlite_and_returns_the_user(self, client, make_user):
        user = make_user()
        statements = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)
        with flask_app_module.app.app_context():
            sa_event.listen(db.engine, 'before_cursor_execute', record)
            try:
                locked = billing.lock_user(user.id)
                assert locked.id == user.id
                db.session.rollback()
            finally:
                sa_event.remove(db.engine, 'before_cursor_execute', record)
        assert any(s.lstrip().upper().startswith('UPDATE USERS') for s in statements)

    def test_no_user_after_a_deletion(self, client, make_user):
        user = make_user()
        with flask_app_module.app.app_context():
            db.session.delete(db.session.get(User, user.id))
            db.session.commit()
            assert billing.lock_user(user.id) is None
            db.session.rollback()


# --------------------------------------------------------------------------
# Applying events to a live account
# --------------------------------------------------------------------------
class TestApply:
    def test_the_status_walk(self, hook, make_user, login):
        user = make_user()
        uid = str(user.id)
        login(hook, user)

        assert _status(_post(hook, _event(external_id=uid,
                                          at='2026-12-01T00:00:00Z'))) == (202, 'applied')
        assert _user(user.id).plan == 'monthly'
        assert 'renews on <strong>2027-01-01</strong>' in hook.get('/account').get_data(
            as_text=True)

        _post(hook, _event('subscription.updated', status='past_due', external_id=uid,
                           at='2026-12-02T00:00:00Z'))
        assert _user(user.id).plan == 'monthly'       # paid access stays
        page = hook.get('/account').get_data(as_text=True)
        assert 'Payment failed: update your card.' in page

        _post(hook, _event('subscription.updated', status='unpaid', external_id=uid,
                           at='2026-12-03T00:00:00Z'))
        assert _user(user.id).plan == 'monthly'

        _post(hook, _event('subscription.active', status='active', external_id=uid,
                           at='2026-12-04T00:00:00Z'))
        _post(hook, _event('subscription.canceled', status='active', external_id=uid,
                           cancel_at_period_end=True, at='2026-12-05T00:00:00Z'))
        assert _user(user.id).plan == 'monthly'
        assert 'ends on <strong>2027-01-01</strong>' in hook.get('/account').get_data(
            as_text=True)

        _post(hook, _event('subscription.revoked', status='canceled', external_id=uid,
                           ended_at='2027-01-01T00:00:00Z', at='2027-01-01T00:00:01Z'))
        assert _user(user.id).plan == 'free'
        row = _row(user.id)
        assert row.status == 'revoked' and row.ends_at == datetime(2027, 1, 1)
        assert 'ended on <strong>2027-01-01</strong>' in hook.get('/account').get_data(
            as_text=True)

    def test_polar_giving_up_after_past_due_drops_to_free(self, hook, make_user):
        user = make_user(plan='monthly')
        uid = str(user.id)
        _post(hook, _event('subscription.updated', status='past_due', external_id=uid,
                           at='2026-12-01T00:00:00Z'))
        assert _user(user.id).plan == 'monthly'
        _post(hook, _event('subscription.revoked', status='canceled', external_id=uid,
                           at='2026-12-08T00:00:00Z'))
        assert _user(user.id).plan == 'free'

    def test_an_older_event_is_stale(self, hook, make_user):
        user = make_user()
        uid = str(user.id)
        _post(hook, _event(external_id=uid, at='2026-12-05T00:00:00Z'))
        stale = _event('subscription.revoked', status='canceled', external_id=uid,
                       at='2026-12-04T00:00:00Z')
        assert _status(_post(hook, stale)) == (202, 'stale')
        assert _user(user.id).plan == 'monthly'
        assert _row(user.id).status == 'active'

    def test_out_of_order_delivery_ends_at_the_newest_state(self, hook, make_user):
        user = make_user()
        uid = str(user.id)
        _post(hook, _event('subscription.revoked', status='canceled', external_id=uid,
                           at='2026-12-09T00:00:00Z'))
        _post(hook, _event(external_id=uid, at='2026-12-01T00:00:00Z'))
        assert _user(user.id).plan == 'free'
        assert _row(user.id).status == 'revoked'

    def test_a_late_revoke_of_an_older_subscription_keeps_the_newer(self, hook, make_user):
        user = make_user(plan='monthly')
        _add_row(user.id, polar_subscription_id='sub_new', status='active',
                 last_event_at=datetime(2026, 12, 1))
        late = _event('subscription.revoked', sub='sub_old', status='canceled',
                      external_id=str(user.id), at='2026-12-02T00:00:00Z')
        assert _status(_post(hook, late)) == (202, 'ignored')
        assert _user(user.id).plan == 'monthly'
        assert _row(user.id).polar_subscription_id == 'sub_new'

    @pytest.mark.parametrize('event_type,status', [
        ('subscription.active', 'active'), ('subscription.revoked', 'canceled')])
    def test_a_plan_set_by_hand_is_never_changed(self, hook, make_user, event_type, status):
        user = make_user(plan='team')
        _post(hook, _event(event_type, status=status, external_id=str(user.id)))
        assert _user(user.id).plan == 'team'

    def test_trialing_counts_as_paid(self, hook, make_user):
        user = make_user()
        _post(hook, _event(status='trialing', external_id=str(user.id)))
        assert _user(user.id).plan == 'monthly'

    def test_no_revoke_for_a_live_account(self, hook, fake_polar, make_user):
        user = make_user()
        _post(hook, _event(external_id=str(user.id)))
        assert fake_polar.calls == []

    @pytest.mark.parametrize('status', ['paused', 'trial_ended', 'incomplete', 'canceled',
                                        'some_new_status'])
    def test_a_status_that_charges_nothing_moves_to_free(self, hook, make_user, status):
        user = make_user()
        uid = str(user.id)
        _post(hook, _event(external_id=uid, at='2026-12-01T00:00:00Z'))
        assert _user(user.id).plan == 'monthly'
        response = _post(hook, _event('subscription.updated', status=status, external_id=uid,
                                      at='2026-12-02T00:00:00Z'))
        assert _status(response) == (202, 'applied')
        assert _user(user.id).plan == 'free'
        assert _row(user.id).status == status

    def test_a_paused_subscription_that_resumes_is_paid_again(self, hook, make_user):
        user = make_user()
        uid = str(user.id)
        _post(hook, _event('subscription.updated', status='paused', external_id=uid,
                           at='2026-12-01T00:00:00Z'))
        assert _user(user.id).plan == 'free'
        _post(hook, _event('subscription.updated', status='active', external_id=uid,
                           at='2026-12-02T00:00:00Z'))
        assert _user(user.id).plan == 'monthly'

    @pytest.mark.parametrize('status', ['active', 'trialing', 'past_due', 'unpaid'])
    def test_a_status_polar_charges_or_retries_is_paid(self, hook, make_user, status):
        user = make_user()
        _post(hook, _event('subscription.updated', status=status, external_id=str(user.id)))
        assert _user(user.id).plan == 'monthly'

    def test_a_plan_set_by_hand_is_not_moved_by_a_pause(self, hook, make_user):
        user = make_user(plan='team')
        _post(hook, _event('subscription.updated', status='paused', external_id=str(user.id)))
        assert _user(user.id).plan == 'team'


# --------------------------------------------------------------------------
# Events naming no live account
# --------------------------------------------------------------------------
class TestNoLiveAccount:
    def test_never_matched_by_email(self, hook, fake_polar, make_user, caplog):
        user = make_user(email='same@x.io')
        event = _event(sub='sub_9', status='incomplete', external_id='99999',
                       email='same@x.io')
        with caplog.at_level(logging.WARNING, logger='utils.billing'):
            assert _status(_post(hook, event)) == (202, 'ignored')
        assert _user(user.id).plan == 'free'
        assert _row(user.id) is None
        warning = ' '.join(_messages(caplog, logging.WARNING))
        assert 'sub_9' in warning and 'incomplete' in warning
        assert fake_polar.calls == []      # not charging: nothing to revoke

    @pytest.mark.parametrize('status', ['active', 'trialing', 'past_due', 'unpaid'])
    def test_a_charging_subscription_is_revoked(self, hook, fake_polar, status):
        event = _event(sub='sub_orphan', status=status, external_id='424242')
        assert _status(_post(hook, event)) == (202, 'ignored')
        assert fake_polar.calls == [('revoke', ('sub_orphan',), {})]
        assert fake_polar.timeouts == [billing.WEBHOOK_REVOKE_TIMEOUT]
        assert _pending() == {}

    @pytest.mark.parametrize('external_id,said', [('424242', 'its external id matches none'),
                                                  (None, 'no external id')])
    def test_the_warning_never_shows_the_external_id(self, hook, fake_polar, caplog,
                                                     external_id, said):
        event = _event(sub='sub_gone', status='incomplete', external_id=external_id)
        with caplog.at_level(logging.INFO):
            _post(hook, event)
        warnings = _messages(caplog, logging.WARNING)
        assert any('sub_gone' in m and said in m for m in warnings)
        assert not any('424242' in r.getMessage() for r in caplog.records)

    def test_a_failed_revoke_logs_no_polar_text(self, hook, fake_polar, caplog):
        fake_polar.script['revoke'] = [RuntimeError('payer@x.io https://x/v1/customers/42')]
        with caplog.at_level(logging.INFO):
            _post(hook, _event(sub='sub_x', external_id='424242'))
        assert not any('payer@x.io' in r.getMessage() or '424242' in r.getMessage()
                       for r in caplog.records)

    @pytest.mark.parametrize('status', ['paused', 'trial_ended'])
    def test_a_subscription_that_charges_nothing_is_not_revoked(self, hook, fake_polar,
                                                                status):
        event = _event('subscription.updated', sub='sub_rest', status=status,
                       external_id='424242')
        assert _status(_post(hook, event)) == (202, 'ignored')
        assert fake_polar.calls == []
        assert _pending() == {}

    def test_a_deleted_account_is_no_live_account(self, hook, fake_polar, make_user):
        user = make_user()

        def remove():
            db.session.delete(db.session.get(User, user.id))
            db.session.commit()
        _db(remove)
        event = _event('subscription.created', sub='sub_late', external_id=str(user.id))
        assert _status(_post(hook, event)) == (202, 'ignored')
        assert fake_polar.calls == [('revoke', ('sub_late',), {})]
        assert _db(lambda: db.session.get(User, user.id)) is None

    def test_no_external_id_at_all_follows_the_same_rule(self, hook, fake_polar):
        # A checkout that finished after its customer was deleted carries no
        # external id.
        event = _event(sub='sub_bare', status='active', external_id=None)
        assert _status(_post(hook, event)) == (202, 'ignored')
        assert fake_polar.calls == [('revoke', ('sub_bare',), {})]

    def test_already_canceled_counts_as_revoked(self, hook, fake_polar):
        fake_polar.script['revoke'] = [AlreadyCanceled()]
        assert _post(hook, _event(sub='sub_a', external_id='77')).status_code == 202
        assert _pending() == {}

    def test_a_failed_revoke_is_202_stored_and_logged(self, hook, fake_polar, caplog):
        fake_polar.script['revoke'] = [RuntimeError('Polar 503')]
        with caplog.at_level(logging.ERROR, logger='utils.billing'):
            response = _post(hook, _event(sub='sub_x', external_id='77'), webhook_id='msg_x')
        assert _status(response) == (202, 'ignored')
        assert _pending() == {'sub_x': (1, 'RuntimeError')}
        assert _processed() == {'msg_x'}
        errors = _messages(caplog, logging.ERROR)
        assert any('sub_x' in m and 'failed' in m for m in errors)
        assert any('sub_x' in m and 'retried hourly' in m for m in errors)

    def test_a_second_event_for_the_same_subscription_updates_its_row(self, hook, fake_polar):
        fake_polar.script['revoke'] = [RuntimeError('a'), KeyError('b')]
        _post(hook, _event(sub='sub_x', external_id='77', at='2026-12-01T00:00:00Z'))
        response = _post(hook, _event('subscription.updated', sub='sub_x', external_id='77',
                                      at='2026-12-02T00:00:00Z'))
        assert _status(response) == (202, 'ignored')
        assert _pending() == {'sub_x': (2, 'KeyError')}

    def test_a_racing_pending_row_is_updated_not_500(self, hook, fake_polar, monkeypatch):
        # Another event stored the pending row after this one looked for it.
        fake_polar.script['revoke'] = [RuntimeError('a'), RuntimeError('b'), RuntimeError('c')]
        _post(hook, _event(sub='sub_x', external_id='77'))
        real_get = db.session.get
        missed = []

        def get(model, key, **kwargs):
            if model is BillingPendingRevoke and not missed:
                missed.append(key)
                return None
            return real_get(model, key, **kwargs)
        monkeypatch.setattr(db.session, 'get', get)
        response = _post(hook, _event('subscription.updated', sub='sub_x', external_id='77'))
        assert _status(response) == (202, 'ignored')
        monkeypatch.setattr(db.session, 'get', real_get)
        assert _pending() == {'sub_x': (2, 'RuntimeError')}

    def test_a_redelivery_does_not_revoke_twice(self, hook, fake_polar):
        event = _event(sub='sub_once', external_id='77')
        _post(hook, event, webhook_id='msg_once')
        assert _status(_post(hook, event, webhook_id='msg_once')) == (200, 'duplicate')
        assert fake_polar.names() == ['revoke']

    def test_an_ended_subscription_clears_its_pending_row(self, hook, fake_polar):
        _db(lambda: (db.session.add(BillingPendingRevoke(polar_subscription_id='sub_p')),
                     db.session.commit()))
        event = _event('subscription.revoked', sub='sub_p', status='canceled',
                       external_id='77')
        assert _status(_post(hook, event)) == (202, 'ignored')
        assert _pending() == {}
        assert fake_polar.calls == []

    def test_billing_off_keeps_the_revoke_pending(self, billing_on, monkeypatch):
        # The real client: it refuses while billing is off, before any SDK.
        monkeypatch.delenv('DOCIST_BASE_URL')
        assert _post(billing_on, _event(sub='sub_off', external_id='77')).status_code == 202
        assert _pending() == {'sub_off': (1, 'BillingUnavailable')}


# --------------------------------------------------------------------------
# Another product in the same Polar organization
# --------------------------------------------------------------------------
class TestOtherProduct:
    def test_a_matching_external_id_does_not_turn_the_user_paid(self, hook, fake_polar,
                                                                make_user, caplog):
        user = make_user()
        event = _event(sub='sub_other', external_id=str(user.id), product_id='prod-other')
        with caplog.at_level(logging.INFO, logger='utils.billing'):
            response = _post(hook, event, webhook_id='msg_other')
        assert _status(response) == (202, 'ignored')
        assert _user(user.id).plan == 'free'
        assert _row(user.id) is None
        assert _processed() == {'msg_other'}
        assert fake_polar.calls == []
        infos = _messages(caplog, logging.INFO)
        assert any('sub_other' in m and 'prod-other' in m for m in infos)

    def test_a_paid_users_plan_is_not_ended_by_it(self, hook, fake_polar, make_user):
        user = make_user()
        uid = str(user.id)
        _post(hook, _event(external_id=uid, at='2026-12-01T00:00:00Z'))
        assert _user(user.id).plan == 'monthly'
        _post(hook, _event('subscription.revoked', sub='sub_other', status='canceled',
                           external_id=uid, at='2026-12-02T00:00:00Z',
                           product_id='prod-other'))
        assert _user(user.id).plan == 'monthly'
        assert _row(user.id).polar_subscription_id == 'sub_1'

    @pytest.mark.parametrize('external_id', [None, 'not-a-number', '424242'])
    def test_an_unknown_customer_is_not_revoked(self, hook, fake_polar, external_id):
        event = _event(sub='sub_other', status='active', external_id=external_id,
                       product_id='prod-other')
        assert _status(_post(hook, event)) == (202, 'ignored')
        assert fake_polar.calls == []
        assert _pending() == {}

    def test_an_ended_one_leaves_a_pending_row_alone(self, hook, fake_polar):
        _db(lambda: (db.session.add(BillingPendingRevoke(polar_subscription_id='sub_p')),
                     db.session.commit()))
        event = _event('subscription.revoked', sub='sub_p', status='canceled',
                       external_id='77', product_id='prod-other')
        _post(hook, event)
        assert set(_pending()) == {'sub_p'}

    def test_the_product_object_is_read_when_there_is_no_product_id(self, hook, make_user):
        user = make_user()
        event = _event(external_id=str(user.id), product_id=None,
                       product={'id': PRODUCT})
        assert _status(_post(hook, event)) == (202, 'applied')
        assert _user(user.id).plan == 'monthly'

    def test_no_product_at_all_is_ignored(self, hook, fake_polar, make_user):
        user = make_user()
        event = _event(external_id=str(user.id), product_id=None)
        assert _status(_post(hook, event)) == (202, 'ignored')
        assert _user(user.id).plan == 'free'
        assert fake_polar.calls == []

    def test_a_redelivery_is_a_duplicate(self, hook, fake_polar):
        event = _event(sub='sub_other', external_id='77', product_id='prod-other')
        _post(hook, event, webhook_id='msg_o')
        assert _status(_post(hook, event, webhook_id='msg_o')) == (200, 'duplicate')


# --------------------------------------------------------------------------
# The hourly retry
# --------------------------------------------------------------------------
NOW = datetime(2026, 12, 9, 12, 0, 0)


def _add_pending(sub, created_at=NOW, **fields):
    _db(lambda: (db.session.add(BillingPendingRevoke(
        polar_subscription_id=sub, created_at=created_at, attempts=1, **fields)),
        db.session.commit()))


def _retry(now=NOW):
    with flask_app_module.app.app_context():
        return billing.retry_pending_revokes(now=now)


class TestRetry:
    def test_a_confirmed_revoke_deletes_the_row(self, billing_on, fake_polar, caplog):
        _add_pending('sub_1')
        with caplog.at_level(logging.WARNING, logger='utils.billing'):
            assert _retry() == {'revoked': 1, 'failed': 0}
        assert fake_polar.calls == [('revoke', ('sub_1',), {})]
        assert _pending() == {}
        assert any('sub_1' in m for m in _messages(caplog, logging.WARNING))

    def test_already_canceled_deletes_the_row(self, billing_on, fake_polar):
        _add_pending('sub_1')
        fake_polar.script['revoke'] = [AlreadyCanceled()]
        assert _retry() == {'revoked': 1, 'failed': 0}
        assert _pending() == {}

    def test_a_failure_keeps_the_row_and_logs_it(self, billing_on, fake_polar, caplog):
        _add_pending('sub_1')
        fake_polar.script['revoke'] = [RuntimeError('Polar 500')]
        with caplog.at_level(logging.ERROR, logger='utils.billing'):
            assert _retry() == {'revoked': 0, 'failed': 1}
        assert _pending() == {'sub_1': (2, 'RuntimeError')}
        errors = _messages(caplog, logging.ERROR)
        assert errors == ['Polar revoke of subscription sub_1 failed: RuntimeError']

    def test_each_row_is_tried(self, billing_on, fake_polar):
        _add_pending('sub_1')
        _add_pending('sub_2', created_at=NOW + timedelta(seconds=1))
        fake_polar.script['revoke'] = [RuntimeError('x')]
        assert _retry() == {'revoked': 1, 'failed': 1}
        assert _pending() == {'sub_1': (2, 'RuntimeError')}

    def test_a_day_of_failures_logs_once_a_day(self, billing_on, fake_polar, caplog):
        _add_pending('sub_1', created_at=NOW - timedelta(hours=25))
        fake_polar.fail = RuntimeError('wrong organization')

        def alerts(now):
            caplog.clear()
            with caplog.at_level(logging.ERROR, logger='utils.billing'):
                _retry(now)
            return [m for m in _messages(caplog, logging.ERROR) if 'has not been revoked' in m]

        first = alerts(NOW)
        assert first == ['Polar subscription sub_1 has not been revoked for 25 hours and may '
                         'still be charging with no account behind it: revoke it in the '
                         'Polar dashboard']
        assert alerts(NOW + timedelta(hours=1)) == []
        assert alerts(NOW + timedelta(hours=23)) == []
        later = alerts(NOW + timedelta(hours=24))
        assert len(later) == 1 and 'for 49 hours' in later[0]

    def test_no_daily_line_in_the_first_day(self, billing_on, fake_polar, caplog):
        _add_pending('sub_1', created_at=NOW - timedelta(hours=23))
        fake_polar.fail = RuntimeError('down')
        with caplog.at_level(logging.ERROR, logger='utils.billing'):
            _retry()
        assert not any('has not been revoked' in m for m in _messages(caplog, logging.ERROR))

    def test_billing_off_is_a_logged_failure(self, billing_off, caplog):
        _add_pending('sub_1')
        with caplog.at_level(logging.ERROR, logger='utils.billing'):
            assert _retry() == {'revoked': 0, 'failed': 1}
        assert _pending() == {'sub_1': (2, 'BillingUnavailable')}
        assert any('sub_1' in m for m in _messages(caplog, logging.ERROR))

    def test_nothing_pending_calls_nothing(self, billing_on, fake_polar):
        assert _retry() == {'revoked': 0, 'failed': 0}
        assert fake_polar.calls == []


class TestJanitor:
    def test_runs_at_most_once_per_interval(self, billing_on, fake_polar):
        _add_pending('sub_1')
        janitor = PendingRevokeJanitor(interval=3600)
        logger = logging.getLogger('test')
        with flask_app_module.app.app_context():
            assert janitor.maybe_retry(logger, now=10_000) == {'revoked': 1, 'failed': 0}
            _add_pending('sub_2')
            assert janitor.maybe_retry(logger, now=10_000 + 3599) is None
            assert janitor.maybe_retry(logger, now=10_000 + 3600) == {'revoked': 1,
                                                                       'failed': 0}

    def test_never_raises(self, billing_on, monkeypatch, caplog):
        def broken(now=None):
            raise RuntimeError('database down')
        monkeypatch.setattr(billing, 'retry_pending_revokes', broken)
        janitor = PendingRevokeJanitor(interval=3600)
        with caplog.at_level(logging.ERROR):
            assert janitor.maybe_retry(logging.getLogger('test'), now=10_000) is None
        assert 'retrying pending Polar revokes failed' in caplog.text
