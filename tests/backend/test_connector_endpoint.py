"""The connector's MCP endpoint: its address and host, the protocol of both
eras, who the caller is, its request limits and what it costs
(routes/mcp.py, mcp_remote/bearer.py, mcp_remote/protocol.py,
mcp_remote/tools.py)."""
import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

import app as flask_app_module
import mcp_remote
from connector_helpers import (ISSUER, LEGACY, MODERN, connect, grant_last_used, headers,
                               in_app, mint, post, rpc)
from mcp_remote import bearer, limits, tools
from mcp_remote import files as store
from models import ApiKey, OAuthGrant, Usage, User, db, utcnow
from utils import csrf
from utils.ratelimit import RateLimiter

ROOT = Path(__file__).resolve().parents[2]
app = flask_app_module.app
SUB_ISSUER = 'https://docist.app'
SUB_MCP = 'https://mcp.docist.app/mcp'


@pytest.fixture(autouse=True)
def _fresh_limits():
    limits.reset()
    yield
    limits.reset()


@pytest.fixture
def connector(client, monkeypatch):
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', ISSUER)
    monkeypatch.setitem(app.config, 'MCP_RESOURCE', None)
    return client


@pytest.fixture
def subdomain(connector, monkeypatch):
    """The connector with the MCP URL on a host of its own."""
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', SUB_ISSUER)
    monkeypatch.setitem(app.config, 'MCP_RESOURCE', SUB_MCP)
    return connector


@pytest.fixture
def user(connector, make_user):
    return make_user('owner@x.io')


@pytest.fixture
def token(user):
    raw, _ = mint(user.id)
    return raw


def _no_cors(resp):
    return not any(k.lower().startswith('access-control-') for k in resp.headers.keys())


# --- the switch and the address --------------------------------------------------------

@pytest.mark.parametrize('method', ['GET', 'POST', 'DELETE', 'OPTIONS', 'PUT'])
def test_switch_off_the_endpoint_is_the_ordinary_404_even_with_a_good_token(
        client, make_user, method):
    owner = make_user('off@x.io')
    raw, _ = mint(owner.id)
    resp = client.open('/mcp', method=method, headers=headers(raw),
                       data=json.dumps(rpc('tools/list')), content_type='application/json')
    assert resp.status_code == 404 and _no_cors(resp)


def test_the_view_is_named_as_the_csrf_set_names_it():
    rules = [rule for rule in app.url_map.iter_rules() if rule.rule == '/mcp']
    assert [rule.endpoint for rule in rules] == ['mcp.endpoint']
    assert 'mcp.endpoint' in csrf._EXEMPT_ENDPOINTS


def test_no_csrf_token_is_needed(connector, token, monkeypatch):
    monkeypatch.setitem(app.config, 'CSRF_ENABLED', True)
    resp = post(connector, rpc('tools/list'), token)
    assert resp.status_code == 200, resp.get_json()


def _start(extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ('DOCIST_MCP_REMOTE', 'DOCIST_BASE_URL', 'DOCIST_MCP_URL')}
    env.update(DATABASE_URL='sqlite://', PYTHONPATH=str(ROOT), DOCIST_MCP_REMOTE='1',
               DOCIST_BASE_URL='https://docist.example', **extra)
    code = ("import logging, sys; logging.basicConfig(stream=sys.stderr, level=logging.INFO);"
            "import app; c = app.app.config;"
            "print(c['MCP_REMOTE'], c['OAUTH_ISSUER'], c['MCP_RESOURCE'])")
    with tempfile.TemporaryDirectory() as cwd:
        done = subprocess.run([sys.executable, '-c', code], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()[-1], done.stderr


def test_the_mcp_url_is_settled_once_at_start():
    state, log = _start({})
    assert state == 'True https://docist.example https://docist.example/mcp'
    assert 'MCP endpoint https://docist.example/mcp' in log
    state, _ = _start({'DOCIST_MCP_URL': 'https://MCP.docist.example/mcp/'})
    assert state == 'True https://docist.example https://MCP.docist.example/mcp'
    for bad in ('http://mcp.docist.example/mcp', 'https://mcp.docist.example/other',
                'https://mcp.docist.example', 'https://u:p@mcp.docist.example/mcp',
                'https://mcp.docist.example/mcp?x=1', 'mcp.docist.example/mcp'):
        state, log = _start({'DOCIST_MCP_URL': bad})
        assert state == 'False None None', bad
        assert 'DOCIST_MCP_URL is not usable' in log, bad
    state, _ = _start({'DOCIST_MCP_URL': 'http://localhost:5010/mcp'})
    assert state == 'True https://docist.example http://localhost:5010/mcp'


def test_on_its_own_host_the_endpoint_and_its_metadata_answer_only_there(subdomain):
    c = subdomain
    on_mcp = 'https://mcp.docist.app'
    assert post(c, rpc('tools/list'), base_url=SUB_ISSUER).status_code == 404
    resp = post(c, rpc('tools/list'), base_url=on_mcp)
    assert resp.status_code == 401
    assert ('resource_metadata="https://mcp.docist.app/.well-known/oauth-protected-'
            'resource/mcp"') in resp.headers['WWW-Authenticate']
    for path in ('/.well-known/oauth-protected-resource/mcp',
                 '/.well-known/oauth-protected-resource'):
        meta = c.get(path, base_url=on_mcp)
        assert meta.status_code == 200
        assert meta.get_json()['resource'] == SUB_MCP
        assert meta.get_json()['authorization_servers'][0] == SUB_ISSUER
        assert c.get(path, base_url=SUB_ISSUER).status_code == 404
    # The sign-in answers only on the site's host.
    assert c.get('/.well-known/oauth-authorization-server', base_url=on_mcp).status_code == 404
    server = c.get('/.well-known/oauth-authorization-server', base_url=SUB_ISSUER)
    assert server.status_code == 200 and server.get_json()['issuer'] == SUB_ISSUER
    reg = json.dumps({'client_name': 'x', 'redirect_uris': ['https://app.example/cb']})
    assert c.post('/oauth/register', base_url=on_mcp, data=reg,
                  content_type='application/json').status_code == 404
    for path in ('/oauth/authorize', '/files', '/account/apps/1/disconnect'):
        assert c.get(path, base_url=on_mcp).status_code == 404, path
    # A third host (the service's own address) gets neither side.
    other = 'https://docist-production.up.railway.app'
    assert post(c, rpc('tools/list'), base_url=other).status_code == 404
    assert c.get('/.well-known/oauth-authorization-server', base_url=other).status_code == 404
    # Pages that are not the connector's answer on either host as before.
    assert c.get('/healthz', base_url=on_mcp).status_code == 200


def test_a_token_is_bound_to_the_mcp_url_on_its_own_host(subdomain, make_user, login):
    owner = make_user('sub@x.io')
    body = connect(subdomain, owner, login, resource=SUB_MCP, base_url=SUB_ISSUER)
    resp = post(subdomain, rpc('tools/list'), body['access_token'],
                base_url='https://mcp.docist.app')
    assert resp.status_code == 200, resp.get_json()
    # Asking the sign-in for any other resource is refused at authorize.
    login(subdomain, owner)
    verifier_params = {'response_type': 'code', 'client_id': 'x', 'redirect_uri':
                       'https://app.example/cb', 'code_challenge': 'a' * 43,
                       'code_challenge_method': 'S256', 'resource': SUB_ISSUER + '/mcp'}
    page = subdomain.get('/oauth/authorize', base_url=SUB_ISSUER, query_string=verifier_params)
    assert page.status_code == 400


def test_a_token_for_another_resource_is_refused(connector, user, monkeypatch):
    other, _ = mint(user.id, resource='https://elsewhere.example/mcp')
    resp = post(connector, rpc('tools/list'), other)
    assert resp.status_code == 401 and 'error="invalid_token"' in resp.headers[
        'WWW-Authenticate']
    # A token minted for this server before its MCP URL moved stops working.
    before, _ = mint(user.id)
    assert post(connector, rpc('tools/list'), before).status_code == 200
    monkeypatch.setitem(app.config, 'MCP_RESOURCE', 'https://mcp.docist.example/mcp')
    resp = post(connector, rpc('tools/list'), before, base_url='https://mcp.docist.example')
    assert resp.status_code == 401
    assert 'not issued for this server' in resp.get_json()['error_description']


def test_the_real_sign_in_gives_a_token_the_endpoint_takes(connector, make_user, login):
    owner = make_user('flow@x.io')
    body = connect(connector, owner, login)
    resp = post(connector, rpc('tools/list'), body['access_token'])
    assert resp.status_code == 200
    # The refresh token is not an access token.
    assert post(connector, rpc('tools/list'), body['refresh_token']).status_code == 401


# --- who the caller is ---------------------------------------------------------------

def test_no_token_is_the_bare_challenge(connector):
    resp = post(connector, rpc('tools/list'))
    assert resp.status_code == 401
    challenge = resp.headers['WWW-Authenticate']
    assert challenge.startswith('Bearer ')
    assert ('resource_metadata="https://docist.example/.well-known/oauth-protected-resource'
            '/mcp"') in challenge
    assert 'scope="docist"' in challenge and 'error=' not in challenge
    assert resp.headers['Access-Control-Allow-Origin'] == '*'
    assert 'WWW-Authenticate' in resp.headers['Access-Control-Expose-Headers']


@pytest.mark.parametrize('header', [
    'Bearer dca_nope', 'Bearer nope', 'Bearer ' + 'dca_' + 'x' * 300, 'Basic Zm9vOmJhcg==',
])
def test_a_bad_token_is_invalid_token(connector, header):
    resp = connector.post('/mcp', data=json.dumps(rpc('tools/list')),
                          content_type='application/json',
                          headers={'Authorization': header, 'Accept': 'application/json'})
    assert resp.status_code == 401
    if header.startswith('Bearer'):
        assert 'error="invalid_token"' in resp.headers['WWW-Authenticate']


def test_an_expired_access_token_is_refused(connector, user):
    raw, _ = mint(user.id, expires_in=timedelta(seconds=-1))
    resp = post(connector, rpc('tools/list'), raw)
    assert resp.status_code == 401 and 'expired' in resp.get_json()['error_description']


def test_a_refresh_token_is_not_an_access_token(connector, user):
    raw, _ = mint(user.id, kind='refresh', expires_in=timedelta(days=30))
    assert post(connector, rpc('tools/list'), raw).status_code == 401


def test_a_token_without_the_docist_scope_is_refused(connector, user):
    raw, _ = mint(user.id, scope='other')
    assert post(connector, rpc('tools/list'), raw).status_code == 401


@pytest.mark.parametrize('change', ['disabled', 'unverified', 'deleted-grant', 'idle'])
def test_the_account_and_grant_are_checked_on_every_request(connector, make_user, change):
    owner = make_user(f'{change}@x.io')
    raw, grant_id = mint(owner.id)
    assert post(connector, rpc('tools/list'), raw).status_code == 200

    def _change():
        if change == 'disabled':
            db.session.get(User, owner.id).disabled = True
        elif change == 'unverified':
            db.session.get(User, owner.id).verified_at = None
        elif change == 'deleted-grant':
            from mcp_remote import oauth
            oauth.end_grants(owner.id)
        else:
            db.session.get(OAuthGrant, grant_id).last_used_at = utcnow() - timedelta(days=31)
        db.session.commit()
    in_app(_change)
    resp = post(connector, rpc('tools/list'), raw)
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers['WWW-Authenticate']


def test_an_api_key_is_not_a_connector_token(connector, user):
    def _key():
        raw, _ = ApiKey.issue(db.session.get(User, user.id), 'k')
        db.session.commit()
        return raw
    key = in_app(_key)
    resp = post(connector, rpc('tools/list'), key)
    assert resp.status_code == 401 and 'error="invalid_token"' in resp.headers[
        'WWW-Authenticate']


def test_a_connector_token_is_not_an_api_key(connector, token, builders, tmp_path):
    pdf = tmp_path / 'a.pdf'
    builders.pdf(pdf)
    with open(pdf, 'rb') as handle:
        resp = connector.post('/api/v1/pages/extract', data={'file': (handle, 'a.pdf'),
                                                        'pages': '1'},
                              headers={'Authorization': f'Bearer {token}'})
    assert resp.status_code == 401
    assert 'API key' in resp.get_json()['error']


def test_the_session_cookie_is_never_read(connector, user, login):
    login(connector, user)
    resp = post(connector, rpc('tools/list'))
    assert resp.status_code == 401
    assert 'Set-Cookie' not in resp.headers


def test_a_query_string_token_is_not_read(connector, token):
    resp = connector.post(f'/mcp?access_token={token}', data=json.dumps(rpc('tools/list')),
                          content_type='application/json',
                          headers={'Accept': 'application/json'})
    assert resp.status_code == 401


def test_the_grant_is_stamped_and_committed_at_most_once_a_minute(connector, user):
    long_ago = utcnow() - timedelta(days=2)
    raw, grant_id = mint(user.id, last_used=long_ago)
    assert post(connector, rpc('tools/list'), raw).status_code == 200
    first = grant_last_used(grant_id)
    assert first > long_ago
    assert post(connector, rpc('tools/list'), raw).status_code == 200
    assert grant_last_used(grant_id) == first


def test_authenticate_returns_plain_ids(connector, user):
    raw, grant_id = mint(user.id)
    with app.test_request_context('/mcp'):
        caller = bearer.authenticate(f'Bearer {raw}')
    assert caller == bearer.Caller(grant_id=grant_id, user_id=user.id)


# --- the protocol ----------------------------------------------------------------------

@pytest.mark.parametrize('version', LEGACY)
def test_initialize_in_each_legacy_revision(connector, token, version):
    resp = post(connector, rpc('initialize', {
        'protocolVersion': version, 'capabilities': {},
        'clientInfo': {'name': 't', 'version': '1'}}), token)
    assert resp.status_code == 200
    result = resp.get_json()['result']
    assert result['protocolVersion'] == version
    assert result['capabilities'] == {'tools': {'listChanged': False}}
    assert result['serverInfo']['name'] == 'docist'
    assert 'docist_list_files' in result['instructions']
    assert 'Mcp-Session-Id' not in resp.headers


def test_initialize_with_an_unknown_version_offers_the_newest(connector, token):
    resp = post(connector, rpc('initialize', {'protocolVersion': '2024-01-01'}), token)
    assert resp.get_json()['result']['protocolVersion'] == LEGACY[0]


@pytest.mark.parametrize('version', [None, *LEGACY])
def test_legacy_requests_after_initialize(connector, token, version):
    resp = post(connector, rpc('tools/list'), token,
                headers={'MCP-Protocol-Version': version})
    assert resp.status_code == 200
    names = [tool['name'] for tool in resp.get_json()['result']['tools']]
    assert names[0] == 'docist_list_files'
    assert 'Mcp-Session-Id' not in resp.headers
    ping = post(connector, rpc('ping', msg_id='p'), token,
                headers={'MCP-Protocol-Version': version})
    assert ping.get_json() == {'jsonrpc': '2.0', 'id': 'p', 'result': {}}


def test_a_legacy_request_with_an_unknown_version_header_is_400(connector, token):
    resp = post(connector, rpc('tools/list'), token,
                headers={'MCP-Protocol-Version': '2099-01-01'})
    assert resp.status_code == 400


def test_modern_requests_carry_their_meta(connector, token):
    resp = post(connector, rpc('tools/list', modern=True), token)
    assert resp.status_code == 200
    result = resp.get_json()['result']
    assert result['resultType'] == 'complete'
    assert result['_meta']['io.modelcontextprotocol/serverInfo']['name'] == 'docist'
    assert result['tools'][0]['name'] == 'docist_list_files'
    discover = post(connector, rpc('server/discover', modern=True), token)
    assert discover.status_code == 200
    assert discover.get_json()['result']['supportedVersions'] == [MODERN, *LEGACY]


@pytest.mark.parametrize('override,code', [
    ({'MCP-Protocol-Version': None}, -32020),
    ({'MCP-Protocol-Version': '2025-06-18'}, -32020),
    ({'Mcp-Method': 'tools/call'}, -32020),
    ({'Mcp-Method': None}, -32020),
])
def test_modern_header_checks(connector, token, override, code):
    resp = post(connector, rpc('tools/list', modern=True), token, headers=override)
    assert resp.status_code == 400
    assert resp.get_json()['error']['code'] == code


def test_modern_tool_call_names_must_match(connector, token):
    message = rpc('tools/call', {'name': 'docist_list_files', 'arguments': {}}, modern=True)
    assert post(connector, message, token).status_code == 200
    wrong = post(connector, message, token, headers={'Mcp-Name': 'docist_merge'})
    assert wrong.status_code == 400 and wrong.get_json()['error']['code'] == -32020
    encoded = '=?base64?' + base64.b64encode(b'docist_list_files').decode() + '?='
    assert post(connector, message, token, headers={'Mcp-Name': encoded}).status_code == 200


def test_an_unsupported_modern_version_is_named(connector, token):
    message = rpc('tools/list')
    message['params']['_meta'] = {'io.modelcontextprotocol/protocolVersion': '2099-01-01'}
    resp = post(connector, message, token, headers={'MCP-Protocol-Version': '2099-01-01'})
    assert resp.status_code == 400
    assert resp.get_json()['error']['code'] == -32022


def test_notifications_and_responses_get_202_and_no_body(connector, token):
    for message in ({'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                    {'jsonrpc': '2.0', 'id': 9, 'result': {}}):
        resp = post(connector, message, token)
        assert resp.status_code == 202 and resp.data == b''
        assert 'Mcp-Session-Id' not in resp.headers


@pytest.mark.parametrize('method', ['GET', 'DELETE', 'PUT', 'PATCH'])
@pytest.mark.parametrize('signed', [True, False], ids=['token', 'no-token'])
def test_every_method_but_post_is_405(connector, token, method, signed):
    resp = connector.open('/mcp', method=method, headers=headers(token if signed else None))
    assert resp.status_code == 405
    assert resp.headers['Allow'] == 'POST, OPTIONS'


def test_the_origin_rule(connector, token):
    for origin in ('http://evil.example', 'null', 'file://', 'http://localhost.evil.example'):
        resp = post(connector, rpc('tools/list'), token, headers={'Origin': origin})
        assert resp.status_code == 403, origin
    for origin in ('https://claude.ai', 'http://localhost:6274', 'http://127.0.0.1:3000'):
        resp = post(connector, rpc('tools/list'), token, headers={'Origin': origin})
        assert resp.status_code == 200, origin


def test_cors_preflight_and_answers(connector, token):
    pre = connector.open('/mcp', method='OPTIONS', headers={
        'Origin': 'https://claude.ai', 'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'authorization, mcp-method, mcp-param-region'})
    assert pre.status_code == 200
    assert pre.headers['Access-Control-Allow-Origin'] == '*'
    allowed = pre.headers['Access-Control-Allow-Headers']
    for name in ('Authorization', 'MCP-Protocol-Version', 'Mcp-Method', 'Mcp-Name',
                 'mcp-param-region'):
        assert name in allowed
    assert 'Access-Control-Allow-Credentials' not in pre.headers
    resp = post(connector, rpc('tools/list'), token, headers={'Origin': 'https://claude.ai'})
    assert resp.headers['Access-Control-Allow-Origin'] == '*'
    assert 'Access-Control-Allow-Credentials' not in resp.headers
    assert 'MCP-Protocol-Version' in resp.headers['Access-Control-Expose-Headers']


@pytest.mark.parametrize('data,content_type,status,code', [
    (b'{not json', 'application/json', 400, -32700),
    (json.dumps([{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}]), 'application/json', 400,
     -32600),
    (json.dumps({'id': 1, 'method': 'ping'}), 'application/json', 400, -32600),
    (json.dumps({'jsonrpc': '2.0', 'id': True, 'method': 'ping'}), 'application/json', 400,
     -32600),
    (json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}), 'text/plain', 415, -32700),
])
def test_malformed_messages(connector, token, data, content_type, status, code):
    resp = connector.post('/mcp', data=data, content_type=content_type,
                          headers=headers(token))
    assert resp.status_code == status
    assert resp.get_json()['error']['code'] == code


def test_a_message_over_the_cap_is_refused_read_or_declared(connector, token):
    from mcp_remote import protocol
    big = json.dumps(rpc('ping', {'pad': 'x' * protocol.MAX_BODY}))
    assert post(connector, big, token).status_code == 413


def test_accept_must_allow_json(connector, token):
    resp = post(connector, rpc('tools/list'), token, headers={'Accept': 'text/html'})
    assert resp.status_code == 406


def test_unknown_methods_and_tools(connector, token):
    resp = post(connector, rpc('resources/list'), token)
    assert resp.get_json()['error']['code'] == -32601
    resp = post(connector, rpc('tools/call', {'name': 'docist_nope', 'arguments': {}}), token)
    assert resp.get_json()['error']['code'] == -32602


# --- the tools --------------------------------------------------------------------------

def _catalog_by_path():
    spec = importlib.util.spec_from_file_location('endpoint_test_catalog', tools.CATALOG_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_app_loads_the_one_catalog_by_path():
    expected = ROOT / 'integrations' / 'mcp' / 'src' / 'docist_mcp' / 'catalog.py'
    assert tools.CATALOG_PATH == expected
    assert Path(tools.catalog.__file__).resolve() == expected


def test_tools_list_is_the_catalog_bound_to_file_ids(connector, token):
    listed = post(connector, rpc('tools/list'), token).get_json()['result']['tools']
    catalog = _catalog_by_path()
    assert [tool['name'] for tool in listed] == (
        ['docist_list_files'] + [spec.name for spec in catalog.TOOLS])
    by_name = {tool['name']: tool for tool in listed}
    for spec in catalog.TOOLS:
        tool = by_name[spec.name]
        local = catalog.input_schema(spec, catalog.LOCAL)
        remote = tool['inputSchema']
        assert tool['title'] == spec.title
        assert tool['annotations'] == spec.annotations == {
            'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False}
        assert tool['description'] == catalog.description(spec, catalog.REMOTE)
        local_file, _ = catalog.file_parameter(spec, catalog.LOCAL)
        remote_file, file_schema = catalog.file_parameter(spec, catalog.REMOTE)
        assert remote_file in ('file_id', 'file_ids', 'sections')
        assert remote['properties'][remote_file] == file_schema
        assert ({k: v for k, v in local['properties'].items() if k != local_file}
                == {k: v for k, v in remote['properties'].items() if k != remote_file})
        assert ([r for r in local['required'] if r != local_file]
                == [r for r in remote['required'] if r != remote_file])
        assert not {'path', 'paths'} & set(remote['properties'])
        if remote_file == 'sections':
            assert '"file_id"' in json.dumps(file_schema)
            assert '"path"' not in json.dumps(file_schema)
    listing = by_name['docist_list_files']
    assert listing['annotations']['readOnlyHint'] is True
    assert listing['inputSchema']['properties'] == {}
    assert not set(catalog.EXCLUDED) & {spec.endpoint for spec in catalog.TOOLS}
    assert not {'docist_protect', 'docist_unlock'} & set(by_name)


def _keep(user_id, name, content=b'%PDF-1.4\n'):
    def _write(path):
        with open(path, 'wb') as handle:
            handle.write(content)
    return in_app(lambda: store.add_result(user_id, name, _write).id)


def test_list_files_shows_only_the_callers_files(connector, user, token, make_user):
    mine = _keep(user.id, 'mine.pdf')
    other = make_user('other@x.io')
    theirs = _keep(other.id, 'theirs.pdf')
    resp = post(connector, rpc('tools/call', {'name': 'docist_list_files', 'arguments': {}}),
                token)
    result = resp.get_json()['result']
    assert result['isError'] is False
    files = result['structuredContent']['files']
    assert [f['file_id'] for f in files] == [mine]
    assert files[0]['name'] == 'mine.pdf' and files[0]['kind'] == 'result'
    assert result['structuredContent']['upload_url'] == 'https://docist.example/files'
    assert theirs not in json.dumps(result)


def test_list_files_takes_no_arguments(connector, token):
    resp = post(connector, rpc('tools/call', {'name': 'docist_list_files',
                                              'arguments': {'x': 1}}), token)
    assert resp.get_json()['result']['isError'] is True


# --- limits and cost -------------------------------------------------------------------

@pytest.fixture
def forced_limits(monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)


def test_requests_without_a_good_token_are_limited_per_ip(connector, token, forced_limits,
                                                         monkeypatch):
    monkeypatch.setitem(limits._limiters, 'mcp_ip', RateLimiter(3, 60))
    for _ in range(2):
        assert post(connector, rpc('tools/list')).status_code == 401
    assert post(connector, rpc('tools/list'), 'dca_bad').status_code == 401
    refused = post(connector, rpc('tools/list'))
    assert refused.status_code == 429 and int(refused.headers['Retry-After']) >= 1
    assert post(connector, rpc('tools/list'), 'dca_bad').status_code == 429
    # A good token from the same address is not held back by the flood.
    assert post(connector, rpc('tools/list'), token).status_code == 200


def test_requests_with_a_good_token_are_limited_per_connection(connector, user, forced_limits,
                                                               monkeypatch):
    monkeypatch.setitem(limits._limiters, 'mcp_grant', RateLimiter(2, 60))
    first, _ = mint(user.id)
    second, _ = mint(user.id)
    assert post(connector, rpc('tools/list'), first).status_code == 200
    assert post(connector, rpc('tools/list'), first).status_code == 200
    refused = post(connector, rpc('tools/list'), first)
    assert refused.status_code == 429 and refused.headers['Retry-After']
    assert post(connector, rpc('tools/list'), second).status_code == 200


def test_the_endpoint_skips_the_per_ip_post_limit(connector, token, forced_limits,
                                                  monkeypatch):
    monkeypatch.setattr(app, 'limiter', RateLimiter(1, 60))
    monkeypatch.setitem(app.config, 'RATE_LIMIT_ENABLED', True)
    for _ in range(3):
        assert post(connector, rpc('tools/list'), token).status_code == 200
    assert 'mcp.endpoint' in limits.SKIP_POST_LIMIT


def test_protocol_messages_cost_nothing(connector, token, metered):
    metered(free=1)
    for message in (rpc('initialize', {'protocolVersion': LEGACY[0]}), rpc('tools/list'),
                    rpc('tools/call', {'name': 'docist_list_files', 'arguments': {}}),
                    {'jsonrpc': '2.0', 'method': 'notifications/initialized'}):
        assert post(connector, message, token).status_code in (200, 202)
    assert in_app(lambda: db.session.execute(
        select(func.coalesce(func.sum(Usage.count), 0))).scalar_one()) == 0
