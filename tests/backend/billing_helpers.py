"""Shared fakes and fixtures for the billing tests (test_billing.py,
test_billing_webhook.py). Polar itself is never called: the fake client
records every call and the fake error classes stand in for the SDK's."""
import types

import pytest

import app as flask_app_module
from models import BillingSubscription, User, db
from utils import billing

PRODUCT = 'prod-monthly-0001'
SECRET = 'polar_whs_test_secret'
ORIGIN = 'https://docist.example'
CHECKOUT_URL = 'https://sandbox.polar.sh/checkout/abc'
PORTAL_URL = 'https://sandbox.polar.sh/portal/xyz'
SETTINGS = ('POLAR_SERVER', 'POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID',
            'POLAR_WEBHOOK_SECRET', 'PRICE_MONTHLY')
ENV_NAMES = ('DOCIST_POLAR_SERVER', 'DOCIST_POLAR_ACCESS_TOKEN', 'DOCIST_POLAR_PRODUCT_ID',
             'DOCIST_POLAR_WEBHOOK_SECRET', 'DOCIST_PRICE_MONTHLY')


def _db(fn):
    with flask_app_module.app.app_context():
        return fn()


def _user(user_id):
    return _db(lambda: db.session.get(User, user_id))


def _add_row(user_id, **fields):
    def _add():
        db.session.add(BillingSubscription(user_id=user_id, **fields))
        db.session.commit()
    _db(_add)


class AlreadyCanceled(Exception):
    """Stands in for the SDK's AlreadyCanceledSubscription (403)."""


class NotFound(Exception):
    """Stands in for the SDK's ResourceNotFound (404)."""


class Locked(Exception):
    """Stands in for the SDK's SubscriptionLocked (409)."""


class Invalid(Exception):
    """Stands in for the SDK's HTTPValidationError (422)."""


class FakePolar:
    """Stands in for the SDK client; records every call. ``fail`` is an
    exception (or exception class) every call raises. ``customers`` maps the
    external ids Polar knows to their customer ids. ``script`` maps a call's
    name to a list of exceptions its next calls raise, one per call, before
    it behaves normally again."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail
        self.known = {}
        self.script = {}
        self.timeouts = []
        self.checkouts = types.SimpleNamespace(create=self._checkout)
        self.customer_sessions = types.SimpleNamespace(create=self._session)
        self.subscriptions = types.SimpleNamespace(revoke=self._revoke)
        self.customers = types.SimpleNamespace(delete_external=self._delete_customer,
                                               get_external=self._get_customer,
                                               create=self._create_customer)

    def __call__(self, timeout=None):
        self.timeouts.append(timeout)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _record(self, name, *args, **kwargs):
        if self.fail is not None:
            raise self.fail
        self.calls.append((name, args, kwargs))
        queued = self.script.get(name)
        if queued:
            raise queued.pop(0)

    def names(self):
        return [name for name, _args, _kwargs in self.calls]

    def _checkout(self, **kwargs):
        self._record('checkout', **kwargs)
        return types.SimpleNamespace(url=CHECKOUT_URL)

    def _session(self, **kwargs):
        self._record('session', **kwargs)
        return types.SimpleNamespace(customer_portal_url=PORTAL_URL)

    def _revoke(self, subscription_id):
        self._record('revoke', subscription_id)
        return types.SimpleNamespace(id=subscription_id, status='canceled')

    def _delete_customer(self, external_id, anonymize=False):
        self._record('delete_customer', external_id, anonymize=anonymize)

    def _get_customer(self, external_id):
        self._record('get_customer', external_id)
        if external_id not in self.known:
            raise NotFound(external_id)
        return types.SimpleNamespace(id=self.known[external_id])

    def _create_customer(self, **kwargs):
        self._record('create_customer', **kwargs)
        customer_id = f"cus_{kwargs['external_id']}"
        self.known[kwargs['external_id']] = customer_id
        return types.SimpleNamespace(id=customer_id)


def _configure(**overrides):
    values = dict(POLAR_SERVER='sandbox', POLAR_ACCESS_TOKEN='polar_oat_test',
                  POLAR_PRODUCT_ID=PRODUCT, POLAR_WEBHOOK_SECRET=SECRET,
                  PRICE_MONTHLY='$4')
    values.update(overrides)
    flask_app_module.app.config.update(values)


@pytest.fixture
def billing_on(client, monkeypatch):
    app = flask_app_module.app
    saved = {key: app.config.get(key) for key in SETTINGS}
    monkeypatch.setenv('DOCIST_BASE_URL', ORIGIN)
    _configure()
    try:
        yield client
    finally:
        app.config.update(saved)


@pytest.fixture
def billing_off(client, monkeypatch):
    """Every billing setting unset, as on a fresh deploy."""
    app = flask_app_module.app
    saved = {key: app.config.get(key) for key in SETTINGS}
    monkeypatch.delenv('DOCIST_BASE_URL', raising=False)
    app.config.update(POLAR_SERVER='sandbox', POLAR_ACCESS_TOKEN='', POLAR_PRODUCT_ID='',
                      POLAR_WEBHOOK_SECRET='', PRICE_MONTHLY='$4')
    try:
        yield client
    finally:
        app.config.update(saved)


@pytest.fixture
def fake_polar(monkeypatch):
    fake = FakePolar()
    monkeypatch.setattr(billing, 'polar_client', fake)
    monkeypatch.setattr(billing, 'sdk_errors', lambda: types.SimpleNamespace(
        AlreadyCanceledSubscription=AlreadyCanceled, ResourceNotFound=NotFound,
        HTTPValidationError=Invalid))
    return fake
