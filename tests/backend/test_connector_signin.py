"""The remote connector's sign-in server: its switch, metadata, registration
and request limits (mcp_remote/, routes/oauth.py)."""
import json
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import flask
import pytest
from sqlalchemy import func, select

import app as flask_app_module
import mcp_remote
from mcp_remote import clients, limits
from models import OAuthClient, OAuthGrant, User, db, hash_token, utcnow
from utils.cleanup import ConnectorJanitor
from utils.ratelimit import RateLimiter

ROOT = Path(__file__).resolve().parents[2]
app = flask_app_module.app
ISSUER = 'https://docist.example'

CONNECTOR_PATHS = (
    '/mcp', '/mcp/x', '/oauth/register', '/oauth/token', '/oauth/revoke',
    '/oauth/authorize', '/oauth/anything', '/.well-known/oauth-authorization-server',
    '/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp',
    '/files', '/files/abc', '/connect', '/account/apps/1/disconnect',
)
METHODS = ('GET', 'POST', 'PUT', 'DELETE', 'OPTIONS')


@pytest.fixture(autouse=True)
def _fresh_limits():
    limits.reset()
    yield
    limits.reset()


@pytest.fixture
def connector(client, monkeypatch):
    """The test client with the connector on and issuer ISSUER."""
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', ISSUER)
    return client


def _register(client, meta=None, **extra):
    body = {'client_name': 'Test App', 'redirect_uris': ['https://app.example/cb']}
    if meta is not None:
        body = meta
    body.update(extra)
    return client.post('/oauth/register', data=json.dumps(body),
                       content_type='application/json')


def _db(fn):
    with app.app_context():
        return fn()


def _unapproved_count():
    return _db(lambda: db.session.execute(
        select(func.count()).select_from(OAuthClient)
        .where(OAuthClient.approved_at.is_(None))).scalar_one())


def _add_client(created_at, approved=False, authorized_at=None, name='x'):
    def add():
        client = OAuthClient(client_id=os.urandom(12).hex(), name=name,
                             redirect_uris='["https://a.example/cb"]',
                             created_at=created_at, last_authorize_at=authorized_at,
                             approved_at=created_at if approved else None)
        db.session.add(client)
        db.session.commit()
        return client.client_id
    return _db(add)


def _client_ids():
    return set(_db(lambda: db.session.execute(select(OAuthClient.client_id)).scalars().all()))


# --- the switch ---------------------------------------------------------------------

def _no_cors(resp):
    return not any(h.lower().startswith('access-control-') for h in resp.headers.keys())


def test_switch_off_every_connector_path_is_the_ordinary_404(client):
    assert app.config['MCP_REMOTE'] is False
    unknown = client.get('/no-such-page-anywhere')
    assert unknown.status_code == 404
    for path in CONNECTOR_PATHS:
        for method in METHODS:
            resp = client.open(path, method=method,
                               headers={'Origin': 'https://evil.example',
                                        'Access-Control-Request-Method': 'POST'})
            assert resp.status_code == 404, (method, path)
            assert _no_cors(resp), (method, path)
            if method == 'GET':
                assert resp.data == unknown.data, path


def _slash_variants(path):
    """``path`` with a doubled slash at each of its slashes, a leading
    ``//`` and ``///``, and a trailing slash added or taken away."""
    variants = {path + '/', '//' + path.lstrip('/'), '///' + path.lstrip('/'),
                path.rstrip('/') or '/'}
    for at, ch in enumerate(path):
        if ch == '/':
            variants.add(path[:at] + '/' + path[at:])
    return sorted(variants - {path})


@pytest.mark.parametrize('path', CONNECTOR_PATHS)
def test_switch_off_slash_variants_are_the_ordinary_404(client, path):
    unknown = client.get('/no-such-page-anywhere')
    for variant in _slash_variants(path):
        for method in METHODS:
            # PATH_INFO as a server passes it: the test client would read a
            # leading // as a host.
            resp = client.open('/', method=method, environ_overrides={'PATH_INFO': variant},
                               headers={'Origin': 'https://evil.example',
                                        'Access-Control-Request-Method': 'POST'})
            assert resp.request.environ['PATH_INFO'] == variant
            assert resp.status_code == 404, (method, variant)
            assert 'Location' not in resp.headers, (method, variant)
            assert _no_cors(resp), (method, variant)
            if method == 'GET':
                assert resp.data == unknown.data, variant


def test_switch_off_a_queued_slash_redirect_to_a_connector_path_is_the_404():
    from werkzeug.exceptions import NotFound
    from werkzeug.routing import RequestRedirect
    with app.test_request_context('/somewhere'):
        flask.request.routing_exception = RequestRedirect('http://localhost/oauth/register/')
        with pytest.raises(NotFound):
            mcp_remote.gate()
        flask.request.routing_exception = RequestRedirect('http://localhost/account/')
        assert mcp_remote.gate() is None


def test_switch_on_without_an_issuer_is_still_off(client, monkeypatch):
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', None)
    assert not _db(mcp_remote.enabled)
    for path in ('/.well-known/oauth-authorization-server', '/oauth/register'):
        resp = client.open(path, method='POST' if 'register' in path else 'GET')
        assert resp.status_code == 404 and _no_cors(resp)


def test_the_404_comes_before_the_rate_limit_and_csrf(client, monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)
    monkeypatch.setitem(app.config, 'CSRF_ENABLED', True)
    monkeypatch.setattr(app, 'limiter', RateLimiter(1, 60))
    client.post('/merge')   # spends the address's one POST
    assert client.post('/merge').status_code == 429
    assert client.post('/oauth/register').status_code == 404
    assert client.post('/oauth/authorize').status_code == 404


def test_paths_next_to_the_connector_are_not_governed():
    for path in ('/mcpx', '/oauthx', '/filesx', '/connector', '/account', '/account/apps-x',
                 '/.well-known/security.txt', '/api/v1/merge'):
        assert not mcp_remote.is_connector_path(path), path
    for path in CONNECTOR_PATHS:
        assert mcp_remote.is_connector_path(path), path


def _start(extra):
    """app.config's switch and issuer as a fresh process settles them, and
    its log."""
    env = {k: v for k, v in os.environ.items()
           if k not in ('DOCIST_MCP_REMOTE', 'DOCIST_BASE_URL')}
    env.update(DATABASE_URL='sqlite://', PYTHONPATH=str(ROOT), **extra)
    code = ("import logging, sys; logging.basicConfig(stream=sys.stderr, level=logging.INFO);"
            "import app; c = app.app.config; print(c['MCP_REMOTE'], c['OAUTH_ISSUER'])")
    with tempfile.TemporaryDirectory() as cwd:
        done = subprocess.run([sys.executable, '-c', code], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()[-1], done.stderr


def test_start_settles_the_switch_once_and_says_why_it_is_off():
    state, log = _start({})
    assert state == 'False None' and 'DOCIST_MCP_REMOTE is not set' in log
    state, log = _start({'DOCIST_MCP_REMOTE': '1'})
    assert state == 'False None' and 'DOCIST_BASE_URL is unset or not a usable' in log
    state, log = _start({'DOCIST_MCP_REMOTE': '1', 'DOCIST_BASE_URL': 'http://docist.example'})
    assert state == 'False None' and 'DOCIST_BASE_URL is unset or not a usable' in log
    state, _ = _start({'DOCIST_MCP_REMOTE': '1', 'DOCIST_BASE_URL': 'https://docist.example/app'})
    assert state == 'False None'
    state, log = _start({'DOCIST_MCP_REMOTE': '1', 'DOCIST_BASE_URL': 'https://docist.example/'})
    assert state == 'True https://docist.example' and 'issuer https://docist.example' in log
    state, _ = _start({'DOCIST_BASE_URL': 'https://docist.example'})
    assert state == 'False None'


# --- metadata -----------------------------------------------------------------------

def test_protected_resource_metadata_at_both_addresses(connector):
    for path in ('/.well-known/oauth-protected-resource/mcp',
                 '/.well-known/oauth-protected-resource'):
        resp = connector.get(path)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['resource'] == ISSUER + '/mcp'
        assert body['authorization_servers'][0] == ISSUER
        assert body['scopes_supported'] == ['docist', 'offline_access']
        assert resp.headers['Access-Control-Allow-Origin'] == '*'
        assert 'Access-Control-Allow-Credentials' not in resp.headers


def test_authorization_server_metadata(connector):
    body = connector.get('/.well-known/oauth-authorization-server').get_json()
    assert body['issuer'] == ISSUER
    assert body['authorization_endpoint'] == ISSUER + '/oauth/authorize'
    assert body['token_endpoint'] == ISSUER + '/oauth/token'
    assert body['registration_endpoint'] == ISSUER + '/oauth/register'
    assert body['revocation_endpoint'] == ISSUER + '/oauth/revoke'
    assert body['response_types_supported'] == ['code']
    assert body['grant_types_supported'] == ['authorization_code', 'refresh_token']
    assert body['code_challenge_methods_supported'] == ['S256']
    assert body['token_endpoint_auth_methods_supported'] == [
        'none', 'client_secret_basic', 'client_secret_post']
    assert body['authorization_response_iss_parameter_supported'] is True
    assert body['scopes_supported'] == ['docist', 'offline_access']
    assert not any('client_id_metadata' in key for key in body)


def test_the_issuer_never_comes_from_the_request(connector):
    headers = {'Host': 'evil.example', 'X-Forwarded-Host': 'evil.example',
               'X-Forwarded-Proto': 'http'}
    for path in ('/.well-known/oauth-authorization-server',
                 '/.well-known/oauth-protected-resource/mcp'):
        text = connector.get(path, headers=headers).get_data(as_text=True)
        assert 'evil.example' not in text and ISSUER in text


def test_cors_preflight_on_registration(connector):
    resp = connector.open('/oauth/register', method='OPTIONS',
                          headers={'Origin': 'https://app.example',
                                   'Access-Control-Request-Method': 'POST',
                                   'Access-Control-Request-Headers': 'content-type'})
    assert resp.status_code == 200
    assert resp.headers['Access-Control-Allow-Origin'] == '*'
    assert 'POST' in resp.headers['Access-Control-Allow-Methods']
    assert 'Content-Type' in resp.headers['Access-Control-Allow-Headers']


# --- registration -------------------------------------------------------------------

def test_an_omitted_auth_method_registers_a_public_client(connector):
    resp = _register(connector)
    assert resp.status_code == 201
    assert resp.headers['Cache-Control'] == 'no-store'
    body = resp.get_json()
    assert body['token_endpoint_auth_method'] == 'none'
    assert 'client_secret' not in body
    assert body['redirect_uris'] == ['https://app.example/cb']
    assert body['grant_types'] == ['authorization_code', 'refresh_token']
    row = _db(lambda: clients.find(body['client_id']))
    assert row.auth_method == 'none' and row.secret_hash is None
    assert row.approved_at is None and row.name == 'Test App'


def test_none_is_a_public_client_too(connector):
    body = _register(connector, token_endpoint_auth_method='none').get_json()
    assert body['token_endpoint_auth_method'] == 'none' and 'client_secret' not in body


@pytest.mark.parametrize('method', ['client_secret_basic', 'client_secret_post'])
def test_a_confidential_client_sees_its_secret_once_stored_as_sha256(connector, method):
    body = _register(connector, token_endpoint_auth_method=method).get_json()
    secret = body['client_secret']
    assert body['token_endpoint_auth_method'] == method
    assert body['client_secret_expires_at'] == 0 and len(secret) > 40
    row = _db(lambda: clients.find(body['client_id']))
    assert row.secret_hash == hash_token(secret)
    assert all(secret not in str(getattr(row, c.name)) for c in OAuthClient.__table__.columns)


@pytest.mark.parametrize('meta, error', [
    ({'redirect_uris': []}, 'invalid_redirect_uri'),
    ({}, 'invalid_redirect_uri'),
    ({'redirect_uris': 'https://a.example/cb'}, 'invalid_client_metadata'),
    ({'redirect_uris': [f'https://a.example/{i}' for i in range(6)]}, 'invalid_redirect_uri'),
    ({'redirect_uris': ['https://a.example/cb'], 'token_endpoint_auth_method': 'private_key_jwt'},
     'invalid_client_metadata'),
    ({'redirect_uris': ['https://a.example/cb'], 'grant_types': ['client_credentials']},
     'invalid_client_metadata'),
    ({'redirect_uris': ['https://a.example/cb'],
      'grant_types': ['authorization_code', 'implicit']}, 'invalid_client_metadata'),
    ({'redirect_uris': ['https://a.example/cb'], 'grant_types': ['refresh_token']},
     'invalid_client_metadata'),
    ({'redirect_uris': ['https://a.example/cb'], 'response_types': ['token']},
     'invalid_client_metadata'),
    ({'redirect_uris': ['https://a.example/cb'], 'scope': 'docist admin'},
     'invalid_client_metadata'),
    ({'redirect_uris': ['https://a.example/cb'], 'client_name': ['a']},
     'invalid_client_metadata'),
])
def test_bad_metadata_is_refused_and_nothing_is_stored(connector, meta, error):
    resp = _register(connector, dict(meta))
    assert resp.status_code == 400
    assert resp.get_json()['error'] == error
    assert _client_ids() == set()


WRONG_SHAPES = (None, True, 0, 1.5, 'code', {}, {'a': 1}, [None], [0], [{}], [[]],
                ['authorization_code', {}], ['code', ['code']], [True])
SHAPED_FIELDS = {
    'redirect_uris': lambda v: v is not None,                 # omitted is its own error
    'grant_types': lambda v: v is not None,
    'response_types': lambda v: v is not None,
    'client_name': lambda v: v is not None and not isinstance(v, str),
    'token_endpoint_auth_method': lambda v: v is not None,
}


@pytest.mark.parametrize('field,value', [
    (field, value) for field, wrong in sorted(SHAPED_FIELDS.items())
    for value in WRONG_SHAPES if wrong(value)], ids=repr)
def test_a_field_of_the_wrong_shape_is_invalid_client_metadata(connector, field, value):
    resp = _register(connector, {'redirect_uris': ['https://a.example/cb'], field: value})
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json()['error'] == 'invalid_client_metadata'
    assert _client_ids() == set()


SCALARS = (None, True, False, 0, -1, 2 ** 70, 1.5, float('inf'), '', 'code', 'none',
           'authorization_code', 'refresh_token', 'docist', 'client_secret_post',
           'https://a.example/cb', 'https://аpp.example/cb', 'a\u0000b', '\ud800', 'x' * 300)


def _shape(rng, depth=0):
    """A random JSON value: scalars, the strings registration knows, and
    lists and objects of them."""
    pick = rng.randrange(10 if depth < 3 else 6)
    if pick < 6:
        return rng.choice(SCALARS)
    if pick < 8:
        return [_shape(rng, depth + 1) for _ in range(rng.randrange(4))]
    return {rng.choice(['a', 'code', 'redirect_uris', '']): _shape(rng, depth + 1)
            for _ in range(rng.randrange(3))}


def test_registration_fuzz_never_errors(connector, monkeypatch):
    """Random body shapes: every answer is a 201 or a 400 with an RFC 7591
    error, never a server error."""
    import random
    monkeypatch.setitem(app.config, 'PROPAGATE_EXCEPTIONS', False)
    rng = random.Random(7591)
    fields = ('redirect_uris', 'grant_types', 'response_types', 'client_name',
              'token_endpoint_auth_method', 'scope', 'client_uri')
    seen = set()
    for _ in range(600):
        roll = rng.random()
        if roll < 0.05:
            body = _shape(rng)
        elif roll < 0.4:
            # A good body with one field changed or taken away.
            body = {'redirect_uris': ['https://a.example/cb'], 'client_name': 'App'}
            field = rng.choice(fields)
            if rng.random() < 0.2:
                body.pop(field, None)
            else:
                body[field] = _shape(rng)
        else:
            body = {}
            for field in fields:
                roll = rng.random()
                if roll < 0.3:
                    continue
                if field == 'redirect_uris' and roll < 0.5:
                    body[field] = ['https://a.example/cb']
                elif field == 'grant_types' and roll < 0.5:
                    body[field] = ['authorization_code']
                else:
                    body[field] = _shape(rng)
        try:
            data = json.dumps(body)
        except ValueError:
            continue
        resp = connector.post('/oauth/register', data=data, content_type='application/json')
        assert resp.status_code in (201, 400), (resp.status_code, data)
        if resp.status_code == 400:
            assert resp.get_json()['error'] in ('invalid_client_metadata',
                                                'invalid_redirect_uri'), data
        seen.add(resp.status_code)
    assert seen == {201, 400}


def test_a_deeply_nested_registration_is_a_400(connector, monkeypatch):
    monkeypatch.setitem(app.config, 'PROPAGATE_EXCEPTIONS', False)
    for data in ('[' * 8000 + ']' * 8000, '{"redirect_uris": ' + '[' * 8000 + ']' * 8000 + '}'):
        resp = connector.post('/oauth/register', data=data, content_type='application/json')
        assert resp.status_code == 400
        assert resp.get_json()['error'] == 'invalid_client_metadata'


def test_one_to_five_redirect_uris(connector):
    uris = [f'https://a.example/{i}' for i in range(5)]
    assert _register(connector, {'redirect_uris': uris}).status_code == 201


def test_registration_needs_a_json_object(connector):
    for data in ('not json', '[1, 2]', '"x"', '\xff'):
        resp = connector.post('/oauth/register', data=data, content_type='application/json')
        assert resp.status_code == 400, data
        assert resp.get_json()['error'] == 'invalid_client_metadata'


def test_an_oversized_registration_is_refused_unread(connector):
    meta = {'redirect_uris': ['https://a.example/cb'], 'pad': 'x' * clients.MAX_BODY}
    resp = _register(connector, meta)
    assert resp.status_code == 413 and _client_ids() == set()


def test_the_declared_name_is_one_line_of_at_most_100_characters(connector):
    body = _register(connector, client_name='Claude\n\x1b[31m  Code ' + 'y' * 200).get_json()
    assert body['client_name'].startswith('Claude [31m Code y')
    assert len(body['client_name']) == 100
    assert _register(connector, client_name=None).get_json()['client_name'] == ''


def test_scope_within_docist_and_offline_access_is_accepted(connector):
    assert _register(connector, scope='docist offline_access').status_code == 201


def test_registration_needs_no_csrf_token(connector, monkeypatch):
    monkeypatch.setitem(app.config, 'CSRF_ENABLED', True)
    assert _register(connector).status_code == 201


# --- the redirect allowlist ----------------------------------------------------------

ACCEPTED = [
    'https://claude.ai/api/mcp/auth_callback',
    'https://chatgpt.com/connector_platform_oauth_redirect',
    'https://app.example:8443/cb?x=1',
    'http://localhost/callback',
    'http://localhost:33418/callback',
    'http://127.0.0.1:9/cb',
    'http://[::1]:9000/cb',
    'com.example.app:/oauth2redirect',
    'com.example.app://callback',
    'cursor://anysphere.cursor-retrieval/oauth/user-docist/callback',
    'vscode://vscode.github-authentication/did-authenticate',
    'vscode-insiders://ms-vscode.vscode-insiders/cb',
    'windsurf://codeium.windsurf/cb',
]
REFUSED = [
    'https://user:pw@app.example/cb',
    'https://user@app.example/cb',
    'https://app.example@evil.example/cb',
    'https:///cb',
    'https://app.example/cb#frag',
    'https://app.example/cb#',
    'http://app.example/cb',
    'http://localhost.evil.example/cb',
    'http://10.0.0.1/cb',
    'javascript:alert(1)',
    'javascript://app.example/%0aalert(1)',
    'data:text/html,<script>alert(1)</script>',
    'file:///etc/passwd',
    'blob:https://app.example/1',
    'vbscript:msgbox',
    'ftp://app.example/cb',
    'myapp://cb',
    'claude://cb',
    'ws://localhost/cb',
    '/relative/cb',
    'app.example/cb',
    ' https://app.example/cb',
    'https://app.example/c b',
    'https://app.example/\ncb',
    'https://app.example:99999/cb',
    'https://' + 'a' * 2000 + '.example/cb',
    '',
    None,
    42,
    # Hosts a browser reads differently from how they print.
    'https://evil.example\\.claude.ai/cb',             # a browser reads a backslash as /
    'https://app.example\\@evil.example/cb',
    'http://localhost\\.evil.example/cb',
    'https://app.example/c\\b',
    'https://evil%2Eexample/cb',                        # percent-encoded host
    'https://evil.example%2F.claude.ai/cb',
    'https://%65vil.example/cb',
    'https://[fe80::1%25eth0]/cb',
    'https://a..example/cb',
    'https://app.example./cb',
    'https://.app.example/cb',
    'https://a_b.example/cb',
    'https://a;b.example/cb',
    'https://-app.example/cb',
    'https://' + 'a' * 64 + '.example/cb',
    'https://xn--zz.example/cb',                        # not a valid punycode label
    'https://\u200b.example/cb',                        # zero-width space, not printable
    'https://app\u200d.example/cb',                     # zero-width joiner
    'https://0x7f000001/cb',                            # numbers a browser reads as IPv4
    'https://2130706433/cb',
    'https://127.1/cb',
    'https://1.2.3.4.5/cb',
    'https://010.0.0.1/cb',
    'https://app.0x10/cb',
    'https://[evil]/cb',
    'http://[::ffff:127.0.0.1]/cb',
    'http://127.0.0.1.nip.io/cb',
]


@pytest.mark.parametrize('uri', ACCEPTED)
def test_redirect_allowlist_accepts(uri):
    assert clients.redirect_uri_problem(uri) is None


@pytest.mark.parametrize('uri', REFUSED)
def test_redirect_allowlist_refuses(uri):
    assert clients.redirect_uri_problem(uri) is not None


@pytest.mark.parametrize('given,stored', [
    ('https://аpp.example/cb', 'https://xn--pp-6kc.example/cb'),          # Cyrillic а
    ('https://pаypal.com/cb', 'https://xn--pypal-4ve.com/cb'),            # mixed scripts
    ('https://АРР.example/cb', 'https://xn--80a6aa.example/cb'),          # all Cyrillic
    ('https://ｅｖｉｌ．example/cb', 'https://evil.example/cb'),           # fullwidth
    ('https://Straße.example/cb', 'https://xn--strae-oqa.example/cb'),
    ('https://xn--pp-6kc.example/cb', 'https://xn--pp-6kc.example/cb'),
    ('HTTPS://APP.EXAMPLE:8443/CB?X=1', 'https://app.example:8443/CB?X=1'),
    ('https://app.example:/cb', 'https://app.example/cb'),
    ('https://93.184.216.34/cb', 'https://93.184.216.34/cb'),
    ('https://[2001:DB8:0:0::1]/cb', 'https://[2001:db8::1]/cb'),
    ('http://[0:0::1]:9/cb', 'http://[::1]:9/cb'),
    ('http://LocalHost:3000/cb', 'http://localhost:3000/cb'),
    ('com.example.app:/cb', 'com.example.app:/cb'),
    ('https://claude.ai/api/mcp/auth_callback', 'https://claude.ai/api/mcp/auth_callback'),
])
def test_a_redirect_uri_is_stored_with_its_host_in_ascii(given, stored):
    assert clients.normalize_redirect_uri(given) == stored
    assert clients.normalize_redirect_uri(stored) == stored


def test_registration_stores_and_returns_the_ascii_form(connector):
    resp = _register(connector, redirect_uris=['https://аpp.example/cb'])
    assert resp.status_code == 201
    assert resp.get_json()['redirect_uris'] == ['https://xn--pp-6kc.example/cb']
    stored = _db(lambda: db.session.execute(select(OAuthClient.redirect_uris)).scalar_one())
    assert json.loads(stored) == ['https://xn--pp-6kc.example/cb']


def test_a_backslash_host_refuses_the_registration(connector):
    resp = _register(connector, redirect_uris=['https://evil.example\\.claude.ai/cb'])
    assert resp.status_code == 400 and resp.get_json()['error'] == 'invalid_redirect_uri'
    assert _db(lambda: db.session.execute(
        select(func.count()).select_from(OAuthClient)).scalar_one()) == 0


def test_the_named_private_schemes_are_pinned():
    assert clients.NAMED_SCHEMES == {'cursor', 'vscode', 'vscode-insiders', 'windsurf'}


def test_a_refused_redirect_refuses_the_registration(connector):
    resp = _register(connector, redirect_uris=['https://ok.example/cb',
                                               'https://u:p@ok.example/cb'])
    assert resp.status_code == 400 and resp.get_json()['error'] == 'invalid_redirect_uri'


def test_loopback_is_recognised_for_its_port_rule():
    assert clients.is_loopback('http://127.0.0.1:5000/cb')
    assert clients.is_loopback('http://localhost/cb')
    assert not clients.is_loopback('https://localhost/cb')
    assert not clients.is_loopback('http://example.com/cb')


# --- the cap, eviction and expiry ---------------------------------------------------

@pytest.fixture
def small_store(connector, monkeypatch):
    monkeypatch.setattr(clients, 'UNAPPROVED_CAP', 3)
    return connector


def test_a_full_store_evicts_its_oldest_unapproved_registration(small_store):
    now = utcnow()
    oldest = _add_client(now - timedelta(hours=3))
    middle = _add_client(now - timedelta(hours=2))
    newest = _add_client(now - timedelta(hours=1))
    resp = _register(small_store)
    assert resp.status_code == 201
    ids = _client_ids()
    assert oldest not in ids and {middle, newest, resp.get_json()['client_id']} == ids
    assert _unapproved_count() == 3


def test_a_full_store_never_answers_503(small_store):
    for _ in range(12):
        resp = _register(small_store)
        assert resp.status_code == 201
    assert _unapproved_count() == 3


def test_an_approved_client_is_never_evicted(small_store):
    now = utcnow()
    approved = _add_client(now - timedelta(days=30), approved=True)
    for _ in range(5):
        assert _register(small_store).status_code == 201
    assert approved in _client_ids() and _unapproved_count() == 3


def test_a_registration_named_at_authorize_lately_is_never_evicted(small_store):
    now = utcnow()
    protected = _add_client(now - timedelta(hours=5), authorized_at=now - timedelta(minutes=9))
    lapsed = _add_client(now - timedelta(hours=4), authorized_at=now - timedelta(minutes=11))
    other = _add_client(now - timedelta(hours=3))
    assert _register(small_store).status_code == 201
    ids = _client_ids()
    assert protected in ids and lapsed not in ids and other in ids


def test_with_every_unapproved_registration_protected_it_is_429(small_store):
    now = utcnow()
    for minutes in (1, 2, 3):
        _add_client(now - timedelta(hours=1), authorized_at=now - timedelta(minutes=minutes))
    before = _client_ids()
    resp = _register(small_store)
    assert resp.status_code == 429
    assert 1 <= int(resp.headers['Retry-After']) <= 600
    assert resp.get_json()['error'] == 'temporarily_unavailable'
    assert _client_ids() == before


def test_an_unapproved_registration_lives_24_hours(connector):
    now = utcnow()
    stale = _add_client(now - timedelta(hours=24, minutes=1))
    fresh = _add_client(now - timedelta(hours=23, minutes=59))
    approved = _add_client(now - timedelta(days=3), approved=True)
    assert _db(clients.sweep) == 1
    assert _client_ids() == {fresh, approved}
    assert stale not in _client_ids()


def test_registration_also_clears_expired_ones(connector):
    stale = _add_client(utcnow() - timedelta(days=2))
    assert _register(connector).status_code == 201
    assert stale not in _client_ids()


def test_an_unapproved_registration_with_a_grant_is_never_deleted(small_store, make_user):
    user = make_user()
    now = utcnow()
    cid = _add_client(now - timedelta(days=2))

    def grant():
        client = clients.find(cid)
        db.session.add(OAuthGrant(user_id=user.id, client_pk=client.id,
                                  redirect_uri='https://a.example/cb', scope='docist',
                                  resource=ISSUER + '/mcp'))
        db.session.commit()
    _db(grant)
    for _ in range(4):
        _register(small_store)
    assert _db(clients.sweep) == 0
    assert cid in _client_ids()


def test_the_janitor_sweeps_at_most_once_per_interval(connector):
    class Log:
        def __init__(self):
            self.lines = []

        def info(self, *args):
            self.lines.append(args)

        def exception(self, *args):
            self.lines.append(('exception',) + args)

    janitor, log = ConnectorJanitor(interval=600), Log()
    _add_client(utcnow() - timedelta(days=2))
    assert _db(lambda: janitor.maybe_sweep(app.config, log, now=1000.0)) == 1
    _add_client(utcnow() - timedelta(days=2))
    assert _db(lambda: janitor.maybe_sweep(app.config, log, now=1500.0)) is None
    assert _db(lambda: janitor.maybe_sweep(app.config, log, now=1600.0)) == 1


# --- protection is bounded -----------------------------------------------------------

def test_each_address_protects_only_its_share():
    t = 1000.0
    for n in range(limits.PROTECT_PER_IP):
        assert limits.may_protect('203.0.113.7', f'c{n}', now=t)
    assert not limits.may_protect('203.0.113.7', 'one-more', now=t)
    assert limits.may_protect('203.0.113.7', 'c0', now=t + 1)        # one it holds
    assert limits.may_protect('198.51.100.1', 'one-more', now=t)      # another address
    assert limits.may_protect('203.0.113.7', 'one-more', now=t + limits.PROTECTED_FOR + 2)


def test_protect_stamps_within_the_share_only(connector):
    now = utcnow()
    ids = [_add_client(now - timedelta(hours=1)) for _ in range(limits.PROTECT_PER_IP + 1)]

    def run():
        return [clients.protect(clients.find(cid), '203.0.113.9') for cid in ids]
    assert _db(run) == [True] * limits.PROTECT_PER_IP + [False]
    stamped = _db(lambda: [clients.find(cid).last_authorize_at is not None for cid in ids])
    assert stamped == [True] * limits.PROTECT_PER_IP + [False]


def test_no_more_than_half_the_store_is_protected(small_store, monkeypatch):
    monkeypatch.setattr(clients, 'PROTECTED_MAX', 1)
    now = utcnow()
    first, second = _add_client(now), _add_client(now)

    def run():
        return (clients.protect(clients.find(first), '192.0.2.1'),
                clients.protect(clients.find(second), '192.0.2.2'))
    assert _db(run) == (True, False)


def test_protection_cap_is_half_the_store():
    assert clients.PROTECTED_MAX * 2 == clients.UNAPPROVED_CAP == 10_000


def test_an_approved_client_is_stamped_without_using_the_share(connector):
    ids = [_add_client(utcnow(), approved=True) for _ in range(limits.PROTECT_PER_IP + 2)]
    assert all(_db(lambda: [clients.protect(clients.find(c), '192.0.2.3') for c in ids]))


# --- request limits -----------------------------------------------------------------

def test_the_limits_are_the_documented_numbers():
    assert limits.LIMITS == {
        'register': (300, 3600), 'authorize': (60, 600), 'token_ip': (600, 60),
        'token_client': (60, 60), 'revoke': (60, 60), 'files_upload': (30, 60),
        'mcp_grant': (120, 60), 'mcp_ip': (120, 60),
    }
    assert limits.SKIP_POST_LIMIT == {'oauth.register', 'oauth.token', 'oauth.revoke',
                                      'mcp.endpoint'}


def test_registration_skips_the_per_ip_post_limit_and_has_its_own(connector, monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)
    monkeypatch.setattr(app, 'limiter', RateLimiter(1, 60))
    monkeypatch.setitem(limits._limiters, 'register', RateLimiter(3, 3600))
    for _ in range(3):
        assert _register(connector).status_code == 201
    resp = _register(connector)
    assert resp.status_code == 429 and int(resp.headers['Retry-After']) >= 1
    assert resp.get_json()['error'] == 'too_many_requests'
    # The app's per-IP POST limit still holds everywhere else.
    connector.post('/merge')
    assert connector.post('/merge').status_code == 429


def test_the_register_limit_is_per_address(connector, monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)
    monkeypatch.setitem(limits._limiters, 'register', RateLimiter(1, 3600))
    assert _register(connector).status_code == 201
    assert _register(connector).status_code == 429
    other = connector.post('/oauth/register', data=json.dumps(
        {'redirect_uris': ['https://a.example/cb']}), content_type='application/json',
        environ_base={'REMOTE_ADDR': '198.51.100.20'})
    assert other.status_code == 201


def test_limits_are_off_in_tests_unless_forced(connector, monkeypatch):
    monkeypatch.setitem(limits._limiters, 'register', RateLimiter(1, 3600))
    for _ in range(3):
        assert _register(connector).status_code == 201


def test_users_table_is_untouched_by_registration(connector):
    before = _db(lambda: db.session.execute(select(func.count()).select_from(User)).scalar_one())
    _register(connector)
    after = _db(lambda: db.session.execute(select(func.count()).select_from(User)).scalar_one())
    assert before == after
