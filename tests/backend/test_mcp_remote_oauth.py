"""Docist as the OAuth 2.1 authorization server for its MCP endpoint.

Registration, the consent page, PKCE, codes, refresh-token rotation and reuse,
resource indicators and audience checks, expiry, revocation, disconnecting an
app, and the throttles. The whole flow through a real client is in
integrations/mcp/tests/test_remote_e2e.py.
"""
import base64
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

import app as flask_app_module
from mcp_remote import oauth
from models import OAuthClient, OAuthCode, OAuthGrant, OAuthToken, User, db, hash_token, utcnow

from mcp_remote_helpers import (PUBLIC, REDIRECT, RESOURCE, approve, authorize_params,
                                connect, expire_tokens, pkce, register, rpc, sign_in,
                                sign_out, token_request)

app = flask_app_module.app


def _query(response):
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers['Location']).query).items()}


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------
def test_register_public_client(remote):
    body = register(remote)
    assert body['token_endpoint_auth_method'] == 'none'
    assert 'client_secret' not in body
    assert body['redirect_uris'] == [REDIRECT]
    assert body['grant_types'] == ['authorization_code', 'refresh_token']


def test_register_confidential_client_secret_stored_as_hash(remote):
    body = register(remote, token_endpoint_auth_method='client_secret_post')
    secret = body['client_secret']
    with app.app_context():
        client = db.session.execute(db.select(OAuthClient)).scalar_one()
        assert client.secret_hash == hash_token(secret)
        assert secret not in (client.redirect_uris + client.name)


@pytest.mark.parametrize('uri', [
    'http://example.com/cb',          # plain http off the loopback host
    'https://example.com/cb#frag',    # a fragment
    'javascript:alert(1)',
    'data:text/html,hi',
    'file:///etc/passwd',
    '/relative/cb',
    'https://exa mple.com/cb',
])
def test_register_refuses_bad_redirect_uris(remote, uri):
    response = remote.post('/oauth/register', json={'redirect_uris': [uri],
                                                    'token_endpoint_auth_method': 'none'})
    assert response.status_code == 400
    assert response.get_json()['error'] == 'invalid_redirect_uri'


@pytest.mark.parametrize('uri', ['https://claude.ai/api/mcp/auth_callback',
                                 'http://127.0.0.1:33418/callback',
                                 'http://localhost:6274/oauth/callback',
                                 'cursor://anysphere.cursor-mcp/oauth/callback'])
def test_register_accepts_usual_redirect_uris(remote, uri):
    assert register(remote, redirect_uris=[uri])['redirect_uris'] == [uri]


@pytest.mark.parametrize('meta', [
    {'redirect_uris': []},
    {'redirect_uris': [REDIRECT], 'grant_types': ['client_credentials']},
    {'redirect_uris': [REDIRECT], 'response_types': ['token']},
    {'redirect_uris': [REDIRECT], 'token_endpoint_auth_method': 'private_key_jwt'},
    {'redirect_uris': [REDIRECT], 'scope': 'admin'},
])
def test_register_refuses_bad_metadata(remote, meta):
    response = remote.post('/oauth/register', json=meta)
    assert response.status_code == 400
    assert response.get_json()['error'] in ('invalid_client_metadata', 'invalid_redirect_uri')


def test_register_is_throttled_per_ip(remote):
    app.config['OAUTH_THROTTLE_FORCE'] = True
    meta = {'redirect_uris': [REDIRECT], 'token_endpoint_auth_method': 'none'}
    codes = [remote.post('/oauth/register', json=meta).status_code for _ in range(31)]
    assert codes[:30] == [201] * 30
    assert codes[30] == 429


def test_client_name_is_cleaned(remote):
    body = register(remote, client_name='  Evil‮\nApp  ' + 'x' * 300)
    assert '\n' not in body['client_name'] and '‮' not in body['client_name']
    assert len(body['client_name']) <= 100


# --------------------------------------------------------------------------
# The consent page
# --------------------------------------------------------------------------
def test_signed_out_person_is_sent_to_login_and_back(remote):
    reg = register(remote)
    _verifier, challenge = pkce()
    response = remote.get('/oauth/authorize',
                          query_string=authorize_params(reg['client_id'], challenge))
    assert response.status_code == 302
    location = response.headers['Location']
    assert location.startswith('/login?next=')
    next_target = parse_qs(urlsplit(location).query)['next'][0]
    assert next_target.startswith('/oauth/authorize?')
    assert reg['client_id'] in next_target


def test_consent_page_names_the_app_and_cannot_be_framed(remote, make_user):
    user = make_user()
    reg = register(remote, client_name='Claude <script>')
    _verifier, challenge = pkce()
    sign_in(remote, user)
    response = remote.get('/oauth/authorize',
                          query_string=authorize_params(reg['client_id'], challenge))
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'Connect Claude &lt;script&gt; to Docist?' in page
    assert 'localhost' in page                      # where it sends you back
    assert 'daily operations' in page
    assert response.headers['X-Frame-Options'] == 'DENY'
    assert "frame-ancestors 'none'" in response.headers['Content-Security-Policy']


def test_consent_post_needs_csrf(remote, make_user, csrf_on):
    user = make_user()
    reg = register(remote)
    _verifier, challenge = pkce()
    sign_in(remote, user)
    response = remote.post('/oauth/authorize', data={
        **authorize_params(reg['client_id'], challenge), 'decision': 'allow'})
    assert response.status_code == 400
    with app.app_context():
        assert db.session.execute(db.select(OAuthGrant)).first() is None


def test_unverified_account_cannot_connect(remote, make_user):
    user = make_user(verified=False)
    reg = register(remote)
    _verifier, challenge = pkce()
    sign_in(remote, user)
    response = remote.get('/oauth/authorize',
                          query_string=authorize_params(reg['client_id'], challenge))
    assert response.status_code == 403


def test_deny_goes_back_with_access_denied(remote, make_user):
    user = make_user()
    reg = register(remote)
    _verifier, challenge = pkce()
    sign_in(remote, user)
    response = remote.post('/oauth/authorize', data={
        **authorize_params(reg['client_id'], challenge), 'decision': 'deny',
        'csrf_token': 'test-csrf'})
    query = _query(response)
    assert query['error'] == 'access_denied' and query['state'] == 'xyz'
    assert query['iss'] == PUBLIC


def test_allow_returns_code_state_and_issuer(remote, make_user):
    user = make_user()
    reg = register(remote)
    _verifier, challenge = pkce()
    query = approve(remote, user, reg['client_id'], challenge)
    assert query['state'] == 'xyz' and query['iss'] == PUBLIC and query['code']
    with app.app_context():
        code = db.session.execute(db.select(OAuthCode)).scalar_one()
        assert code.code_hash == hash_token(query['code'])   # only the hash is kept


def test_redirect_uri_mismatch_is_an_error_page_never_a_redirect(remote, make_user):
    user = make_user()
    reg = register(remote)
    _verifier, challenge = pkce()
    sign_in(remote, user)
    for uri in (REDIRECT + '/', REDIRECT + '?x=1', 'http://localhost:7778/callback',
                'https://attacker.example/cb'):
        response = remote.get('/oauth/authorize', query_string=authorize_params(
            reg['client_id'], challenge, redirect_uri=uri))
        assert response.status_code == 400
        assert 'Location' not in response.headers


def test_unknown_client_is_an_error_page(remote, make_user):
    sign_in(remote, make_user())
    _verifier, challenge = pkce()
    response = remote.get('/oauth/authorize',
                          query_string=authorize_params('nope', challenge))
    assert response.status_code == 400 and 'Location' not in response.headers


@pytest.mark.parametrize('overrides, error', [
    ({'code_challenge': None}, 'invalid_request'),
    ({'code_challenge_method': None}, 'invalid_request'),
    ({'code_challenge_method': 'plain'}, 'invalid_request'),
    ({'code_challenge': 'short'}, 'invalid_request'),
    ({'response_type': 'token'}, 'unsupported_response_type'),
    ({'resource': 'https://other.example/mcp'}, 'invalid_target'),
    ({'resource': PUBLIC}, 'invalid_target'),
    ({'scope': 'docist admin'}, 'invalid_scope'),
])
def test_bad_authorization_requests_go_back_with_an_error(remote, make_user, overrides, error):
    user = make_user()
    reg = register(remote)
    _verifier, challenge = pkce()
    sign_in(remote, user)
    response = remote.get('/oauth/authorize', query_string=authorize_params(
        reg['client_id'], challenge, **overrides))
    assert response.status_code == 302
    query = _query(response)
    assert query['error'] == error and query['state'] == 'xyz'
    assert response.headers['Location'].startswith(REDIRECT + '?')


def test_resource_matches_case_insensitively_and_without_trailing_slash(remote, make_user):
    user = make_user()
    reg = register(remote)
    verifier, challenge = pkce()
    query = approve(remote, user, reg['client_id'], challenge,
                    resource='HTTPS://Docist.Example/mcp/')
    tokens = token_request(remote, grant_type='authorization_code', code=query['code'],
                           code_verifier=verifier, redirect_uri=REDIRECT,
                           client_id=reg['client_id']).get_json()
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 200


def test_offline_access_scope_is_accepted(remote, make_user):
    user = make_user()
    reg = register(remote)
    _verifier, challenge = pkce()
    assert approve(remote, user, reg['client_id'], challenge,
                   scope='docist offline_access')['code']


def test_authorize_is_throttled(remote, make_user):
    app.config['OAUTH_THROTTLE_FORCE'] = True
    reg = register(remote)
    _verifier, challenge = pkce()
    params = authorize_params(reg['client_id'], challenge)
    codes = [remote.get('/oauth/authorize', query_string=params).status_code
             for _ in range(61)]
    assert codes[-1] == 429 and 429 not in codes[:60]


# --------------------------------------------------------------------------
# The token endpoint
# --------------------------------------------------------------------------
def _code(remote, user, reg=None, **overrides):
    reg = reg or register(remote)
    verifier, challenge = pkce()
    query = approve(remote, user, reg['client_id'], challenge, **overrides)
    sign_out(remote)
    return reg, verifier, query['code']


def _exchange(remote, reg, verifier, code, **extra):
    form = {'grant_type': 'authorization_code', 'code': code, 'code_verifier': verifier,
            'redirect_uri': REDIRECT, 'client_id': reg['client_id'], 'resource': RESOURCE}
    form.update(extra)
    return token_request(remote, **{k: v for k, v in form.items() if v is not None})


def test_code_exchange(remote, make_user):
    reg, verifier, code = _code(remote, make_user())
    response = _exchange(remote, reg, verifier, code)
    assert response.status_code == 200
    body = response.get_json()
    assert body['token_type'] == 'Bearer' and body['expires_in'] == 3600
    assert body['access_token'].startswith('dmcp_at_')
    assert body['refresh_token'].startswith('dmcp_rt_')
    assert response.headers['Cache-Control'] == 'no-store'
    with app.app_context():
        hashes = {t.token_hash for t in db.session.execute(db.select(OAuthToken)).scalars()}
    assert hashes == {hash_token(body['access_token']), hash_token(body['refresh_token'])}


@pytest.mark.parametrize('verifier', [None, 'x' * 43, 'too-short'])
def test_pkce_missing_or_wrong_is_refused(remote, make_user, verifier):
    reg, _right, code = _code(remote, make_user())
    response = _exchange(remote, reg, verifier, code)
    assert response.status_code == 400
    assert response.get_json()['error'] == 'invalid_grant'


def test_wrong_pkce_spends_the_code(remote, make_user):
    reg, right, code = _code(remote, make_user())
    assert _exchange(remote, reg, 'y' * 43, code).status_code == 400
    assert _exchange(remote, reg, right, code).status_code == 400


def test_reused_code_is_refused_and_revokes_what_it_gave(remote, make_user):
    reg, verifier, code = _code(remote, make_user())
    first = _exchange(remote, reg, verifier, code).get_json()
    assert rpc(remote, first['access_token'], 'tools/list').status_code == 200
    second = _exchange(remote, reg, verifier, code)
    assert second.status_code == 400 and second.get_json()['error'] == 'invalid_grant'
    assert rpc(remote, first['access_token'], 'tools/list').status_code == 401
    refresh = token_request(remote, grant_type='refresh_token',
                            refresh_token=first['refresh_token'], client_id=reg['client_id'])
    assert refresh.status_code == 400


def test_expired_code_is_refused(remote, make_user):
    reg, verifier, code = _code(remote, make_user())
    with app.app_context():
        db.session.execute(db.update(OAuthCode).values(expires_at=utcnow() - timedelta(1)))
        db.session.commit()
    assert _exchange(remote, reg, verifier, code).get_json()['error'] == 'invalid_grant'


def test_code_redirect_uri_must_match(remote, make_user):
    reg, verifier, code = _code(remote, make_user())
    response = _exchange(remote, reg, verifier, code, redirect_uri=REDIRECT + 'x')
    assert response.get_json()['error'] == 'invalid_grant'


def test_code_is_bound_to_its_client(remote, make_user):
    reg, verifier, code = _code(remote, make_user())
    other = register(remote)
    response = _exchange(remote, other, verifier, code)
    assert response.get_json()['error'] == 'invalid_grant'


def test_token_request_for_another_resource_is_refused(remote, make_user):
    reg, verifier, code = _code(remote, make_user())
    response = _exchange(remote, reg, verifier, code, resource='https://other.example/mcp')
    assert response.status_code == 400
    assert response.get_json()['error'] == 'invalid_target'


def test_confidential_client_must_authenticate(remote, make_user):
    user = make_user()
    reg = register(remote, token_endpoint_auth_method='client_secret_basic')
    for secret, status in (('wrong', 401), (None, 401)):
        reg2, verifier, code = _code(remote, user, reg=reg)
        form = {'grant_type': 'authorization_code', 'code': code, 'code_verifier': verifier,
                'redirect_uri': REDIRECT, 'client_id': reg['client_id']}
        if secret:
            form['client_secret'] = secret
        response = token_request(remote, **form)
        assert response.status_code == status
        assert response.get_json()['error'] == 'invalid_client'
    _reg, verifier, code = _code(remote, user, reg=reg)
    basic = base64.b64encode(f"{reg['client_id']}:{reg['client_secret']}".encode()).decode()
    response = remote.post('/oauth/token', data={
        'grant_type': 'authorization_code', 'code': code, 'code_verifier': verifier,
        'redirect_uri': REDIRECT}, headers={'Authorization': f'Basic {basic}'})
    assert response.status_code == 200


def test_unknown_grant_type(remote):
    reg = register(remote)
    response = token_request(remote, grant_type='password', client_id=reg['client_id'])
    assert response.get_json()['error'] == 'unsupported_grant_type'


def test_token_endpoint_throttled_per_client(remote):
    app.config['OAUTH_THROTTLE_FORCE'] = True
    reg = register(remote)
    codes = [token_request(remote, grant_type='authorization_code', code='x',
                           client_id=reg['client_id']).status_code for _ in range(61)]
    assert codes[-1] == 429 and 429 not in codes[:60]


# --------------------------------------------------------------------------
# Refresh tokens
# --------------------------------------------------------------------------
def test_refresh_rotates(remote, make_user):
    reg, tokens = connect(remote, make_user())
    response = token_request(remote, grant_type='refresh_token',
                             refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert response.status_code == 200
    fresh = response.get_json()
    assert fresh['refresh_token'] != tokens['refresh_token']
    assert fresh['access_token'] != tokens['access_token']
    assert rpc(remote, fresh['access_token'], 'tools/list').status_code == 200
    # The old access token still lives out its hour: rotation is of the
    # refresh token.
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 200


def test_reused_refresh_token_revokes_the_whole_family(remote, make_user):
    reg, tokens = connect(remote, make_user())
    fresh = token_request(remote, grant_type='refresh_token',
                          refresh_token=tokens['refresh_token'],
                          client_id=reg['client_id']).get_json()
    again = token_request(remote, grant_type='refresh_token',
                          refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert again.status_code == 400 and again.get_json()['error'] == 'invalid_grant'
    for access in (tokens['access_token'], fresh['access_token']):
        assert rpc(remote, access, 'tools/list').status_code == 401
    newest = token_request(remote, grant_type='refresh_token',
                           refresh_token=fresh['refresh_token'], client_id=reg['client_id'])
    assert newest.status_code == 400


def test_reuse_revokes_only_that_family(remote, make_user):
    user = make_user()
    reg, first = connect(remote, user)
    _reg, second = connect(remote, user, registration=reg)
    token_request(remote, grant_type='refresh_token', refresh_token=first['refresh_token'],
                  client_id=reg['client_id'])
    token_request(remote, grant_type='refresh_token', refresh_token=first['refresh_token'],
                  client_id=reg['client_id'])
    assert rpc(remote, second['access_token'], 'tools/list').status_code == 200


def test_refresh_token_is_bound_to_its_client(remote, make_user):
    reg, tokens = connect(remote, make_user())
    other = register(remote)
    response = token_request(remote, grant_type='refresh_token',
                             refresh_token=tokens['refresh_token'], client_id=other['client_id'])
    assert response.get_json()['error'] == 'invalid_grant'
    ok = token_request(remote, grant_type='refresh_token',
                       refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert ok.status_code == 200      # the stranger's attempt didn't spend it


def test_refresh_for_another_resource_is_refused_and_not_spent(remote, make_user):
    reg, tokens = connect(remote, make_user())
    bad = token_request(remote, grant_type='refresh_token', refresh_token=tokens['refresh_token'],
                        client_id=reg['client_id'], resource='https://other.example/mcp')
    assert bad.get_json()['error'] == 'invalid_target'
    good = token_request(remote, grant_type='refresh_token',
                         refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert good.status_code == 200


def test_expired_refresh_token_is_refused(remote, make_user):
    reg, tokens = connect(remote, make_user())
    expire_tokens('refresh')
    response = token_request(remote, grant_type='refresh_token',
                             refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert response.get_json()['error'] == 'invalid_grant'


# --------------------------------------------------------------------------
# Bearer tokens at /mcp
# --------------------------------------------------------------------------
def test_expired_access_token_is_refused(remote, make_user):
    _reg, tokens = connect(remote, make_user())
    expire_tokens('access')
    response = rpc(remote, tokens['access_token'], 'tools/list')
    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers['WWW-Authenticate']
    assert 'expired' in response.headers['WWW-Authenticate']


def test_token_for_another_resource_is_refused(remote, make_user):
    _reg, tokens = connect(remote, make_user())
    with app.app_context():
        db.session.execute(db.update(OAuthToken).values(audience='https://other.example/mcp'))
        db.session.commit()
    response = rpc(remote, tokens['access_token'], 'tools/list')
    assert response.status_code == 401
    assert 'not issued for this server' in response.headers['WWW-Authenticate']


def test_token_stops_working_when_the_public_url_changes(remote, make_user):
    _reg, tokens = connect(remote, make_user())
    app.config['PUBLIC_BASE_URL'] = 'https://new.example'
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 401


def test_refresh_token_is_not_an_access_token(remote, make_user):
    _reg, tokens = connect(remote, make_user())
    assert rpc(remote, tokens['refresh_token'], 'tools/list').status_code == 401


def test_api_key_is_not_accepted_at_mcp_nor_token_at_api(remote, make_user):
    user = make_user()
    _reg, tokens = connect(remote, user)
    with app.app_context():
        from models import ApiKey
        raw, _key = ApiKey.issue(db.session.get(User, user.id), 'k')
        db.session.commit()
    assert rpc(remote, raw, 'tools/list').status_code == 401
    response = remote.post('/api/v1/print/booklet',
                           headers={'Authorization': f"Bearer {tokens['access_token']}"})
    assert response.status_code == 401


def test_disabled_user_tokens_are_refused(remote, make_user):
    user = make_user()
    reg, tokens = connect(remote, user)
    with app.app_context():
        db.session.get(User, user.id).disabled = True
        db.session.commit()
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 401
    refresh = token_request(remote, grant_type='refresh_token',
                            refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert refresh.status_code == 400


def test_password_reset_disconnects_every_app(remote, make_user):
    user = make_user()
    _reg, tokens = connect(remote, user)
    with app.app_context():
        from models import EmailToken
        raw = EmailToken.issue(db.session.get(User, user.id), 'reset')
        db.session.commit()
    response = remote.post(f'/reset/{raw}', data={'password': 'new-pass-123',
                                                  'confirm': 'new-pass-123'})
    assert response.status_code == 302
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 401


# --------------------------------------------------------------------------
# Revocation and disconnecting
# --------------------------------------------------------------------------
def test_revoking_the_refresh_token_ends_the_grant(remote, make_user):
    reg, tokens = connect(remote, make_user())
    response = remote.post('/oauth/revoke', data={'token': tokens['refresh_token'],
                                                  'client_id': reg['client_id']})
    assert response.status_code == 200
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 401


def test_revoking_an_access_token_ends_only_it(remote, make_user):
    reg, tokens = connect(remote, make_user())
    remote.post('/oauth/revoke', data={'token': tokens['access_token'],
                                       'client_id': reg['client_id']})
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 401
    refresh = token_request(remote, grant_type='refresh_token',
                            refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert refresh.status_code == 200


def test_another_client_cannot_revoke(remote, make_user):
    _reg, tokens = connect(remote, make_user())
    other = register(remote)
    response = remote.post('/oauth/revoke', data={'token': tokens['refresh_token'],
                                                  'client_id': other['client_id']})
    assert response.status_code == 200     # RFC 7009: the same answer either way
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 200


def test_account_lists_and_disconnects_apps(remote, make_user):
    user = make_user()
    reg, tokens = connect(remote, user)
    sign_in(remote, user)
    page = remote.get('/account').get_data(as_text=True)
    assert 'Connected apps' in page and 'Test Assistant' in page
    with app.app_context():
        client_pk = db.session.execute(db.select(OAuthClient.id)).scalar_one()
    response = remote.post(f'/account/apps/{client_pk}/disconnect',
                           data={'csrf_token': 'test-csrf'})
    assert response.status_code == 302
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 401
    refresh = token_request(remote, grant_type='refresh_token',
                            refresh_token=tokens['refresh_token'], client_id=reg['client_id'])
    assert refresh.status_code == 400
    page = remote.get('/account').get_data(as_text=True)
    assert 'No apps connected' in page


def test_cannot_disconnect_someone_elses_app(remote, make_user):
    owner, other = make_user('o@x.io'), make_user('p@x.io')
    _reg, tokens = connect(remote, owner)
    with app.app_context():
        client_pk = db.session.execute(db.select(OAuthClient.id)).scalar_one()
    sign_in(remote, other)
    response = remote.post(f'/account/apps/{client_pk}/disconnect',
                           data={'csrf_token': 'test-csrf'})
    assert response.status_code == 404
    assert rpc(remote, tokens['access_token'], 'tools/list').status_code == 200


def test_sweep_deletes_dead_rows_and_unused_clients(remote, make_user):
    user = make_user()
    _reg, _tokens = connect(remote, user)
    register(remote)       # never approved
    with app.app_context():
        long_ago = utcnow() - timedelta(days=30)
        db.session.execute(db.update(OAuthToken).values(expires_at=long_ago))
        db.session.execute(db.update(OAuthCode).values(expires_at=long_ago))
        db.session.execute(db.update(OAuthClient).values(created_at=long_ago))
        db.session.commit()
        oauth._last_sweep[0] = -10_000
        oauth.sweep(now_s=0)
        assert db.session.execute(db.select(OAuthToken)).first() is None
        assert db.session.execute(db.select(OAuthCode)).first() is None
        # The approved client stays (it has a grant); the unused one is gone.
        assert len(db.session.execute(db.select(OAuthClient)).all()) == 1
