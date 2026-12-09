"""Polar billing: /pricing, checkout, the customer portal and the webhook.

Polar itself is never called: ``utils.billing.polar_client`` is replaced by a
fake that records its arguments. Webhook deliveries are sample payloads in
Polar's shape (``type``, ``timestamp``, ``data`` = the subscription), signed
here with the Standard Webhooks scheme the endpoint verifies.
"""
import json
import time
import types
from datetime import datetime, timedelta

import pytest
from flask import Flask

import app as flask_app_module
from models import BillingSubscription, ProcessedWebhook, User, db
from utils import billing

SECRET = 'polar_whs_test_secret_for_the_sandbox'
PRODUCT = 'prod-monthly-0001'
SUB_ID = 'sub-0001'
T0 = datetime(2026, 12, 1, 12, 0, 0)


def _db(fn):
    with flask_app_module.app.app_context():
        return fn()


def _user(user_id):
    return _db(lambda: db.session.get(User, user_id))


def _row(user_id):
    return _db(lambda: db.session.get(BillingSubscription, user_id))


class FakePolar:
    """Stands in for the SDK client; records every call."""

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail
        self.checkouts = types.SimpleNamespace(create=self._checkout)
        self.customer_sessions = types.SimpleNamespace(create=self._session)

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _checkout(self, **kwargs):
        if self.fail:
            raise RuntimeError('network down')
        self.calls.append(('checkout', kwargs))
        return types.SimpleNamespace(url='https://sandbox.polar.sh/checkout/abc')

    def _session(self, **kwargs):
        if self.fail:
            raise RuntimeError('network down')
        self.calls.append(('session', kwargs))
        return types.SimpleNamespace(customer_portal_url='https://sandbox.polar.sh/portal/xyz')


@pytest.fixture
def billing_on(client):
    app = flask_app_module.app
    keys = ('POLAR_SERVER', 'POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID',
            'POLAR_WEBHOOK_SECRET', 'PRICE_MONTHLY')
    saved = {key: app.config.get(key) for key in keys}
    app.config.update(POLAR_SERVER='sandbox', POLAR_ACCESS_TOKEN='polar_oat_test',
                      POLAR_PRODUCT_ID=PRODUCT, POLAR_WEBHOOK_SECRET=SECRET,
                      PRICE_MONTHLY='$4')
    try:
        yield client
    finally:
        app.config.update(saved)


@pytest.fixture
def billing_off(client):
    app = flask_app_module.app
    keys = ('POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID', 'POLAR_WEBHOOK_SECRET')
    saved = {key: app.config.get(key) for key in keys}
    app.config.update({key: '' for key in keys})
    try:
        yield client
    finally:
        app.config.update(saved)


@pytest.fixture
def fake_polar(monkeypatch):
    fake = FakePolar()
    monkeypatch.setattr(billing, 'polar_client', fake)
    return fake


def _iso(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%S.000000Z')


def event(kind, user_id, at, status='active', cancel_at_period_end=False,
          period_end=T0 + timedelta(days=30), ends_at=None, sub_id=SUB_ID):
    """A Polar subscription webhook payload."""
    return {
        'type': f'subscription.{kind}',
        'timestamp': _iso(at),
        'api_version': '2026-10',
        'data': {
            'id': sub_id,
            'status': status,
            'amount': 400,
            'currency': 'usd',
            'recurring_interval': 'month',
            'current_period_start': _iso(period_end - timedelta(days=30)),
            'current_period_end': _iso(period_end),
            'cancel_at_period_end': cancel_at_period_end,
            'ends_at': _iso(ends_at) if ends_at else None,
            'product_id': PRODUCT,
            'customer_id': 'cus-0001',
            'customer': {'id': 'cus-0001', 'external_id': str(user_id),
                         'email': 'a@x.io'},
        },
    }


_counter = [0]


def deliver(client, payload, webhook_id=None, timestamp=None, secret=SECRET,
            signature=None):
    body = json.dumps(payload).encode()
    if webhook_id is None:
        _counter[0] += 1
        webhook_id = f'msg_{_counter[0]:06d}'
    timestamp = int(time.time()) if timestamp is None else timestamp
    headers = {
        'webhook-id': webhook_id,
        'webhook-timestamp': str(timestamp),
        'webhook-signature': signature or billing.sign(body, secret, webhook_id, timestamp),
        'Content-Type': 'application/json',
    }
    return client.post('/billing/webhook', data=body, headers=headers)


# --------------------------------------------------------------------------
# Signature checks
# --------------------------------------------------------------------------
class TestSignature:
    def test_good_signature_is_accepted(self, billing_on, make_user):
        user = make_user()
        response = deliver(billing_on, event('active', user.id, T0))
        assert response.status_code == 202
        assert response.get_json() == {'status': 'applied'}
        assert _user(user.id).plan == 'monthly'

    def test_bad_signature_is_403_and_changes_nothing(self, billing_on, make_user):
        user = make_user()
        response = deliver(billing_on, event('active', user.id, T0),
                           secret='polar_whs_some_other_secret')
        assert response.status_code == 403
        assert _user(user.id).plan == 'free'
        assert _row(user.id) is None
        assert _db(lambda: ProcessedWebhook.query.count()) == 0

    def test_tampered_body_is_403(self, billing_on, make_user):
        user = make_user()
        good = event('active', user.id, T0)
        body = json.dumps(good).encode()
        ts = int(time.time())
        signature = billing.sign(body, SECRET, 'msg_t', ts)
        good['data']['customer']['external_id'] = '999'
        response = deliver(billing_on, good, webhook_id='msg_t', timestamp=ts,
                           signature=signature)
        assert response.status_code == 403

    @pytest.mark.parametrize('offset', [-301, -3600, 301])
    def test_stale_or_future_timestamp_is_403(self, billing_on, make_user, offset):
        user = make_user()
        response = deliver(billing_on, event('active', user.id, T0),
                           timestamp=int(time.time()) + offset)
        assert response.status_code == 403
        assert _user(user.id).plan == 'free'

    def test_missing_headers_is_403(self, billing_on):
        response = billing_on.post('/billing/webhook', data=b'{}',
                                   content_type='application/json')
        assert response.status_code == 403

    def test_garbage_signature_is_403(self, billing_on, make_user):
        user = make_user()
        response = deliver(billing_on, event('active', user.id, T0),
                           signature='v1,not-base64!! v2,abc')
        assert response.status_code == 403

    def test_whsec_secret_is_base64_decoded(self, billing_on, make_user):
        import base64
        secret = 'whsec_' + base64.b64encode(b'raw-signing-key-bytes').decode()
        flask_app_module.app.config['POLAR_WEBHOOK_SECRET'] = secret
        user = make_user()
        response = deliver(billing_on, event('active', user.id, T0), secret=secret)
        assert response.status_code == 202

    def test_verify_signature_unit(self):
        body = b'{"a":1}'
        now = 1_800_000_000
        header = billing.sign(body, SECRET, 'msg_1', now)
        headers = {'webhook-id': 'msg_1', 'webhook-timestamp': str(now),
                   'webhook-signature': 'v1,AAAA ' + header}
        assert billing.verify_signature(body, headers, SECRET, now=now) == ('msg_1', now)
        with pytest.raises(billing.SignatureError):
            billing.verify_signature(body + b' ', headers, SECRET, now=now)
        with pytest.raises(billing.SignatureError):
            billing.verify_signature(body, headers, SECRET, now=now + 301)
        with pytest.raises(billing.SignatureError):
            billing.verify_signature(body, headers, '', now=now)

    def test_webhook_is_404_without_a_secret(self, billing_off, make_user):
        user = make_user()
        response = deliver(billing_off, event('active', user.id, T0))
        assert response.status_code == 404
        assert _user(user.id).plan == 'free'

    def test_webhook_is_404_off_sandbox(self, billing_on, make_user):
        flask_app_module.app.config['POLAR_SERVER'] = 'production'
        user = make_user()
        assert deliver(billing_on, event('active', user.id, T0)).status_code == 404

    def test_webhook_is_exempt_from_csrf(self, billing_on, csrf_on, make_user):
        user = make_user()
        assert deliver(csrf_on, event('active', user.id, T0)).status_code == 202
        # The billing pages' own POSTs still need the token.
        assert csrf_on.post('/billing/checkout').status_code == 400
        assert csrf_on.post('/billing/portal').status_code == 400


# --------------------------------------------------------------------------
# Replay and ordering
# --------------------------------------------------------------------------
class TestReplayAndOrder:
    def test_replayed_webhook_id_is_processed_once(self, billing_on, make_user):
        user = make_user()
        first = deliver(billing_on, event('active', user.id, T0), webhook_id='msg_same')
        assert first.status_code == 202
        # Revoke for real, then replay the old activation under its old id.
        deliver(billing_on, event('revoked', user.id, T0 + timedelta(days=1),
                                  status='canceled'))
        replay = deliver(billing_on, event('active', user.id, T0), webhook_id='msg_same')
        assert replay.status_code == 200
        assert replay.get_json() == {'status': 'duplicate'}
        assert _user(user.id).plan == 'free'
        assert _db(lambda: ProcessedWebhook.query.count()) == 2

    def test_active_canceled_revoked(self, billing_on, make_user, client):
        user = make_user()
        from tests.backend.conftest import login
        login(client, user)

        deliver(billing_on, event('active', user.id, T0))
        assert _user(user.id).plan == 'monthly'
        page = client.get('/account').get_data(as_text=True)
        assert 'renews on <strong>2026-12-31</strong>' in page

        deliver(billing_on, event('canceled', user.id, T0 + timedelta(days=2),
                                  cancel_at_period_end=True))
        assert _user(user.id).plan == 'monthly'      # keeps the plan until the end
        row = _row(user.id)
        assert row.cancel_at_period_end is True
        assert row.current_period_end == T0 + timedelta(days=30)
        page = client.get('/account').get_data(as_text=True)
        assert 'ends on <strong>2026-12-31</strong>' in page

        deliver(billing_on, event('revoked', user.id, T0 + timedelta(days=30),
                                  status='canceled', ends_at=T0 + timedelta(days=30)))
        assert _user(user.id).plan == 'free'
        assert _row(user.id).status == 'revoked'
        page = client.get('/account').get_data(as_text=True)
        assert 'ended on <strong>2026-12-31</strong>' in page
        assert 'See the paid plan' in page

    def test_uncanceled_restores_renewal(self, billing_on, make_user):
        user = make_user()
        deliver(billing_on, event('active', user.id, T0))
        deliver(billing_on, event('canceled', user.id, T0 + timedelta(hours=1),
                                  cancel_at_period_end=True))
        deliver(billing_on, event('uncanceled', user.id, T0 + timedelta(hours=2)))
        assert _user(user.id).plan == 'monthly'
        assert _row(user.id).cancel_at_period_end is False

    def test_older_event_after_revoke_is_ignored(self, billing_on, make_user):
        user = make_user()
        deliver(billing_on, event('revoked', user.id, T0 + timedelta(days=3),
                                  status='canceled'))
        late_active = deliver(billing_on, event('active', user.id, T0))
        late_cancel = deliver(billing_on, event('canceled', user.id, T0 + timedelta(days=1),
                                                cancel_at_period_end=True))
        assert late_active.get_json() == {'status': 'stale'}
        assert late_cancel.get_json() == {'status': 'stale'}
        assert _user(user.id).plan == 'free'
        assert _row(user.id).status == 'revoked'

    def test_cancel_before_its_activation_still_grants_the_plan(self, billing_on, make_user):
        # The end-of-period cancel lands first; the earlier activation is then
        # stale, but the cancel's own subscription is still running.
        user = make_user()
        deliver(billing_on, event('canceled', user.id, T0 + timedelta(minutes=5),
                                  cancel_at_period_end=True))
        assert deliver(billing_on, event('active', user.id, T0)).get_json() == {'status': 'stale'}
        assert _user(user.id).plan == 'monthly'
        assert _row(user.id).cancel_at_period_end is True

    def test_updated_before_active_still_grants_the_plan(self, billing_on, make_user):
        user = make_user()
        deliver(billing_on, event('updated', user.id, T0 + timedelta(seconds=1)))
        deliver(billing_on, event('active', user.id, T0))
        assert _user(user.id).plan == 'monthly'

    def test_same_time_events_both_apply(self, billing_on, make_user):
        user = make_user()
        deliver(billing_on, event('updated', user.id, T0))
        assert deliver(billing_on, event('active', user.id, T0)).get_json() == {'status': 'applied'}

    def test_late_revoke_of_an_older_subscription_keeps_the_newer(self, billing_on, make_user):
        user = make_user()
        deliver(billing_on, event('active', user.id, T0, sub_id='sub-new'))
        deliver(billing_on, event('revoked', user.id, T0 + timedelta(seconds=5),
                                  status='canceled', sub_id='sub-old'))
        assert _user(user.id).plan == 'monthly'
        assert _row(user.id).polar_subscription_id == 'sub-new'


# --------------------------------------------------------------------------
# Other events and plans
# --------------------------------------------------------------------------
class TestOtherEvents:
    def test_past_due_keeps_plan_and_says_payment_failed(self, billing_on, make_user, client):
        from tests.backend.conftest import login
        user = make_user()
        login(client, user)
        deliver(billing_on, event('active', user.id, T0))
        deliver(billing_on, event('past_due', user.id, T0 + timedelta(days=30),
                                  status='past_due'))
        assert _user(user.id).plan == 'monthly'
        page = client.get('/account').get_data(as_text=True)
        assert 'payment failed: update your card' in page
        assert 'Manage billing' in page

    def test_operator_plan_is_left_alone(self, billing_on, make_user):
        user = make_user(plan='lifetime')
        deliver(billing_on, event('active', user.id, T0))
        deliver(billing_on, event('revoked', user.id, T0 + timedelta(days=1),
                                  status='canceled'))
        assert _user(user.id).plan == 'lifetime'

    def test_unknown_customer_is_ignored(self, billing_on):
        response = deliver(billing_on, event('active', 4242, T0))
        assert response.status_code == 202
        assert response.get_json() == {'status': 'ignored'}

    def test_non_subscription_event_is_ignored(self, billing_on, make_user):
        user = make_user()
        response = deliver(billing_on, {'type': 'order.paid', 'timestamp': _iso(T0),
                                        'data': {'id': 'ord-1'}})
        assert response.status_code == 202
        assert response.get_json() == {'status': 'ignored'}
        assert _user(user.id).plan == 'free'

    def test_signed_non_json_is_400(self, billing_on):
        ts = int(time.time())
        body = b'not json'
        response = billing_on.post('/billing/webhook', data=body, headers={
            'webhook-id': 'msg_x', 'webhook-timestamp': str(ts),
            'webhook-signature': billing.sign(body, SECRET, 'msg_x', ts)})
        assert response.status_code == 400

    def test_parse_time(self):
        assert billing.parse_time('2026-12-31T12:00:00Z') == datetime(2026, 12, 31, 12)
        assert billing.parse_time('2026-12-31T14:00:00+02:00') == datetime(2026, 12, 31, 12)
        assert billing.parse_time('nope') is None
        assert billing.parse_time(None) is None


# --------------------------------------------------------------------------
# Pricing page
# --------------------------------------------------------------------------
TERMS = ('$4 a month, renews monthly until you cancel. '
         'Cancel anytime from Account → Manage billing.')


class TestPricing:
    def test_coming_soon_when_unconfigured(self, billing_off):
        page = billing_off.get('/pricing').get_data(as_text=True)
        assert 'Coming soon' in page
        assert 'action="/billing/checkout"' not in page
        assert TERMS in page

    def test_shows_price_benefits_and_lapse(self, billing_on):
        page = billing_on.get('/pricing').get_data(as_text=True)
        assert '$4 <small>a month</small>' in page
        assert 'Unlimited daily operations' in page
        assert 'Larger uploads' in page
        assert 'back to the free limits' in ' '.join(page.split())
        assert TERMS in page
        assert 'Coming soon' not in page

    def test_price_comes_from_config(self, billing_on):
        flask_app_module.app.config['PRICE_MONTHLY'] = '$5'
        page = billing_on.get('/pricing').get_data(as_text=True)
        assert '$5 a month, renews monthly until you cancel.' in page

    def test_anonymous_gets_sign_in(self, billing_on):
        page = billing_on.get('/pricing').get_data(as_text=True)
        assert 'href="/login?next=/pricing"' in page
        assert 'action="/billing/checkout"' not in page

    def test_unverified_gets_no_button(self, billing_on, make_user, login):
        login(billing_on, make_user(verified=False))
        page = billing_on.get('/pricing').get_data(as_text=True)
        assert 'Verify your email to subscribe' in page
        assert 'action="/billing/checkout"' not in page

    def test_verified_free_user_gets_the_button(self, billing_on, make_user, login):
        login(billing_on, make_user())
        page = billing_on.get('/pricing').get_data(as_text=True)
        assert 'action="/billing/checkout"' in page

    def test_paid_user_is_pointed_at_account(self, billing_on, make_user, login):
        login(billing_on, make_user(plan='monthly'))
        page = billing_on.get('/pricing').get_data(as_text=True)
        assert 'action="/billing/checkout"' not in page
        assert "You're on a paid plan" in page


# --------------------------------------------------------------------------
# Checkout and portal
# --------------------------------------------------------------------------
class TestCheckout:
    def test_creates_checkout_and_redirects(self, billing_on, fake_polar, make_user, login):
        user = make_user()
        login(billing_on, user)
        response = billing_on.post('/billing/checkout')
        assert response.status_code == 303
        assert response.headers['Location'] == 'https://sandbox.polar.sh/checkout/abc'
        assert fake_polar.calls == [('checkout', {
            'products': [PRODUCT],
            'external_customer_id': str(user.id),
            'success_url': 'http://localhost/account?checkout_id={CHECKOUT_ID}',
        })]
        assert _user(user.id).plan == 'free'   # only the webhook changes it

    def test_success_url_uses_base_url(self, billing_on, fake_polar, make_user, login,
                                       monkeypatch):
        monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example/')
        login(billing_on, make_user())
        billing_on.post('/billing/checkout')
        assert fake_polar.calls[0][1]['success_url'] == \
            'https://docist.example/account?checkout_id={CHECKOUT_ID}'

    def test_anonymous_is_sent_to_login(self, billing_on, fake_polar):
        response = billing_on.post('/billing/checkout')
        assert response.status_code == 302
        assert response.headers['Location'].startswith('/login')
        assert fake_polar.calls == []

    def test_unverified_is_refused(self, billing_on, fake_polar, make_user, login):
        login(billing_on, make_user(verified=False))
        response = billing_on.post('/billing/checkout')
        assert response.headers['Location'] == '/account'
        assert fake_polar.calls == []

    def test_paid_user_is_refused(self, billing_on, fake_polar, make_user, login):
        login(billing_on, make_user(plan='monthly'))
        billing_on.post('/billing/checkout')
        assert fake_polar.calls == []

    def test_off_when_unconfigured(self, billing_off, fake_polar, make_user, login):
        login(billing_off, make_user())
        response = billing_off.post('/billing/checkout')
        assert response.headers['Location'] == '/pricing'
        assert fake_polar.calls == []

    def test_polar_failure_is_a_message(self, billing_on, monkeypatch, make_user, login):
        monkeypatch.setattr(billing, 'polar_client', FakePolar(fail=True))
        login(billing_on, make_user())
        response = billing_on.post('/billing/checkout', follow_redirects=True)
        assert 'Billing isn&#39;t available right now' in response.get_data(as_text=True)

    def test_return_from_checkout_says_confirming(self, billing_on, make_user, login):
        login(billing_on, make_user())
        page = billing_on.get('/account?checkout_id=chk_123').get_data(as_text=True)
        assert 'Your payment is being confirmed' in page


class TestPortal:
    def test_creates_session_at_click_time(self, billing_on, fake_polar, make_user, login):
        user = make_user()
        login(billing_on, user)
        deliver(billing_on, event('active', user.id, T0))
        assert fake_polar.calls == []           # nothing created ahead of the click
        page = billing_on.get('/account').get_data(as_text=True)
        assert 'action="/billing/portal"' in page
        response = billing_on.post('/billing/portal')
        assert response.status_code == 303
        assert response.headers['Location'] == 'https://sandbox.polar.sh/portal/xyz'
        assert fake_polar.calls == [('session', {
            'external_customer_id': str(user.id),
            'return_url': 'http://localhost/account',
        })]

    def test_no_button_without_a_subscription(self, billing_on, fake_polar, make_user, login):
        login(billing_on, make_user())
        page = billing_on.get('/account').get_data(as_text=True)
        assert 'action="/billing/portal"' not in page
        response = billing_on.post('/billing/portal')
        assert response.headers['Location'] == '/account'
        assert fake_polar.calls == []

    def test_anonymous_is_sent_to_login(self, billing_on, fake_polar):
        response = billing_on.post('/billing/portal')
        assert response.headers['Location'].startswith('/login')


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
class TestConfig:
    def _load(self, monkeypatch, **env):
        for key in ('POLAR_SERVER', 'POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID',
                    'POLAR_WEBHOOK_SECRET', 'DOCIST_PRICE_MONTHLY'):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        app = Flask('billing-config')
        billing.init_app(app)
        with app.app_context():
            return app.config, billing.enabled()

    def test_unset_is_off_with_default_price(self, monkeypatch):
        config, on = self._load(monkeypatch)
        assert on is False
        assert config['POLAR_SERVER'] == 'sandbox'
        assert config['PRICE_MONTHLY'] == '$4'

    def test_all_set_is_on(self, monkeypatch):
        _config, on = self._load(monkeypatch, POLAR_ACCESS_TOKEN='t', POLAR_PRODUCT_ID='p',
                                 POLAR_WEBHOOK_SECRET='s', POLAR_SERVER='sandbox')
        assert on is True

    def test_production_server_is_off(self, monkeypatch):
        _config, on = self._load(monkeypatch, POLAR_ACCESS_TOKEN='t', POLAR_PRODUCT_ID='p',
                                 POLAR_WEBHOOK_SECRET='s', POLAR_SERVER='production')
        assert on is False

    def test_real_client_targets_the_sandbox(self, billing_on, monkeypatch):
        import polar.v2026_10 as sdk
        seen = {}

        class Recorder(sdk.Polar):
            def __init__(self, token, **kwargs):
                seen.update(kwargs, token=token)
                super().__init__(token, **kwargs)

        monkeypatch.setattr(sdk, 'Polar', Recorder)
        with flask_app_module.app.app_context():
            with billing.polar_client():
                pass
        assert seen['environment'] == 'sandbox'
        assert seen['token'] == 'polar_oat_test'
        assert sdk.client.SERVERS['sandbox'] == 'https://sandbox-api.polar.sh'


def test_pricing_links_refunds_next_to_the_button(billing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'REFUND_DAYS', 14)
    body = billing_on.get('/pricing').get_data(as_text=True)
    terms = body[body.index('class="plan-terms"'):]
    terms = terms[:terms.index('</p>')]
    assert 'Full refund within 14 days of a charge, on request: see <a href="/refunds">refunds</a>.' in terms
    assert body.count('href="/refunds"') >= 2


def test_terms_no_longer_say_there_is_no_billing(client):
    body = client.get('/terms').get_data(as_text=True)
    assert 'has no billing' not in body
    assert 'Polar processes the payment' in body
    assert '<a href="/pricing">pricing page</a>' in body
