"""The connector's authorization flow: consent, codes, tokens, revocation and
the cleanup of sign-in rows (mcp_remote/oauth.py, routes/oauth.py)."""
import base64
import json
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from sqlalchemy import event, func, select

import app as flask_app_module
from mcp_remote import limits, oauth
from models import (OAuthClient, OAuthCode, OAuthGrant, OAuthToken, User, db, hash_token,
                    utcnow)
from utils.cleanup import ConnectorJanitor
from utils.ratelimit import RateLimiter
from utils.retention import CONNECTOR_DELETE_ORDER

app = flask_app_module.app
ISSUER = 'https://docist.example'
RESOURCE = ISSUER + '/mcp'
REDIRECT = 'https://app.example/cb'
FRAME_HEADERS = {
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "frame-ancestors 'none'",
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
}


@pytest.fixture(autouse=True)
def _fresh_limits():
    limits.reset()
    yield
    limits.reset()


@pytest.fixture
def connector(client, monkeypatch):
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', ISSUER)
    return client


@pytest.fixture
def user(connector, make_user, login):
    person = make_user()
    login(connector, person)
    return person


def _db(fn):
    with app.app_context():
        return fn()


def _count(model, *where):
    return _db(lambda: db.session.execute(
        select(func.count()).select_from(model).where(*where)).scalar_one())


def _pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, oauth.s256(verifier)


def _register(client, uris=(REDIRECT,), **meta):
    body = {'client_name': 'Test App', 'redirect_uris': list(uris), **meta}
    resp = client.post('/oauth/register', data=json.dumps(body),
                       content_type='application/json')
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def _params(client_id, challenge, **over):
    params = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': REDIRECT,
              'code_challenge': challenge, 'code_challenge_method': 'S256',
              'state': 'st-1', 'scope': 'docist'}
    params.update(over)
    return {k: v for k, v in params.items() if v is not None}


def _query(resp):
    return {k: v[0] for k, v in parse_qs(urlsplit(resp.headers['Location']).query).items()}


def _allow(client, params, decision='allow'):
    return client.post('/oauth/authorize', data={**params, 'decision': decision})


def _code(client, params):
    resp = _allow(client, params)
    assert resp.status_code == 302, resp.data
    return _query(resp)['code']


def _token(client, auth=None, **form):
    headers = {'Authorization': auth} if auth else {}
    return client.post('/oauth/token', data=form, headers=headers)


def _connect(client, redirect=REDIRECT, reg=None):
    """Register (unless ``reg``), Allow and redeem: (reg, tokens body)."""
    reg = reg or _register(client, uris=(redirect,))
    verifier, challenge = _pkce()
    code = _code(client, _params(reg['client_id'], challenge, redirect_uri=redirect))
    resp = _token(client, grant_type='authorization_code', code=code, redirect_uri=redirect,
                  code_verifier=verifier, client_id=reg['client_id'])
    assert resp.status_code == 200, resp.get_json()
    return reg, resp.get_json()


def _refresh(client, reg, refresh_token, **extra):
    return _token(client, grant_type='refresh_token', refresh_token=refresh_token,
                  client_id=reg['client_id'], **extra)


def _token_row(raw):
    return _db(lambda: db.session.execute(
        select(OAuthToken).where(OAuthToken.token_hash == hash_token(raw))
    ).scalar_one_or_none())


def _location_is_not_a_redirect(resp):
    return resp.status_code >= 400 and 'Location' not in resp.headers


# --- the authorization request: what is never a redirect --------------------------------

def test_an_unknown_client_is_an_error_page(user, connector):
    _, challenge = _pkce()
    resp = connector.get('/oauth/authorize?' + urlencode(_params('nope', challenge)))
    assert _location_is_not_a_redirect(resp)
    assert b'not registered' in resp.data


@pytest.mark.parametrize('sent', [
    'https://evil.example/cb', 'https://app.example/cb/', 'https://app.example/cb?x=1',
    'https://app.example/CB', 'https://app.example:443/cb', 'http://app.example/cb',
    'https://user@app.example/cb', '', None,
])
def test_a_redirect_that_does_not_match_exactly_is_an_error_page(user, connector, sent):
    reg = _register(connector)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge, redirect_uri=sent)
    resp = connector.get('/oauth/authorize?' + urlencode(params))
    assert _location_is_not_a_redirect(resp)
    assert _count(OAuthGrant) == 0
    for name, value in FRAME_HEADERS.items():
        assert resp.headers[name] == value


def test_a_parameter_named_twice_is_refused(user, connector):
    reg = _register(connector)
    _, challenge = _pkce()
    query = urlencode(_params(reg['client_id'], challenge)) + '&client_id=' + reg['client_id']
    assert _location_is_not_a_redirect(connector.get('/oauth/authorize?' + query))
    query = urlencode(_params(reg['client_id'], challenge)) + '&state=again'
    resp = connector.get('/oauth/authorize?' + query)
    assert _location_is_not_a_redirect(resp) and b'given more than once' in resp.data


# --- loopback: only the port may differ ---------------------------------------------------

@pytest.mark.parametrize('registered,sent,ok', [
    ('http://127.0.0.1/cb', 'http://127.0.0.1:53121/cb', True),
    ('http://127.0.0.1:8080/cb', 'http://127.0.0.1:9999/cb', True),
    ('http://localhost/cb', 'http://localhost:3000/cb', True),
    ('http://[::1]/cb', 'http://[::1]:4000/cb', True),
    ('http://127.0.0.1/cb', 'http://localhost:53121/cb', False),
    ('http://127.0.0.1/cb', 'http://127.0.0.1:53121/other', False),
    ('http://127.0.0.1/cb', 'http://127.0.0.1:53121/cb?x=1', False),
    ('http://127.0.0.1/cb', 'http://user@127.0.0.1:53121/cb', False),
    ('https://app.example/cb', 'https://app.example:8443/cb', False),
])
def test_a_loopback_redirect_may_use_another_port(user, connector, registered, sent, ok):
    reg = _register(connector, uris=(registered,))
    _, challenge = _pkce()
    resp = connector.get('/oauth/authorize?' + urlencode(
        _params(reg['client_id'], challenge, redirect_uri=sent)))
    assert (resp.status_code == 200) is ok
    if not ok:
        assert _location_is_not_a_redirect(resp)


def test_the_token_endpoint_wants_the_loopback_redirect_actually_used(user, connector):
    reg = _register(connector, uris=('http://127.0.0.1/cb',))
    verifier, challenge = _pkce()
    used = 'http://127.0.0.1:53121/cb'
    resp = _allow(connector, _params(reg['client_id'], challenge, redirect_uri=used))
    assert resp.headers['Location'].startswith(used + '?')
    code = _query(resp)['code']
    other = _token(connector, grant_type='authorization_code', code=code,
                   redirect_uri='http://127.0.0.1:53122/cb', code_verifier=verifier,
                   client_id=reg['client_id'])
    assert other.status_code == 400 and other.get_json()['error'] == 'invalid_grant'

    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge, redirect_uri=used))
    resp = _token(connector, grant_type='authorization_code', code=code, redirect_uri=used,
                  code_verifier=verifier, client_id=reg['client_id'])
    assert resp.status_code == 200


# --- the authorization request: no error is sent to the app before Allow or Deny ----------

PRE_CONSENT_ERRORS = [
    ({'response_type': 'token'}, 'Only response_type=code'),
    ({'response_type': None}, 'Only response_type=code'),
    ({'code_challenge': None}, 'PKCE is required'),
    ({'code_challenge_method': 'plain'}, 'must be S256'),
    ({'code_challenge_method': None}, 'must be S256'),
    ({'code_challenge': 'short'}, '43 to 128'),
    ({'code_challenge': 'a' * 129}, '43 to 128'),
    ({'code_challenge': '+' * 43}, '43 to 128'),
    ({'resource': 'https://other.example/mcp'}, 'The only resource here'),
    ({'resource': ISSUER}, 'The only resource here'),
    ({'scope': 'docist admin'}, 'scope may name only'),
    ({'client_id': 'nope'}, 'not registered'),
    ({'client_id': None}, 'not registered'),
    ({'redirect_uri': 'https://evil.example/cb'}, "doesn't match"),
    ({'redirect_uri': None}, "doesn't match"),
]


@pytest.mark.parametrize('signed_in', [True, False], ids=['signed-in', 'signed-out'])
@pytest.mark.parametrize('over,says', PRE_CONSENT_ERRORS)
def test_every_error_before_consent_is_a_page_and_never_a_redirect(connector, make_user,
                                                                   login, signed_in, over,
                                                                   says):
    if signed_in:
        login(connector, make_user())
    reg = _register(connector)
    _, challenge = _pkce()
    params = {k: v for k, v in {**_params(reg['client_id'], challenge), **over}.items()
              if v is not None}
    resp = connector.get('/oauth/authorize?' + urlencode(params))
    assert resp.status_code == 400 and 'Location' not in resp.headers
    page = resp.data.decode()
    assert "Can&#39;t connect this app" in page or "Can't connect this app" in page
    assert says.replace("'", '&#39;') in page or says in page
    for name, value in FRAME_HEADERS.items():
        assert resp.headers[name] == value
    assert _count(OAuthGrant) == 0


def test_an_app_registered_to_an_outside_address_is_no_bounce(connector):
    """Anyone can register any https address, so a link to /oauth/authorize
    with a bad request must not send the person there."""
    landing = 'https://evil.example/landing'
    reg = _register(connector, uris=(landing,))
    for over in ({'response_type': 'token'}, {'code_challenge': None},
                 {'scope': 'admin'}, {'response_type': 'code', 'code_challenge_method': 'x'}):
        params = _params(reg['client_id'], 'c' * 43, redirect_uri=landing, **over)
        for method in ('GET', 'POST'):
            resp = connector.open('/oauth/authorize', method=method,
                                  query_string=params if method == 'GET' else None,
                                  data=params if method == 'POST' else None)
            assert 'Location' not in resp.headers, (method, over)
            assert 'evil.example' not in resp.data.decode()


@pytest.mark.parametrize('over', [
    {}, {'resource': RESOURCE}, {'resource': RESOURCE + '/'}, {'scope': None},
    {'scope': 'docist offline_access'}, {'scope': 'offline_access'}, {'state': None},
])
def test_good_requests_reach_the_consent_page(user, connector, over):
    reg = _register(connector)
    _, challenge = _pkce()
    resp = connector.get('/oauth/authorize?' + urlencode(
        _params(reg['client_id'], challenge, **over)))
    assert resp.status_code == 200


def test_a_redirect_uri_with_a_query_keeps_it(user, connector):
    uri = 'https://app.example/cb?tenant=7'
    reg = _register(connector, uris=(uri,))
    _, challenge = _pkce()
    resp = _allow(connector, _params(reg['client_id'], challenge, redirect_uri=uri))
    assert resp.headers['Location'].startswith(uri + '&code=')


# --- sign-in, verification, the consent page --------------------------------------------

def test_signed_out_goes_to_login_and_back(connector, make_user):
    reg = _register(connector)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge)
    resp = connector.get('/oauth/authorize?' + urlencode(params))
    assert resp.status_code == 302
    location = urlsplit(resp.headers['Location'])
    assert location.path == '/login'
    target = parse_qs(location.query)['next'][0]
    assert target.startswith('/oauth/authorize?')
    assert {k: v[0] for k, v in parse_qs(urlsplit(target).query).items()} == params

    make_user(email='b@x.io', password='pw-12345678')
    login = connector.post('/login?next=' + parse_qs(location.query)['next'][0],
                           data={'email': 'b@x.io', 'password': 'pw-12345678',
                                 'next': target})
    assert login.status_code == 302 and login.headers['Location'] == target
    assert connector.get(target).status_code == 200


def test_the_authorize_request_protects_its_registration_before_sign_in(connector):
    reg = _register(connector)
    _, challenge = _pkce()
    connector.get('/oauth/authorize?' + urlencode(_params(reg['client_id'], challenge)))
    stamped = _db(lambda: db.session.execute(select(OAuthClient.last_authorize_at).where(
        OAuthClient.client_id == reg['client_id'])).scalar_one())
    assert stamped is not None


def test_an_unverified_account_cannot_authorize(connector, make_user, login):
    person = make_user(verified=False)
    login(connector, person)
    reg = _register(connector)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge)
    resp = connector.get('/oauth/authorize?' + urlencode(params))
    assert resp.status_code == 403
    assert b'Verify your email first' in resp.data and b'href="/account"' in resp.data
    assert _allow(connector, params).status_code == 403
    assert _count(OAuthGrant) == 0


def test_the_consent_page_says_what_the_app_can_and_cannot_do(user, connector):
    reg = _register(connector, client_name='Claude <b>')
    _, challenge = _pkce()
    resp = connector.get('/oauth/authorize?' + urlencode(_params(reg['client_id'], challenge)))
    page = resp.data.decode()
    assert 'Claude &lt;b&gt;' in page and 'Claude <b>' not in page
    assert 'declared for' in page and 'has not checked' in page
    assert '<strong>app.example</strong>' in page
    for line in ('see your password', 'billing', 'change your account',
                 'see your files anywhere else', 'daily operations'):
        assert line in page
    assert 'fonts.googleapis' not in page and 'fonts.gstatic' not in page
    for name, value in FRAME_HEADERS.items():
        assert resp.headers[name] == value
    assert not any(h.lower().startswith('access-control-') for h in resp.headers.keys())


@pytest.mark.parametrize('uri,shown', [
    ('http://127.0.0.1:8123/cb', '127.0.0.1:8123 (a program on this computer)'),
    ('com.example.app:/cb', 'com.example.app: (an app on this device)'),
    ('https://app.example:8443/cb', 'app.example:8443'),
])
def test_the_consent_page_names_the_full_redirect_host(user, connector, uri, shown):
    reg = _register(connector, uris=(uri,))
    _, challenge = _pkce()
    resp = connector.get('/oauth/authorize?' + urlencode(
        _params(reg['client_id'], challenge, redirect_uri=uri)))
    assert f'<strong>{shown}</strong>' in resp.data.decode()


@pytest.mark.parametrize('registered,ascii_host', [
    ('https://аpp.example/cb', 'xn--pp-6kc.example'),                   # Cyrillic а
    ('https://pаypal.com/cb', 'xn--pypal-4ve.com'),                     # mixed scripts
    ('https://ｃｌａｕｄｅ．ai/cb', 'claude.ai'),                         # fullwidth
])
def test_the_consent_page_and_the_allow_use_the_ascii_host(user, connector, registered,
                                                            ascii_host):
    reg = _register(connector, uris=(registered,))
    stored = reg['redirect_uris'][0]
    assert stored == f'https://{ascii_host}/cb'
    _, challenge = _pkce()
    # The app may send the form it registered or the stored one: both match.
    for sent in (registered, stored):
        params = _params(reg['client_id'], challenge, redirect_uri=sent)
        page = connector.get('/oauth/authorize?' + urlencode(params)).data.decode()
        assert f'<strong>{ascii_host}</strong>' in page
        assert registered == stored or registered.split('/')[2] not in page
        resp = _allow(connector, params)
        assert resp.headers['Location'].startswith(stored + '?code=')


def test_the_token_endpoint_matches_the_redirect_in_either_form(user, connector):
    registered = 'https://аpp.example/cb'
    reg = _register(connector, uris=(registered,))
    for sent in (registered, reg['redirect_uris'][0]):
        verifier, challenge = _pkce()
        code = _code(connector, _params(reg['client_id'], challenge, redirect_uri=registered))
        resp = _token(connector, grant_type='authorization_code', code=code, redirect_uri=sent,
                      code_verifier=verifier, client_id=reg['client_id'])
        assert resp.status_code == 200, resp.get_json()


@pytest.mark.parametrize('stored,shown', [
    ('https://evil.example\\.claude.ai/cb', 'an address Docist no longer accepts'),
    ('https://evil%2Eexample/cb', 'an address Docist no longer accepts'),
    ('https://аpp.example/cb', 'xn--pp-6kc.example'),
])
def test_a_stored_redirect_not_in_the_stored_form_is_never_shown_or_used(user, connector,
                                                                         stored, shown):
    def add():
        db.session.add(OAuthClient(client_id='legacy', name='Legacy',
                                   redirect_uris=json.dumps([stored]), created_at=utcnow()))
        db.session.commit()
    _db(add)
    _, challenge = _pkce()
    params = _params('legacy', challenge, redirect_uri=stored)
    resp = connector.get('/oauth/authorize?' + urlencode(params))
    assert _location_is_not_a_redirect(resp) and 'evil.example' not in resp.data.decode()
    resp = _allow(connector, params)
    assert _location_is_not_a_redirect(resp)
    assert _count(OAuthGrant) == 0
    assert oauth.redirect_host(stored) == shown


def test_consent_is_asked_every_time_and_each_allow_is_its_own_grant(user, connector):
    reg, _ = _connect(connector)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge)
    resp = connector.get('/oauth/authorize?' + urlencode(params))
    assert resp.status_code == 200 and b'Allow' in resp.data
    _code(connector, params)
    assert _count(OAuthGrant, OAuthGrant.user_id == user.id) == 2


# --- Allow and Deny -----------------------------------------------------------------------

def test_allow_makes_a_grant_for_the_signed_in_account_and_approves_the_client(user,
                                                                               connector):
    reg = _register(connector)
    _, challenge = _pkce()
    resp = _allow(connector, _params(reg['client_id'], challenge))
    assert resp.status_code == 302
    query = _query(resp)
    assert query['state'] == 'st-1' and query['iss'] == ISSUER and len(query['code']) >= 43
    for name, value in FRAME_HEADERS.items():
        assert resp.headers[name] == value

    def check():
        grant = db.session.execute(select(OAuthGrant)).scalar_one()
        assert grant.user_id == user.id and grant.resource == RESOURCE
        assert grant.scope == 'docist' and grant.redirect_uri == REDIRECT
        assert grant.client.approved_at is not None and grant.client.last_grant_at is not None
        code = db.session.execute(select(OAuthCode)).scalar_one()
        assert code.code_hash == hash_token(query['code'])   # only the hash is kept
        assert code.code_challenge == challenge and code.redirect_uri == REDIRECT
        assert code.expires_at - code.created_at == timedelta(minutes=5)
    _db(check)


def test_deny_goes_back_with_access_denied_and_makes_nothing(user, connector):
    reg = _register(connector)
    _, challenge = _pkce()
    resp = _allow(connector, _params(reg['client_id'], challenge), decision='deny')
    query = _query(resp)
    assert query['error'] == 'access_denied' and query['state'] == 'st-1'
    assert query['iss'] == ISSUER and 'code' not in query
    assert _count(OAuthGrant) == 0
    assert _count(OAuthClient, OAuthClient.approved_at.is_(None)) == 1


def test_an_account_that_can_no_longer_connect_at_allow_goes_back_with_access_denied(
        user, connector, monkeypatch):
    reg = _register(connector)
    _, challenge = _pkce()

    def refuse(user_id, req, now=None):
        raise oauth.OAuthError('access_denied', 'This account can no longer connect apps.',
                               403)
    monkeypatch.setattr(oauth, 'issue_code', refuse)
    resp = _allow(connector, _params(reg['client_id'], challenge))
    assert resp.status_code == 302 and resp.headers['Location'].startswith(REDIRECT + '?')
    query = _query(resp)
    assert query['error'] == 'access_denied' and query['state'] == 'st-1'
    assert query['iss'] == ISSUER and 'code' not in query


def test_a_decision_other_than_allow_or_deny_is_refused(user, connector):
    reg = _register(connector)
    _, challenge = _pkce()
    for decision in ('', 'yes'):
        resp = _allow(connector, _params(reg['client_id'], challenge), decision=decision)
        assert resp.status_code == 400 and _count(OAuthGrant) == 0


def test_the_post_checks_every_parameter_again(user, connector):
    reg = _register(connector)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge)
    assert connector.get('/oauth/authorize?' + urlencode(params)).status_code == 200
    for changed in ({'redirect_uri': 'https://evil.example/cb'},
                    {'code_challenge_method': 'plain'},
                    {'resource': 'https://other.example/mcp'}):
        for decision in ('allow', 'deny'):
            resp = _allow(connector, {**params, **changed}, decision=decision)
            assert _location_is_not_a_redirect(resp), (changed, decision)
    assert _count(OAuthGrant) == 0


def test_allow_for_a_registration_gone_since_the_page_is_an_error_page(user, connector):
    reg = _register(connector)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge)
    assert connector.get('/oauth/authorize?' + urlencode(params)).status_code == 200

    def evict():
        db.session.execute(OAuthClient.__table__.delete())
        db.session.commit()
    _db(evict)
    assert _location_is_not_a_redirect(_allow(connector, params))
    assert _count(OAuthGrant) == 0


def test_the_grant_goes_to_whoever_is_signed_in_at_the_post(connector, make_user, login):
    first, second = make_user(email='one@x.io'), make_user(email='two@x.io')
    login(connector, first)
    reg = _register(connector)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge)
    assert connector.get('/oauth/authorize?' + urlencode(params)).status_code == 200
    login(connector, second)
    _code(connector, params)
    owner = _db(lambda: db.session.execute(select(OAuthGrant.user_id)).scalar_one())
    assert owner == second.id


def test_consent_needs_the_csrf_token(user, csrf_on):
    app.config['MCP_REMOTE'], app.config['OAUTH_ISSUER'] = True, ISSUER
    reg = _register(csrf_on)
    _, challenge = _pkce()
    params = _params(reg['client_id'], challenge)
    page = csrf_on.get('/oauth/authorize?' + urlencode(params)).data.decode()
    resp = _allow(csrf_on, params)
    assert resp.status_code == 400 and 'Location' not in resp.headers
    assert resp.headers['X-Frame-Options'] == 'DENY'
    assert _count(OAuthGrant) == 0
    token = page.split('name="csrf_token" value="')[1].split('"')[0]
    resp = csrf_on.post('/oauth/authorize', data={**params, 'decision': 'allow',
                                                  'csrf_token': token})
    assert resp.status_code == 302 and 'code' in _query(resp)
    resp = csrf_on.post('/oauth/authorize', data={**params, 'decision': 'deny',
                                                  'csrf_token': 'wrong'})
    assert resp.status_code == 400


def test_the_authorize_limit_answers_with_a_page(connector, monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)
    monkeypatch.setitem(limits._limiters, 'authorize', RateLimiter(2, 600))
    for _ in range(2):
        connector.get('/oauth/authorize')
    resp = connector.get('/oauth/authorize')
    assert resp.status_code == 429 and resp.headers['Retry-After']
    assert resp.mimetype == 'text/html' and b'Too many' in resp.data
    assert resp.headers['X-Frame-Options'] == 'DENY'


# --- at most 20 grants ---------------------------------------------------------------------

def test_the_21st_grant_ends_the_least_recently_used(user, connector):
    reg = _register(connector)
    now = utcnow()

    def seed():
        client = db.session.execute(select(OAuthClient)).scalar_one()
        for n in range(20):
            grant = OAuthGrant(user_id=user.id, client_pk=client.id, redirect_uri=REDIRECT,
                               scope='docist', resource=RESOURCE,
                               last_used_at=now - timedelta(days=n if n != 7 else 25))
            db.session.add(grant)
            db.session.flush()
            db.session.add(OAuthToken(token_hash=f'{n:064d}', kind='refresh',
                                      grant_id=grant.id, resource=RESOURCE, scope='docist',
                                      expires_at=now + timedelta(days=1)))
        db.session.commit()
    _db(seed)
    _, challenge = _pkce()
    _code(connector, _params(reg['client_id'], challenge))
    assert _count(OAuthGrant, OAuthGrant.user_id == user.id) == 20
    assert _db(lambda: db.session.execute(select(OAuthToken).where(
        OAuthToken.token_hash == f'{7:064d}')).first()) is None
    assert _count(OAuthToken) == 19


def test_the_grant_cap_is_per_account(connector, make_user, login):
    first = make_user(email='one@x.io')
    login(connector, first)
    reg = _register(connector)
    for _ in range(3):
        _, challenge = _pkce()
        _code(connector, _params(reg['client_id'], challenge))
    second = make_user(email='two@x.io')
    login(connector, second)
    _, challenge = _pkce()
    _code(connector, _params(reg['client_id'], challenge))
    assert _count(OAuthGrant, OAuthGrant.user_id == first.id) == 3


# --- the code exchange ---------------------------------------------------------------------

def test_a_code_buys_one_pair_of_tokens(user, connector):
    reg = _register(connector)
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    resp = _token(connector, grant_type='authorization_code', code=code,
                  redirect_uri=REDIRECT, code_verifier=verifier, client_id=reg['client_id'])
    body = resp.get_json()
    assert resp.status_code == 200
    assert body['token_type'] == 'Bearer' and body['expires_in'] == 3600
    assert body['scope'] == 'docist'
    assert resp.headers['Cache-Control'] == 'no-store' and resp.headers['Pragma'] == 'no-cache'
    assert resp.headers['Access-Control-Allow-Origin'] == '*'
    access, refresh = _token_row(body['access_token']), _token_row(body['refresh_token'])
    assert access.kind == 'access' and refresh.kind == 'refresh'
    assert access.resource == RESOURCE == refresh.resource
    assert access.expires_at - access.created_at == timedelta(hours=1)
    assert refresh.expires_at - refresh.created_at == timedelta(days=30)
    assert _count(OAuthToken, OAuthToken.token_hash == body['access_token']) == 0


def test_a_reused_code_is_refused_and_ends_what_it_gave(user, connector):
    reg = _register(connector)
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    form = dict(grant_type='authorization_code', code=code, redirect_uri=REDIRECT,
                code_verifier=verifier, client_id=reg['client_id'])
    first = _token(connector, **form).get_json()
    again = _token(connector, **form)
    assert again.status_code == 400 and again.get_json()['error'] == 'invalid_grant'
    assert _token_row(first['access_token']) is None
    assert _token_row(first['refresh_token']) is None
    assert _count(OAuthGrant) == 0 and _count(OAuthCode) == 0
    assert _refresh(connector, reg, first['refresh_token']).status_code == 400


@pytest.mark.parametrize('verifier', [None, '', 'short', 'x' * 129, 'a' * 42 + '!',
                                      secrets.token_urlsafe(48)])
def test_a_missing_malformed_or_wrong_verifier_is_refused_and_spends_the_code(
        user, connector, verifier):
    reg = _register(connector)
    right, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    form = dict(grant_type='authorization_code', code=code, redirect_uri=REDIRECT,
                client_id=reg['client_id'])
    if verifier is not None:
        form['code_verifier'] = verifier
    resp = _token(connector, **form)
    assert resp.status_code == 400 and resp.get_json()['error'] == 'invalid_grant'
    assert _count(OAuthToken) == 0
    resp = _token(connector, **{**form, 'code_verifier': right})
    assert resp.get_json()['error'] == 'invalid_grant'


def test_the_redirect_uri_must_be_sent_and_match_at_the_token_endpoint(user, connector):
    reg = _register(connector, uris=(REDIRECT, 'https://app.example/other'))
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    form = dict(grant_type='authorization_code', code=code, code_verifier=verifier,
                client_id=reg['client_id'])
    assert _token(connector, **form).get_json()['error'] == 'invalid_request'
    resp = _token(connector, **form, redirect_uri='https://app.example/other')
    assert resp.get_json()['error'] == 'invalid_grant' and _count(OAuthToken) == 0


def test_an_expired_code_is_refused_without_ending_the_grant(user, connector):
    reg = _register(connector)
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))

    def expire():
        db.session.execute(OAuthCode.__table__.update().values(
            expires_at=utcnow() - timedelta(seconds=1)))
        db.session.commit()
    _db(expire)
    resp = _token(connector, grant_type='authorization_code', code=code,
                  redirect_uri=REDIRECT, code_verifier=verifier, client_id=reg['client_id'])
    assert resp.get_json()['error'] == 'invalid_grant'
    assert _count(OAuthGrant) == 1 and _count(OAuthToken) == 0


def test_another_clients_code_is_refused_and_left_unspent(user, connector):
    reg, other = _register(connector), _register(connector)
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    form = dict(grant_type='authorization_code', code=code, redirect_uri=REDIRECT,
                code_verifier=verifier)
    resp = _token(connector, **form, client_id=other['client_id'])
    assert resp.get_json()['error'] == 'invalid_grant'
    assert _token(connector, **form, client_id=reg['client_id']).status_code == 200


def test_a_token_request_for_another_resource_is_refused_before_the_code_is_spent(
        user, connector):
    reg = _register(connector)
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    form = dict(grant_type='authorization_code', code=code, redirect_uri=REDIRECT,
                code_verifier=verifier, client_id=reg['client_id'])
    resp = _token(connector, **form, resource='https://other.example/mcp')
    assert resp.get_json()['error'] == 'invalid_target'
    assert _token(connector, **form, resource=RESOURCE).status_code == 200


def test_after_the_mcp_url_changes_codes_and_refresh_tokens_are_refused(user, connector,
                                                                        monkeypatch):
    reg, tokens = _connect(connector)
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', 'https://mcp.docist.example')
    resp = _token(connector, grant_type='authorization_code', code=code,
                  redirect_uri=REDIRECT, code_verifier=verifier, client_id=reg['client_id'])
    assert resp.get_json()['error'] == 'invalid_target'
    resp = _refresh(connector, reg, tokens['refresh_token'])
    assert resp.get_json()['error'] == 'invalid_target'


def test_a_disabled_or_unverified_account_gets_no_tokens(user, connector):
    reg, tokens = _connect(connector)
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))

    def disable():
        db.session.get(User, user.id).disabled = True
        db.session.commit()
    _db(disable)
    resp = _token(connector, grant_type='authorization_code', code=code,
                  redirect_uri=REDIRECT, code_verifier=verifier, client_id=reg['client_id'])
    assert resp.get_json()['error'] == 'invalid_grant'
    resp = _refresh(connector, reg, tokens['refresh_token'])
    assert resp.get_json()['error'] == 'invalid_grant'
    assert _token_row(tokens['refresh_token']).used_at is None   # not spent

    def unverify():
        person = db.session.get(User, user.id)
        person.disabled, person.verified_at = False, None
        db.session.commit()
    _db(unverify)
    assert _refresh(connector, reg, tokens['refresh_token']).status_code == 400


@pytest.mark.parametrize('send', [
    {'content_type': 'application/json', 'data': '{"grant_type": "refresh_token"}'},
    {'query_string': 'grant_type=refresh_token'},
])
def test_the_token_endpoint_takes_only_a_form(connector, send):
    resp = connector.post('/oauth/token', **send)
    assert resp.status_code == 400 and resp.get_json()['error'] == 'invalid_request'
    assert resp.headers['Cache-Control'] == 'no-store'


def test_token_errors_are_rfc_6749_json(user, connector):
    reg, _ = _connect(connector)
    resp = _token(connector, grant_type='password', client_id=reg['client_id'])
    assert resp.get_json()['error'] == 'unsupported_grant_type'
    resp = _token(connector, grant_type='refresh_token', client_id='unknown')
    assert resp.status_code == 401 and resp.get_json()['error'] == 'invalid_client'
    resp = connector.post('/oauth/token', data='grant_type=refresh_token&grant_type=x&'
                          'client_id=' + reg['client_id'],
                          content_type='application/x-www-form-urlencoded')
    assert resp.get_json()['error'] == 'invalid_request'
    resp = _refresh(connector, reg, 'dcr_nothing')
    assert resp.get_json()['error'] == 'invalid_grant'
    assert set(resp.get_json()) == {'error', 'error_description'}


# --- confidential clients -------------------------------------------------------------------

def _basic(client_id, secret):
    return 'Basic ' + base64.b64encode(f'{client_id}:{secret}'.encode()).decode()


@pytest.mark.parametrize('method', ['client_secret_basic', 'client_secret_post'])
def test_a_confidential_client_must_send_its_secret(user, connector, method):
    reg = _register(connector, token_endpoint_auth_method=method)
    secret = reg['client_secret']
    verifier, challenge = _pkce()
    code = _code(connector, _params(reg['client_id'], challenge))
    form = dict(grant_type='authorization_code', code=code, redirect_uri=REDIRECT,
                code_verifier=verifier)
    resp = _token(connector, **form, client_id=reg['client_id'])
    assert resp.status_code == 401 and resp.get_json()['error'] == 'invalid_client'
    resp = _token(connector, auth=_basic(reg['client_id'], 'wrong'), **form)
    assert resp.status_code == 401 and resp.headers['WWW-Authenticate'].startswith('Basic')
    resp = _token(connector, **form, client_id=reg['client_id'], client_secret='wrong')
    assert resp.status_code == 401
    resp = _token(connector, auth=_basic(reg['client_id'], secret), **form,
                  client_secret=secret)
    assert resp.get_json()['error'] == 'invalid_request'
    if method == 'client_secret_basic':
        resp = _token(connector, auth=_basic(reg['client_id'], secret), **form)
    else:
        resp = _token(connector, **form, client_id=reg['client_id'], client_secret=secret)
    assert resp.status_code == 200
    refresh = resp.get_json()['refresh_token']
    assert _refresh(connector, reg, refresh).status_code == 401
    resp = _refresh(connector, reg, refresh, client_secret=secret)
    assert resp.status_code == 200


# --- refresh --------------------------------------------------------------------------------

def test_every_refresh_rotates_both_tokens(user, connector):
    reg, first = _connect(connector)

    def age_grant():
        db.session.execute(OAuthGrant.__table__.update().values(
            last_used_at=utcnow() - timedelta(days=3)))
        db.session.commit()
    _db(age_grant)
    resp = _refresh(connector, reg, first['refresh_token'])
    second = resp.get_json()
    assert resp.status_code == 200 and resp.headers['Cache-Control'] == 'no-store'
    assert second['access_token'] != first['access_token']
    assert second['refresh_token'] != first['refresh_token']
    assert _token_row(first['refresh_token']).used_at is not None
    used = _db(lambda: db.session.execute(select(OAuthGrant.last_used_at)).scalar_one())
    assert utcnow() - used < timedelta(minutes=1)
    assert _refresh(connector, reg, second['refresh_token']).status_code == 200


def test_a_reused_refresh_token_ends_its_grant_and_only_its_grant(user, connector):
    reg, first = _connect(connector)
    _, kept = _connect(connector, reg=reg)
    second = _refresh(connector, reg, first['refresh_token']).get_json()
    resp = _refresh(connector, reg, first['refresh_token'])
    assert resp.status_code == 400 and resp.get_json()['error'] == 'invalid_grant'
    for raw in (second['access_token'], second['refresh_token'], first['access_token']):
        assert _token_row(raw) is None
    assert _count(OAuthGrant) == 1
    assert _refresh(connector, reg, second['refresh_token']).status_code == 400
    assert _refresh(connector, reg, kept['refresh_token']).status_code == 200


def test_an_expired_refresh_token_is_refused_without_ending_the_grant(user, connector):
    reg, tokens = _connect(connector)

    def expire():
        db.session.execute(OAuthToken.__table__.update().where(
            OAuthToken.kind == 'refresh').values(expires_at=utcnow() - timedelta(seconds=1)))
        db.session.commit()
    _db(expire)
    resp = _refresh(connector, reg, tokens['refresh_token'])
    assert resp.get_json()['error'] == 'invalid_grant'
    assert _count(OAuthGrant) == 1


def test_a_refresh_needs_the_same_client(user, connector):
    reg, tokens = _connect(connector)
    other = _register(connector)
    resp = _refresh(connector, other, tokens['refresh_token'])
    assert resp.get_json()['error'] == 'invalid_grant'
    assert _token_row(tokens['refresh_token']).used_at is None
    assert _refresh(connector, reg, tokens['refresh_token']).status_code == 200


def test_an_access_token_is_not_a_refresh_token(user, connector):
    reg, tokens = _connect(connector)
    resp = _refresh(connector, reg, tokens['access_token'])
    assert resp.get_json()['error'] == 'invalid_grant'


@pytest.mark.parametrize('extra,error', [
    ({'scope': 'admin'}, 'invalid_scope'),
    ({'resource': 'https://other.example/mcp'}, 'invalid_target'),
])
def test_a_bad_refresh_request_does_not_spend_the_token(user, connector, extra, error):
    reg, tokens = _connect(connector)
    resp = _refresh(connector, reg, tokens['refresh_token'], **extra)
    assert resp.get_json()['error'] == error
    assert _token_row(tokens['refresh_token']).used_at is None
    resp = _refresh(connector, reg, tokens['refresh_token'], scope='docist offline_access',
                    resource=RESOURCE)
    assert resp.status_code == 200


def test_a_refresh_after_the_grant_ended_is_refused(user, connector):
    reg, tokens = _connect(connector)

    def end():
        assert oauth.end_grants(user.id) == 1
        db.session.commit()
    _db(end)
    assert _refresh(connector, reg, tokens['refresh_token']).get_json()['error'] == \
        'invalid_grant'


def test_the_per_client_token_limit(user, connector, monkeypatch):
    reg, tokens = _connect(connector)
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)
    monkeypatch.setitem(limits._limiters, 'token_client', RateLimiter(1, 60))
    assert _refresh(connector, reg, tokens['refresh_token']).status_code == 200
    resp = _refresh(connector, reg, 'anything')
    assert resp.status_code == 429 and resp.headers['Retry-After']
    assert resp.get_json()['error'] == 'too_many_requests'
    other = _register(connector)
    assert _refresh(connector, other, 'anything').status_code == 400


def test_token_and_revoke_need_no_csrf_token(user, csrf_on):
    app.config['MCP_REMOTE'], app.config['OAUTH_ISSUER'] = True, ISSUER
    app.config['CSRF_ENABLED'] = False
    reg, tokens = _connect(csrf_on)
    app.config['CSRF_ENABLED'] = True
    assert _refresh(csrf_on, reg, tokens['refresh_token']).status_code == 200
    resp = csrf_on.post('/oauth/revoke', data={'token': 'x', 'client_id': reg['client_id']})
    assert resp.status_code == 200


# --- revocation -----------------------------------------------------------------------------

def _revoke(client, reg, raw, **extra):
    return client.post('/oauth/revoke',
                       data={'token': raw, 'client_id': reg['client_id'], **extra})


def test_revoking_a_refresh_token_ends_its_grant(user, connector):
    reg, tokens = _connect(connector)
    _, kept = _connect(connector, reg=reg)
    resp = _revoke(connector, reg, tokens['refresh_token'])
    assert resp.status_code == 200 and resp.headers['Access-Control-Allow-Origin'] == '*'
    assert _token_row(tokens['access_token']) is None
    assert _count(OAuthGrant) == 1
    assert _refresh(connector, reg, kept['refresh_token']).status_code == 200
    client_row = _db(lambda: db.session.execute(select(OAuthClient)).scalar_one())
    assert client_row.last_grant_at is not None


def test_revoking_an_access_token_ends_only_it(user, connector):
    reg, tokens = _connect(connector)
    assert _revoke(connector, reg, tokens['access_token']).status_code == 200
    assert _token_row(tokens['access_token']) is None
    assert _refresh(connector, reg, tokens['refresh_token']).status_code == 200


def test_an_unknown_or_foreign_token_answers_200_and_changes_nothing(user, connector):
    reg, tokens = _connect(connector)
    other = _register(connector)
    assert _revoke(connector, reg, 'dcr_unknown').status_code == 200
    assert _revoke(connector, other, tokens['refresh_token']).status_code == 200
    assert _token_row(tokens['refresh_token']) is not None


def test_revocation_authenticates_the_client(user, connector):
    reg = _register(connector, token_endpoint_auth_method='client_secret_post')
    resp = connector.post('/oauth/revoke', data={'token': 'x', 'client_id': reg['client_id']})
    assert resp.status_code == 401 and resp.get_json()['error'] == 'invalid_client'
    resp = connector.post('/oauth/revoke', data={'token': 'x', 'client_id': 'nobody'})
    assert resp.status_code == 401
    resp = connector.post('/oauth/revoke', data={'client_id': reg['client_id'],
                                                 'client_secret': reg['client_secret']})
    assert resp.status_code == 400 and resp.get_json()['error'] == 'invalid_request'


# --- the janitor ----------------------------------------------------------------------------

def _seed_grant(user_id, client_pk, last_used, created=None, tokens=(), codes=()):
    grant = OAuthGrant(user_id=user_id, client_pk=client_pk, redirect_uri=REDIRECT,
                       scope='docist', resource=RESOURCE, last_used_at=last_used,
                       created_at=created or last_used)
    db.session.add(grant)
    db.session.flush()
    for expires in tokens:
        db.session.add(OAuthToken(token_hash=secrets.token_hex(32), kind='refresh',
                                  grant_id=grant.id, resource=RESOURCE, scope='docist',
                                  expires_at=expires))
    for expires in codes:
        db.session.add(OAuthCode(code_hash=secrets.token_hex(32), grant_id=grant.id,
                                 redirect_uri=REDIRECT, code_challenge='c' * 43,
                                 expires_at=expires))
    return grant


def _approved_client(last_grant, name='x'):
    client = OAuthClient(client_id=secrets.token_hex(8), name=name,
                         redirect_uris=json.dumps([REDIRECT]),
                         created_at=utcnow() - timedelta(days=400),
                         approved_at=utcnow() - timedelta(days=400), last_grant_at=last_grant)
    db.session.add(client)
    db.session.flush()
    return client


def test_the_janitor_deletes_expired_codes_and_tokens_a_day_after_expiry(connector,
                                                                         make_user):
    person = make_user()
    now = utcnow()

    def seed():
        client = _approved_client(now)
        grant = _seed_grant(person.id, client.id, now,
                            tokens=(now - timedelta(days=1, minutes=1),
                                    now - timedelta(hours=23), now + timedelta(days=5)),
                            codes=(now - timedelta(days=2), now - timedelta(hours=1)))
        db.session.commit()
        return grant.id
    grant_id = _db(seed)
    counts = _db(lambda: oauth.sweep(90, now=now))
    assert counts['oauth_tokens'] == 1 and counts['oauth_codes'] == 1
    assert counts['oauth_grants'] == 0
    assert _count(OAuthToken) == 2 and _count(OAuthCode) == 1
    assert _count(OAuthGrant, OAuthGrant.id == grant_id) == 1


def test_the_janitor_disconnects_a_grant_unused_for_30_days(connector, make_user):
    person = make_user()
    now = utcnow()

    def seed():
        client = _approved_client(now - timedelta(days=40))
        idle = _seed_grant(person.id, client.id, now - timedelta(days=30, minutes=1),
                           tokens=(now + timedelta(hours=1),), codes=(now,))
        used = _seed_grant(person.id, client.id, now - timedelta(days=29),
                           created=now - timedelta(days=200),
                           tokens=(now + timedelta(days=1),))
        db.session.commit()
        return idle.id, used.id, client.id
    idle_id, used_id, client_id = _db(seed)
    counts = _db(lambda: oauth.sweep(90, now=now))
    assert counts['oauth_grants'] == 1
    assert _count(OAuthGrant, OAuthGrant.id == idle_id) == 0
    assert _count(OAuthToken, OAuthToken.grant_id == idle_id) == 0
    assert _count(OAuthGrant, OAuthGrant.id == used_id) == 1
    stamped = _db(lambda: db.session.get(OAuthClient, client_id).last_grant_at)
    assert stamped == now


def test_the_janitor_deletes_an_allow_whose_code_was_never_redeemed(connector, make_user):
    person = make_user()
    now = utcnow()

    def seed():
        client = _approved_client(now)
        old = _seed_grant(person.id, client.id, now - timedelta(days=2),
                          codes=(now - timedelta(days=2) + timedelta(minutes=5),))
        fresh = _seed_grant(person.id, client.id, now - timedelta(minutes=1),
                            codes=(now + timedelta(minutes=4),))
        db.session.commit()
        return old.id, fresh.id
    old_id, fresh_id = _db(seed)
    _db(lambda: oauth.sweep(90, now=now))
    assert _count(OAuthGrant, OAuthGrant.id == old_id) == 0
    assert _count(OAuthGrant, OAuthGrant.id == fresh_id) == 1


@pytest.mark.parametrize('days,ago,has_grant,kept', [
    (90, 91, False, False),
    (90, 89, False, True),
    (90, 200, True, True),
    (0, 400, False, True),
    (30, 31, False, False),
])
def test_the_janitor_deletes_clients_with_no_live_grant_after_the_retention_days(
        connector, make_user, days, ago, has_grant, kept):
    person = make_user()
    now = utcnow()

    def seed():
        client = _approved_client(now - timedelta(days=ago))
        if has_grant:
            _seed_grant(person.id, client.id, now - timedelta(days=1),
                        tokens=(now + timedelta(days=1),))
        db.session.commit()
        return client.id
    client_id = _db(seed)
    _db(lambda: oauth.sweep(days, now=now))
    assert (_count(OAuthClient, OAuthClient.id == client_id) == 1) is kept


def test_the_janitor_deletes_in_the_connector_order(connector, make_user):
    person = make_user()
    now = utcnow()

    def seed():
        client = _approved_client(now - timedelta(days=100))
        _seed_grant(person.id, _approved_client(now).id, now - timedelta(days=31),
                    tokens=(now - timedelta(days=3),), codes=(now - timedelta(days=3),))
        db.session.add(OAuthClient(client_id='unapproved', name='u', redirect_uris='[]',
                                   created_at=now - timedelta(days=2)))
        db.session.commit()
        return client.id
    _db(seed)
    seen = []

    def record(conn, cursor, statement, params, context, executemany):
        words = statement.split()
        if words[:2] == ['DELETE', 'FROM']:
            seen.append(words[2])

    with app.app_context():
        engine = db.engine
        event.listen(engine, 'before_cursor_execute', record)
        try:
            counts = oauth.sweep(90, now=now)
        finally:
            event.remove(engine, 'before_cursor_execute', record)
    assert all(counts.values()), counts
    order = [CONNECTOR_DELETE_ORDER.index(name) for name in seen]
    # The sign-in's janitor keeps to the sign-in tables; /files has its own.
    assert order == sorted(order)
    assert set(seen) == set(CONNECTOR_DELETE_ORDER) - {'connector_files'}


def test_the_janitor_runs_the_whole_sweep_with_the_retention_setting(connector, make_user,
                                                                     monkeypatch):
    monkeypatch.setitem(app.config, 'DATA_RETENTION_DAYS', 0)
    now = utcnow()

    def seed():
        _approved_client(now - timedelta(days=400))
        db.session.add(OAuthClient(client_id='unapproved', name='u', redirect_uris='[]',
                                   created_at=now - timedelta(days=2)))
        db.session.commit()
    _db(seed)

    class Log:
        def info(self, *args):
            pass

        def exception(self, *args):
            raise AssertionError(args)

    janitor = ConnectorJanitor(interval=600)
    assert _db(lambda: janitor.maybe_sweep(app.config, Log(), now=1000.0)) == 1
    assert _count(OAuthClient) == 1
