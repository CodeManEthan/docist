"""Polar billing: settings, /pricing, checkout, the customer portal, the
account page's subscription line, and the revoke and customer-delete calls.

Polar itself is never called: ``utils.billing.polar_client`` is replaced by a
fake that records its arguments, and ``utils.billing.sdk_errors`` by fake
error classes. The tests that build the real SDK client skip when polar-sdk
is not installed; they make no request.
"""
import logging
import types
from datetime import datetime, timedelta

import pytest
from flask import Flask

import app as flask_app_module
from models import BillingSubscription, User, db
from utils import billing

from billing_helpers import (  # noqa: F401 (fixtures)
    CHECKOUT_URL, ENV_NAMES, ORIGIN, PORTAL_URL, PRODUCT, SETTINGS, AlreadyCanceled,
    FakePolar, Invalid, Locked, NotFound, _add_row, _configure, _db, _user, billing_off,
    billing_on, fake_polar)


# --------------------------------------------------------------------------
# Settings and when billing is on
# --------------------------------------------------------------------------
class TestSettings:
    def _load(self, monkeypatch, base_url=ORIGIN, **env):
        for key in ENV_NAMES + ('POLAR_SERVER', 'POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID',
                                'POLAR_WEBHOOK_SECRET'):
            monkeypatch.delenv(key, raising=False)
        if base_url is None:
            monkeypatch.delenv('DOCIST_BASE_URL', raising=False)
        else:
            monkeypatch.setenv('DOCIST_BASE_URL', base_url)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        app = Flask('billing-settings')
        billing.init_app(app)
        with app.app_context():
            return app, billing.enabled()

    ALL = dict(DOCIST_POLAR_ACCESS_TOKEN='t', DOCIST_POLAR_PRODUCT_ID='p',
               DOCIST_POLAR_WEBHOOK_SECRET='s')

    def test_unset_is_off_with_sandbox_and_the_default_price(self, monkeypatch):
        app, on = self._load(monkeypatch)
        assert on is False
        assert app.config['POLAR_SERVER'] == 'sandbox'
        assert app.config['PRICE_MONTHLY'] == '$4'

    def test_all_set_is_on_in_the_sandbox(self, monkeypatch):
        app, on = self._load(monkeypatch, **self.ALL)
        assert on is True
        with app.app_context():
            assert billing.server() == 'sandbox'

    def test_production_is_allowed(self, monkeypatch):
        app, on = self._load(monkeypatch, DOCIST_POLAR_SERVER='production', **self.ALL)
        assert on is True
        with app.app_context():
            assert billing.server() == 'production'

    def test_server_value_is_case_and_space_insensitive(self, monkeypatch):
        app, on = self._load(monkeypatch, DOCIST_POLAR_SERVER=' Production ', **self.ALL)
        assert on is True
        with app.app_context():
            assert billing.server() == 'production'

    @pytest.mark.parametrize('value', ['live', 'prod', 'sandbox-api.polar.sh'])
    def test_any_other_server_is_off_with_a_warning(self, monkeypatch, caplog, value):
        with caplog.at_level(logging.WARNING):
            app, on = self._load(monkeypatch, DOCIST_POLAR_SERVER=value, **self.ALL)
        assert on is False
        with app.app_context():
            assert billing.server() is None
        assert any('DOCIST_POLAR_SERVER' in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize('missing', ['DOCIST_POLAR_ACCESS_TOKEN', 'DOCIST_POLAR_PRODUCT_ID',
                                         'DOCIST_POLAR_WEBHOOK_SECRET'])
    def test_off_when_any_polar_setting_is_missing(self, monkeypatch, missing):
        env = {k: v for k, v in self.ALL.items() if k != missing}
        _app, on = self._load(monkeypatch, **env)
        assert on is False

    def test_off_without_a_public_origin(self, monkeypatch):
        _app, on = self._load(monkeypatch, base_url=None, **self.ALL)
        assert on is False

    def test_off_when_the_public_origin_is_refused(self, monkeypatch):
        _app, on = self._load(monkeypatch, base_url='http://docist.example', **self.ALL)
        assert on is False

    def test_the_old_unprefixed_names_do_nothing(self, monkeypatch):
        _app, on = self._load(monkeypatch, POLAR_ACCESS_TOKEN='t', POLAR_PRODUCT_ID='p',
                              POLAR_WEBHOOK_SECRET='s', POLAR_SERVER='sandbox')
        assert on is False

    def test_sandbox_billing_warns_it_belongs_on_a_test_copy(self, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING):
            self._load(monkeypatch, **self.ALL)
        assert any('test copy' in r.getMessage() for r in caplog.records)

    def test_production_billing_logs_no_sandbox_warning(self, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING):
            self._load(monkeypatch, DOCIST_POLAR_SERVER='production', **self.ALL)
        assert not any('test copy' in r.getMessage() for r in caplog.records)

    def test_price_setting(self, monkeypatch):
        app, _on = self._load(monkeypatch, DOCIST_PRICE_MONTHLY=' $5 ')
        assert app.config['PRICE_MONTHLY'] == '$5'

    def test_the_live_app_reads_the_settings_at_start(self):
        config = flask_app_module.app.config
        for key in SETTINGS:
            assert key in config


class TestRealClient:
    """The SDK as installed: the client is built for the right environment.
    Nothing is sent."""

    @pytest.fixture
    def sdk(self):
        return pytest.importorskip('polar.v2026_10')

    @pytest.mark.parametrize('server', ['sandbox', 'production'])
    def test_client_targets_the_configured_environment(self, billing_on, sdk, monkeypatch,
                                                       server):
        seen = {}

        class Recorder(sdk.Polar):
            def __init__(self, token, **kwargs):
                seen.update(kwargs, token=token)
                super().__init__(token, **kwargs)

        monkeypatch.setattr(sdk, 'Polar', Recorder)
        flask_app_module.app.config['POLAR_SERVER'] = server
        with flask_app_module.app.app_context():
            with billing.polar_client():
                pass
        assert seen == {'environment': server, 'timeout': billing.CLIENT_TIMEOUT,
                        'token': 'polar_oat_test'}

    def test_environment_addresses(self, sdk):
        from polar.v2026_10 import client
        assert client.SERVERS == {'sandbox': 'https://sandbox-api.polar.sh',
                                  'production': 'https://api.polar.sh'}

    def test_the_calls_billing_makes_exist(self, sdk):
        names = billing.sdk_errors()
        assert names.AlreadyCanceledSubscription.__name__ == 'AlreadyCanceledSubscription'
        assert names.ResourceNotFound.__name__ == 'ResourceNotFound'
        polar = sdk.Polar('t', environment='sandbox')
        assert names.HTTPValidationError.__name__ == 'HTTPValidationError'
        for service, method in (('checkouts', 'create'), ('customer_sessions', 'create'),
                                ('subscriptions', 'revoke'), ('customers', 'delete_external'),
                                ('customers', 'get_external'), ('customers', 'create')):
            assert callable(getattr(getattr(polar, service), method)), (service, method)

    @pytest.fixture
    def offline(self, sdk, monkeypatch):
        """The real client, answered by ``answers`` instead of the network:
        the SDK's own status-to-error mapping runs; nothing leaves the
        machine."""
        httpx2 = pytest.importorskip('httpx2')
        seen = []
        answers = []

        def handler(request):
            seen.append(request)
            status, body = answers.pop(0)
            return httpx2.Response(status, json=body) if body is not None \
                else httpx2.Response(status)

        class Offline(sdk.Polar):
            def __init__(self, token, **kwargs):
                super().__init__(token, **kwargs)
                real = self._client._client
                self._client._client = httpx2.Client(
                    base_url=real.base_url, headers=real.headers,
                    transport=httpx2.MockTransport(handler))

        monkeypatch.setattr(sdk, 'Polar', Offline)
        return types.SimpleNamespace(seen=seen, answers=answers)

    def _error(self, name):
        return {'error': name, 'detail': name}

    def test_revoke_answers_through_the_real_sdk(self, billing_on, offline):
        from polar.v2026_10 import errors
        offline.answers.extend([
            (403, self._error('AlreadyCanceledSubscription')),
            (404, self._error('ResourceNotFound')),
            (409, self._error('SubscriptionLocked')),
            (500, {'detail': 'boom'}),
        ])
        with flask_app_module.app.app_context():
            assert billing.revoke_subscription('sub_1') == 'already'
            with pytest.raises(errors.ResourceNotFound):
                billing.revoke_subscription('sub_1')
            with pytest.raises(errors.SubscriptionLocked):
                billing.revoke_subscription('sub_1')
            with pytest.raises(Exception):
                billing.revoke_subscription('sub_1')
        request = offline.seen[0]
        assert request.method == 'DELETE'
        assert str(request.url) == 'https://sandbox-api.polar.sh/v1/subscriptions/sub_1'
        assert request.headers['Authorization'] == 'Bearer polar_oat_test'

    def test_customer_delete_answers_through_the_real_sdk(self, billing_on, offline):
        offline.answers.extend([
            (204, None),
            (404, self._error('ResourceNotFound')),
            (500, {'detail': 'boom'}),
        ])
        with flask_app_module.app.app_context():
            assert billing.delete_customer(42) == 'deleted'
            assert billing.delete_customer(42) == 'none'
            with pytest.raises(Exception):
                billing.delete_customer(42)
        request = offline.seen[0]
        assert request.method == 'DELETE'
        assert request.url.path == '/v1/customers/external/42'
        assert request.url.host == 'sandbox-api.polar.sh'

    def test_customer_lookup_and_create_through_the_real_sdk(self, billing_on, offline):
        from polar.v2026_10 import errors
        user = types.SimpleNamespace(id=42, email='payer@x.io')
        offline.answers.extend([
            (404, self._error('ResourceNotFound')),
            (422, {'detail': [{'loc': ['body', 'email'], 'msg': 'taken',
                               'type': 'value_error'}]}),
            (404, self._error('ResourceNotFound')),
        ])
        with flask_app_module.app.app_context():
            with billing.polar_client() as polar:
                with pytest.raises(errors.ResourceNotFound):
                    billing._account_customer_id(polar, user)
        lookup, create, again = offline.seen
        assert (lookup.method, lookup.url.path) == ('GET', '/v1/customers/external/42')
        assert (create.method, create.url.path) == ('POST', '/v1/customers/')
        import json as _json
        assert _json.loads(create.content) == {'email': 'payer@x.io', 'external_id': '42'}
        assert (again.method, again.url.path) == ('GET', '/v1/customers/external/42')

    def test_a_failed_checkout_logs_no_polar_error_text(self, billing_on, offline, make_user,
                                                        login, caplog):
        # Polar's 422 answer to the customer create echoes the email; the
        # route's log line must carry neither it nor any traceback holding it.
        user = make_user(email='payer@x.io')
        offline.answers.extend([
            (404, self._error('ResourceNotFound')),
            (422, {'detail': [{'loc': ['body', 'email'], 'msg': 'payer@x.io is taken',
                               'type': 'value_error', 'input': 'payer@x.io'}]}),
            (404, self._error('ResourceNotFound')),
        ])
        login(billing_on, user)
        with caplog.at_level(logging.INFO):
            response = billing_on.post('/billing/checkout')
        assert response.headers['Location'] == '/pricing'
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert [r.getMessage() for r in errors] == [
            f'Polar checkout for user {user.id} failed: ResourceNotFound (HTTP 404)']
        assert all(r.exc_info is None for r in caplog.records)
        assert not any('payer@x.io' in r.getMessage() for r in caplog.records)

    def test_no_client_while_billing_is_off(self, billing_off):
        with flask_app_module.app.app_context():
            with pytest.raises(billing.BillingUnavailable):
                billing.polar_client()


# --------------------------------------------------------------------------
# Pricing page
# --------------------------------------------------------------------------
PAID_FEATURES = (
    'Unlimited daily operations',
    'Uploads up to 90 MB per request of PDFs and Word files in Merge and Convert',
    'Packet Builder packets up to 90 MB in total',
    "The full Word engine, which keeps a document's layout instead of simplifying its fonts",
)


def _page(client, path='/pricing'):
    response = client.get(path)
    assert response.status_code == 200
    return ' '.join(response.get_data(as_text=True).split())


class TestPricingOff:
    def test_coming_soon_with_no_price_and_no_button(self, billing_off):
        page = _page(billing_off)
        assert 'Coming soon' in page
        assert '$4' not in page
        assert 'a month' not in page
        assert 'action="/billing/checkout"' not in page
        assert 'Subscribe' not in page
        assert 'refund' not in page.lower()

    def test_a_set_price_is_still_not_shown(self, billing_off):
        flask_app_module.app.config['PRICE_MONTHLY'] = '$9'
        page = _page(billing_off)
        assert '$9' not in page

    def test_off_without_the_public_origin_even_when_polar_is_set(self, client, monkeypatch):
        app = flask_app_module.app
        saved = {key: app.config.get(key) for key in SETTINGS}
        monkeypatch.delenv('DOCIST_BASE_URL', raising=False)
        _configure()
        try:
            page = _page(client)
        finally:
            app.config.update(saved)
        assert 'Coming soon' in page and '$4' not in page

    def test_lists_what_paid_gives(self, billing_off):
        page = _page(billing_off)
        for feature in PAID_FEATURES:
            assert feature in page, feature

    def test_free_card_states_the_free_limits(self, billing_off):
        page = _page(billing_off)
        assert '10 operations a day as a guest' in page
        assert '50 a day with a verified account' in page
        assert 'Uploads up to 50 MB per request' in page
        assert 'A4 paper and every OCR language' in page

    def test_paid_user_with_billing_off_sees_coming_soon_too(self, billing_off, make_user,
                                                             login):
        login(billing_off, make_user(plan='monthly'))
        page = _page(billing_off)
        assert 'Coming soon' in page and '$4' not in page


class TestPricingOn:
    def test_shows_the_price(self, billing_on):
        page = _page(billing_on)
        assert '$4 <small>a month</small>' in page
        assert 'Coming soon' not in page
        for feature in PAID_FEATURES:
            assert feature in page, feature

    def test_price_comes_from_the_setting(self, billing_on):
        flask_app_module.app.config['PRICE_MONTHLY'] = '$5'
        assert '$5 <small>a month</small>' in _page(billing_on)

    def test_guest_is_asked_to_sign_in(self, billing_on):
        page = _page(billing_on)
        assert 'href="/login?next=/pricing"' in page
        assert 'Sign in to subscribe' in page
        assert 'action="/billing/checkout"' not in page

    def test_unverified_is_told_to_verify(self, billing_on, make_user, login):
        login(billing_on, make_user(verified=False))
        page = _page(billing_on)
        assert 'Verify your email to subscribe' in page
        assert 'action="/billing/checkout"' not in page

    def test_verified_free_user_gets_the_button_and_the_refund_rule(self, billing_on,
                                                                    make_user, login):
        login(billing_on, make_user())
        page = _page(billing_on)
        assert 'Subscribe for $4 a month' in page
        assert 'action="/billing/checkout"' in page
        rule = page[page.index('id="refund-rule"'):]
        assert 'A full refund within <span data-refund-days>14</span> days of a charge' in rule
        assert 'Cancel anytime' in rule
        assert page.index('action="/billing/checkout"') < page.index('id="refund-rule"')

    def test_lapse_note(self, billing_on):
        page = _page(billing_on)
        assert 'goes back to the free limits and keeps its API keys' in page
        assert 'Polar, the merchant of record' in page

    def test_paid_user_is_pointed_at_account(self, billing_on, make_user, login):
        login(billing_on, make_user(plan='monthly'))
        page = _page(billing_on)
        assert 'action="/billing/checkout"' not in page
        assert "You're on a paid plan" in page

    def test_price_is_escaped(self, billing_on):
        flask_app_module.app.config['PRICE_MONTHLY'] = '<b>$4</b>'
        page = _page(billing_on)
        assert '<b>$4</b>' not in page
        assert '&lt;b&gt;$4&lt;/b&gt;' in page


# --------------------------------------------------------------------------
# Checkout
# --------------------------------------------------------------------------
class TestCheckout:
    def test_creates_the_customer_then_a_checkout_for_it(self, billing_on, fake_polar,
                                                         make_user, login):
        user = make_user(email='payer@x.io')
        login(billing_on, user)
        response = billing_on.post('/billing/checkout')
        assert response.status_code == 303
        assert response.headers['Location'] == CHECKOUT_URL
        assert fake_polar.calls == [
            ('get_customer', (str(user.id),), {}),
            ('create_customer', (), {'email': 'payer@x.io', 'external_id': str(user.id)}),
            ('checkout', (), {
                'products': [PRODUCT],
                'customer_id': f'cus_{user.id}',
                'success_url': f'{ORIGIN}/account?checkout_id={{CHECKOUT_ID}}',
            }),
        ]
        assert _user(user.id).plan == 'free'   # only a webhook changes it

    def test_an_existing_customer_is_reused(self, billing_on, fake_polar, make_user, login):
        user = make_user()
        fake_polar.known[str(user.id)] = 'cus_existing'
        login(billing_on, user)
        assert billing_on.post('/billing/checkout').status_code == 303
        assert fake_polar.names() == ['get_customer', 'checkout']
        assert fake_polar.calls[-1][2]['customer_id'] == 'cus_existing'

    def test_a_create_that_raced_another_finds_its_customer(self, billing_on, fake_polar,
                                                            make_user, login, monkeypatch):
        user = make_user()
        real_create = fake_polar.customers.create

        def raced(**kwargs):
            real_create(**kwargs)      # the other request's create landed first
            raise Invalid('external id already in use')
        monkeypatch.setattr(fake_polar.customers, 'create', raced)
        login(billing_on, user)
        assert billing_on.post('/billing/checkout').status_code == 303
        assert fake_polar.names() == ['get_customer', 'create_customer', 'get_customer',
                                      'checkout']
        assert fake_polar.calls[-1][2]['customer_id'] == f'cus_{user.id}'

    def test_a_refused_create_makes_no_checkout(self, billing_on, fake_polar, make_user,
                                                login):
        # Another Polar customer already has this email: Polar refuses the
        # create, and no customer carries this account's id.
        fake_polar.script['create_customer'] = [Invalid('email in use')]
        login(billing_on, make_user())
        response = billing_on.post('/billing/checkout', follow_redirects=True)
        assert 'Billing isn&#39;t available right now' in response.get_data(as_text=True)
        assert 'checkout' not in fake_polar.names()

    def test_a_failed_lookup_makes_no_checkout(self, billing_on, fake_polar, make_user, login):
        fake_polar.script['get_customer'] = [RuntimeError('timeout')]
        login(billing_on, make_user())
        response = billing_on.post('/billing/checkout')
        assert response.headers['Location'] == '/pricing'
        assert fake_polar.names() == ['get_customer']

    def test_return_link_never_comes_from_the_request_host(self, billing_on, fake_polar,
                                                           make_user, login, monkeypatch):
        monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example/')
        user = make_user()
        with billing_on.session_transaction(base_url='http://evil.example') as sess:
            sess['uid'] = user.id
            sess['epoch'] = user.session_epoch
        response = billing_on.post('/billing/checkout', base_url='http://evil.example')
        assert response.status_code == 303
        assert fake_polar.calls[-1][2]['success_url'] == \
            'https://docist.example/account?checkout_id={CHECKOUT_ID}'

    def test_the_checkout_names_only_the_customer(self, billing_on, fake_polar, make_user,
                                                  login):
        # No email and no external id on the checkout itself: Polar matches a
        # checkout's typed email to a customer before its external id, so the
        # checkout is tied to the account's own customer by that customer's id.
        login(billing_on, make_user())
        billing_on.post('/billing/checkout')
        name, _args, kwargs = fake_polar.calls[-1]
        assert name == 'checkout'
        assert set(kwargs) == {'products', 'customer_id', 'success_url'}

    def test_guest_is_sent_to_sign_in(self, billing_on, fake_polar):
        response = billing_on.post('/billing/checkout')
        assert response.status_code == 302
        assert response.headers['Location'].startswith('/login')
        assert fake_polar.calls == []

    def test_unverified_is_refused(self, billing_on, fake_polar, make_user, login):
        login(billing_on, make_user(verified=False))
        response = billing_on.post('/billing/checkout')
        assert response.headers['Location'] == '/account'
        assert fake_polar.calls == []

    def test_paid_user_cannot_start_a_second_checkout(self, billing_on, fake_polar,
                                                      make_user, login):
        login(billing_on, make_user(plan='monthly'))
        response = billing_on.post('/billing/checkout')
        assert response.headers['Location'] == '/account'
        assert fake_polar.calls == []

    def test_refused_while_billing_is_off(self, billing_off, fake_polar, make_user, login):
        login(billing_off, make_user())
        response = billing_off.post('/billing/checkout')
        assert response.headers['Location'] == '/pricing'
        assert fake_polar.calls == []

    def test_a_polar_failure_is_a_message(self, billing_on, monkeypatch, make_user, login):
        monkeypatch.setattr(billing, 'polar_client', FakePolar(fail=RuntimeError('down')))
        login(billing_on, make_user())
        response = billing_on.post('/billing/checkout', follow_redirects=True)
        assert response.status_code == 200
        assert 'Billing isn&#39;t available right now' in response.get_data(as_text=True)

    def test_needs_the_csrf_token(self, billing_on, fake_polar, make_user, login, csrf_on):
        login(billing_on, make_user())
        response = billing_on.post('/billing/checkout')
        assert response.status_code == 400
        assert fake_polar.calls == []

    def test_return_from_checkout_says_confirming(self, billing_on, make_user, login):
        login(billing_on, make_user())
        page = _page(billing_on, '/account?checkout_id=chk_123')
        assert 'Your payment is being confirmed' in page

    def test_no_confirming_note_once_paid(self, billing_on, make_user, login):
        login(billing_on, make_user(plan='monthly'))
        page = _page(billing_on, '/account?checkout_id=chk_123')
        assert 'being confirmed' not in page


# --------------------------------------------------------------------------
# Customer portal and the account page
# --------------------------------------------------------------------------
T0 = datetime(2026, 12, 1, 12, 0, 0)


class TestPortal:
    def test_opens_a_session_by_user_id(self, billing_on, fake_polar, make_user, login):
        user = make_user()
        _add_row(user.id, polar_subscription_id='sub_1', status='active',
                 current_period_end=T0 + timedelta(days=30))
        login(billing_on, user)
        page = _page(billing_on, '/account')
        assert 'action="/billing/portal"' in page
        assert fake_polar.calls == []          # nothing is created before the click
        response = billing_on.post('/billing/portal')
        assert response.status_code == 303
        assert response.headers['Location'] == PORTAL_URL
        assert fake_polar.calls == [('session', (), {
            'external_customer_id': str(user.id),
            'return_url': f'{ORIGIN}/account',
        })]

    def test_no_button_and_refused_without_a_subscription(self, billing_on, fake_polar,
                                                          make_user, login):
        login(billing_on, make_user())
        assert 'action="/billing/portal"' not in _page(billing_on, '/account')
        response = billing_on.post('/billing/portal')
        assert response.headers['Location'] == '/account'
        assert fake_polar.calls == []

    def test_no_button_while_billing_is_off(self, billing_off, fake_polar, make_user, login):
        user = make_user()
        _add_row(user.id, polar_subscription_id='sub_1', status='active')
        login(billing_off, user)
        assert 'action="/billing/portal"' not in _page(billing_off, '/account')
        response = billing_off.post('/billing/portal')
        assert response.headers['Location'] == '/account'
        assert fake_polar.calls == []

    def test_a_polar_failure_is_a_message(self, billing_on, monkeypatch, make_user, login):
        user = make_user()
        _add_row(user.id, polar_subscription_id='sub_1', status='active')
        monkeypatch.setattr(billing, 'polar_client', FakePolar(fail=RuntimeError('down')))
        login(billing_on, user)
        response = billing_on.post('/billing/portal', follow_redirects=True)
        assert response.status_code == 200
        assert 'Billing isn&#39;t available right now' in response.get_data(as_text=True)

    def test_guest_is_sent_to_sign_in(self, billing_on, fake_polar):
        response = billing_on.post('/billing/portal')
        assert response.headers['Location'].startswith('/login')


class TestAccountLine:
    def _account(self, client, make_user, login, **row):
        user = make_user(plan='monthly')
        if row:
            _add_row(user.id, polar_subscription_id='sub_1', **row)
        login(client, user)
        return _page(client, '/account')

    def test_renews_on(self, billing_on, make_user, login):
        page = self._account(billing_on, make_user, login, status='active',
                             current_period_end=datetime(2027, 1, 1))
        assert 'renews on <strong>2027-01-01</strong>' in page

    def test_ends_on_when_cancelled_at_period_end(self, billing_on, make_user, login):
        page = self._account(billing_on, make_user, login, status='active',
                             cancel_at_period_end=True,
                             current_period_end=datetime(2099, 1, 1))
        assert 'ends on <strong>2099-01-01</strong>' in page
        assert "It won't renew" in page

    def test_ended_on(self, billing_on, make_user, login):
        page = self._account(billing_on, make_user, login, status='revoked',
                             ends_at=datetime(2026, 11, 2))
        assert 'ended on <strong>2026-11-02</strong>' in page

    @pytest.mark.parametrize('status', ['past_due', 'unpaid'])
    def test_payment_failed_says_update_your_card(self, billing_on, make_user, login,
                                                  status):
        page = self._account(billing_on, make_user, login, status=status,
                             current_period_end=datetime(2027, 1, 1))
        assert 'Payment failed: update your card.' in page
        assert 'Your paid plan stays on while Polar retries the card' in page
        assert 'Manage billing' in page
        assert 'renews on' not in page

    def test_payment_failed_without_billing_on_has_no_button(self, billing_off, make_user,
                                                            login):
        page = self._account(billing_off, make_user, login, status='past_due')
        assert 'Payment failed: update your card.' in page
        assert 'Manage billing' not in page

    def test_nothing_without_a_row(self, billing_on, make_user, login):
        page = self._account(billing_on, make_user, login)
        assert 'Subscription:' not in page

    def test_links_pricing(self, billing_off, make_user, login):
        login(billing_off, make_user())
        assert '<a href="/pricing">Pricing</a>' in _page(billing_off, '/account')


class TestRowReading:
    NOW = datetime(2026, 12, 9)

    def _row(self, **fields):
        fields.setdefault('polar_subscription_id', 'sub_1')
        return BillingSubscription(user_id=1, **fields)

    @pytest.mark.parametrize('fields, ended', [
        ({}, True),                                            # no subscription at all
        ({'status': 'revoked'}, True),
        ({'status': 'incomplete_expired'}, True),
        ({'status': 'canceled', 'ends_at': datetime(2026, 12, 1)}, True),
        ({'status': 'canceled', 'current_period_end': datetime(2026, 12, 1)}, True),
        ({'status': 'canceled', 'ends_at': datetime(2027, 1, 1)}, False),
        ({'status': 'canceled'}, False),                       # no end date: may still run
        ({'status': 'active'}, False),
        ({'status': 'trialing'}, False),
        ({'status': 'past_due'}, False),
        ({'status': 'unpaid'}, False),
        ({'status': 'incomplete'}, False),
    ])
    def test_is_ended(self, fields, ended):
        row = self._row(**fields) if fields else None
        assert billing.is_ended(row, now=self.NOW) is ended

    def test_a_row_with_neither_status_nor_id_is_ended(self):
        assert billing.is_ended(BillingSubscription(user_id=1), now=self.NOW) is True

    def test_describe(self):
        end = datetime(2027, 1, 1)
        assert billing.describe(None) == (None, None)
        assert billing.describe(self._row(status='active', current_period_end=end),
                                now=self.NOW) == ('renews', end)
        assert billing.describe(self._row(status='active', cancel_at_period_end=True,
                                          current_period_end=end), now=self.NOW) == ('ends', end)
        assert billing.describe(self._row(status='canceled', ends_at=end),
                                now=self.NOW) == ('ends', end)
        past = datetime(2026, 12, 1)
        assert billing.describe(self._row(status='canceled', ends_at=past),
                                now=self.NOW) == ('ended', past)
        assert billing.describe(self._row(status='revoked', ends_at=past),
                                now=self.NOW) == ('ended', past)

    @pytest.mark.parametrize('status', ['past_due', 'unpaid'])
    def test_describe_a_failed_payment(self, status):
        row = self._row(status=status, current_period_end=datetime(2027, 1, 1))
        assert billing.describe(row, now=self.NOW) == ('payment_failed', None)


# --------------------------------------------------------------------------
# Revoking a subscription and deleting a customer
# --------------------------------------------------------------------------
def _errors(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == 'utils.billing' and r.levelno == logging.ERROR]


class Echoing(Exception):
    """An answer from Polar whose text echoes the account's email."""
    status_code = 422

    def __init__(self):
        super().__init__('Polar API returned an error: 422 - payer@x.io is taken')


class TestLogsKeepPolarsTextOut:
    def _records(self, caplog):
        return [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_failure_names_the_type_and_status_only(self):
        assert billing.failure(Echoing()) == 'Echoing (HTTP 422)'
        assert billing.failure(TimeoutError('https://x/v1/customers/external/42')) == \
            'TimeoutError'

    def test_a_failed_checkout(self, billing_on, fake_polar, make_user, login, caplog):
        fake_polar.fail = Echoing()
        user = make_user(email='payer@x.io')
        login(billing_on, user)
        with caplog.at_level(logging.INFO):
            billing_on.post('/billing/checkout')
        records = self._records(caplog)
        assert [r.getMessage() for r in records] == [
            f'Polar checkout for user {user.id} failed: Echoing (HTTP 422)']
        assert records[0].exc_info is None

    def test_a_failed_portal_session(self, billing_on, fake_polar, make_user, login, caplog):
        user = make_user(email='payer@x.io')
        _add_row(user.id, polar_subscription_id='sub_1', status='active')
        fake_polar.fail = Echoing()
        login(billing_on, user)
        with caplog.at_level(logging.INFO):
            billing_on.post('/billing/portal')
        records = self._records(caplog)
        assert [r.getMessage() for r in records] == [
            f'Polar portal session for user {user.id} failed: Echoing (HTTP 422)']
        assert records[0].exc_info is None

    def test_a_failed_revoke(self, billing_on, fake_polar, caplog):
        fake_polar.fail = Echoing()
        with flask_app_module.app.app_context():
            with pytest.raises(Echoing):
                billing.revoke_subscription('sub_9')
        assert _errors(caplog) == ['Polar revoke of subscription sub_9 failed: Echoing (HTTP 422)']

    def test_a_failed_customer_delete_names_no_user(self, billing_on, fake_polar, caplog):
        fake_polar.fail = Echoing()
        with flask_app_module.app.app_context():
            with pytest.raises(Echoing):
                billing.delete_customer(4242)
        assert _errors(caplog) == [
            "Polar delete of a deleted account's customer failed: Echoing (HTTP 422)"]


class TestRevoke:
    def test_success_is_revoked(self, billing_on, fake_polar):
        with flask_app_module.app.app_context():
            assert billing.revoke_subscription('sub_1') == 'revoked'
        assert fake_polar.calls == [('revoke', ('sub_1',), {})]

    def test_already_cancelled_counts_as_revoked(self, billing_on, fake_polar, caplog):
        fake_polar.fail = AlreadyCanceled()
        with flask_app_module.app.app_context():
            assert billing.revoke_subscription('sub_1') == 'already'
        assert _errors(caplog) == []

    @pytest.mark.parametrize('failure', [NotFound(), Locked(), RuntimeError('network down'),
                                         TimeoutError('slow')])
    def test_every_other_answer_raises_and_logs_the_subscription(self, billing_on, fake_polar,
                                                                 caplog, failure):
        fake_polar.fail = failure
        with flask_app_module.app.app_context():
            with pytest.raises(type(failure)):
                billing.revoke_subscription('sub_9')
        logged = _errors(caplog)
        assert len(logged) == 1 and 'sub_9' in logged[0]

    def test_billing_off_raises_and_logs(self, billing_off, caplog):
        with flask_app_module.app.app_context():
            with pytest.raises(billing.BillingUnavailable):
                billing.revoke_subscription('sub_9')
        assert any('sub_9' in message for message in _errors(caplog))


class TestDeleteCustomer:
    def test_deletes_by_external_id(self, billing_on, fake_polar):
        with flask_app_module.app.app_context():
            assert billing.delete_customer(42) == 'deleted'
        assert fake_polar.calls == [('delete_customer', ('42',), {'anonymize': False})]

    def test_no_such_customer_counts_as_success(self, billing_on, fake_polar, caplog):
        fake_polar.fail = NotFound()
        with flask_app_module.app.app_context():
            assert billing.delete_customer(42) == 'none'
        assert _errors(caplog) == []

    @pytest.mark.parametrize('failure', [RuntimeError('500'), TimeoutError('slow')])
    def test_any_other_answer_raises_and_logs_without_the_user(self, billing_on, fake_polar,
                                                               caplog,
                                                       failure):
        fake_polar.fail = failure
        with flask_app_module.app.app_context():
            with pytest.raises(type(failure)):
                billing.delete_customer(42)
        logged = _errors(caplog)
        assert len(logged) == 1 and '42' not in logged[0]
        assert logged[0].endswith(type(failure).__name__)

    def test_billing_off_raises(self, billing_off):
        with flask_app_module.app.app_context():
            with pytest.raises(billing.BillingUnavailable):
                billing.delete_customer(42)
