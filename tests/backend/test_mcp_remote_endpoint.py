"""The remote MCP endpoint: the flag, the transport, the tools, the limits.

Tool calls here run the real /api/v1 views. The OAuth side is in
test_mcp_remote_oauth.py; the whole flow through the official SDK client is
in integrations/mcp/tests/test_remote_e2e.py.
"""
import io

import pytest

import app as flask_app_module
import mcp_remote
from mcp_remote import oauth
from models import Usage, User, db
from utils.metering import today

from mcp_remote_helpers import (PUBLIC, RESOURCE, call_tool, connect, result_text, rpc,
                                sign_in, sign_out, upload)

app = flask_app_module.app

NEW_ROUTES = [
    ('GET', '/mcp'), ('POST', '/mcp'), ('DELETE', '/mcp'), ('OPTIONS', '/mcp'),
    ('GET', '/.well-known/oauth-protected-resource'),
    ('GET', '/.well-known/oauth-protected-resource/mcp'),
    ('GET', '/.well-known/oauth-authorization-server'),
    ('POST', '/oauth/register'), ('POST', '/oauth/token'), ('POST', '/oauth/revoke'),
    ('GET', '/oauth/authorize'), ('POST', '/oauth/authorize'),
    ('GET', '/files'), ('POST', '/files'), ('GET', '/files/' + 'a' * 48),
    ('POST', '/files/' + 'a' * 48 + '/delete'), ('POST', '/account/apps/1/disconnect'),
]


@pytest.fixture
def pdf(builders, tmp_path):
    return builders.pdf(tmp_path / 'two.pdf', pages=2, marker='RemoteMarker').read_bytes()


# --------------------------------------------------------------------------
# The flag
# --------------------------------------------------------------------------
@pytest.mark.parametrize('method, path', NEW_ROUTES)
def test_every_new_route_is_404_with_the_flag_off(client, make_user, csrf_on, method, path):
    assert not app.config['MCP_REMOTE']
    sign_in(client, make_user())
    response = client.open(path, method=method)
    unknown = client.get('/no-such-route')
    assert response.status_code == 404
    assert response.data == unknown.data           # the ordinary 404 page
    assert 'Access-Control-Allow-Origin' not in response.headers


@pytest.mark.parametrize('method, path', NEW_ROUTES)
def test_flag_on_without_a_public_url_is_still_off(client, method, path):
    app.config.update(MCP_REMOTE=True, PUBLIC_BASE_URL='')
    try:
        assert client.open(path, method=method).status_code == 404
    finally:
        app.config['MCP_REMOTE'] = False


def test_account_page_unchanged_with_the_flag_off(client, make_user):
    sign_in(client, make_user())
    page = client.get('/account').get_data(as_text=True)
    assert 'Connected apps' not in page and '/files' not in page


def test_flag_defaults_off(monkeypatch):
    import subprocess
    import sys
    code = ('import os; os.environ.pop("DOCIST_MCP_REMOTE", None); '
            'os.environ["DATABASE_URL"] = "sqlite://"; import app; '
            'print(app.app.config["MCP_REMOTE"])')
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                         cwd=app.root_path, check=True)
    assert out.stdout.strip().splitlines()[-1] == 'False'


@pytest.mark.parametrize('raw, expected', [
    ('https://docist.example', 'https://docist.example'),
    ('https://Docist.Example/', 'https://docist.example'),
    ('HTTPS://docist.example:8443', 'https://docist.example:8443'),
    ('http://localhost:5010', 'http://localhost:5010'),
])
def test_public_url_is_normalized(raw, expected):
    assert mcp_remote.normalize_base(raw) == expected


@pytest.mark.parametrize('raw', ['', 'docist.example', 'http://docist.example',
                                 'https://docist.example/app', 'https://docist.example?x=1',
                                 'ftp://docist.example'])
def test_unusable_public_urls_are_refused(raw):
    with pytest.raises(ValueError):
        mcp_remote.normalize_base(raw)


# --------------------------------------------------------------------------
# Metadata and the 401
# --------------------------------------------------------------------------
def test_metadata_uses_the_public_url_not_the_request(remote):
    headers = {'Host': 'internal:8080', 'X-Forwarded-Host': 'evil.example',
               'X-Forwarded-Proto': 'http'}
    prm = remote.get('/.well-known/oauth-protected-resource/mcp', headers=headers)
    asm = remote.get('/.well-known/oauth-authorization-server', headers=headers)
    assert prm.status_code == asm.status_code == 200
    assert prm.get_json()['resource'] == RESOURCE
    assert prm.get_json()['authorization_servers'] == [PUBLIC]
    assert asm.get_json()['issuer'] == PUBLIC
    assert asm.get_json()['token_endpoint'] == PUBLIC + '/oauth/token'
    assert asm.get_json()['code_challenge_methods_supported'] == ['S256']
    assert prm.headers['Access-Control-Allow-Origin'] == '*'


def test_unauthenticated_mcp_gets_the_challenge(remote):
    response = rpc(remote, None, 'initialize')
    assert response.status_code == 401
    challenge = response.headers['WWW-Authenticate']
    assert challenge == (f'Bearer resource_metadata="{PUBLIC}/.well-known/'
                         'oauth-protected-resource/mcp", scope="docist"')
    assert 'WWW-Authenticate' in response.headers['Access-Control-Expose-Headers']


def test_mcp_ignores_the_session_cookie(remote, make_user):
    sign_in(remote, make_user())
    assert rpc(remote, None, 'tools/list').status_code == 401


def test_bad_token_challenge_says_invalid_token(remote):
    response = rpc(remote, 'dmcp_at_nope', 'tools/list')
    assert response.status_code == 401
    assert response.headers['WWW-Authenticate'].startswith('Bearer error="invalid_token"')


def test_cors_preflight(remote):
    response = remote.options('/mcp', headers={
        'Origin': 'https://claude.ai', 'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'Authorization, Mcp-Param-Region'})
    assert response.status_code == 200
    assert response.headers['Access-Control-Allow-Origin'] == '*'
    allowed = response.headers['Access-Control-Allow-Headers']
    for header in ('Authorization', 'MCP-Protocol-Version', 'Mcp-Session-Id', 'Mcp-Method',
                   'Mcp-Name', 'Mcp-Param-Region'):
        assert header in allowed
    assert 'Access-Control-Allow-Credentials' not in response.headers


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------
@pytest.fixture
def token(remote, make_user):
    _reg, tokens = connect(remote, make_user())
    return tokens['access_token']


@pytest.mark.parametrize('asked, answered', [('2025-11-25', '2025-11-25'),
                                             ('2025-06-18', '2025-06-18'),
                                             ('2025-03-26', '2025-03-26'),
                                             ('2024-11-05', '2025-11-25')])
def test_initialize_negotiates_a_legacy_version(remote, token, asked, answered):
    response = rpc(remote, token, 'initialize', {
        'protocolVersion': asked, 'capabilities': {},
        'clientInfo': {'name': 't', 'version': '1'}})
    assert response.status_code == 200
    assert response.content_type == 'application/json'
    result = response.get_json()['result']
    assert result['protocolVersion'] == answered
    assert result['capabilities'] == {'tools': {'listChanged': False}}
    assert 'Mcp-Session-Id' not in response.headers


def test_notification_is_202_without_body(remote, token):
    response = remote.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                           headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 202 and response.data == b''


def test_ping_and_unknown_method(remote, token):
    assert rpc(remote, token, 'ping').get_json()['result'] == {}
    body = rpc(remote, token, 'resources/list').get_json()
    assert body['error']['code'] == -32601


def test_legacy_header_without_version_means_2025_03_26(remote, token):
    response = remote.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                           headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 200


def test_unsupported_legacy_header_is_400(remote, token):
    response = rpc(remote, token, 'tools/list', headers={'MCP-Protocol-Version': '2030-01-01'})
    assert response.status_code == 400


def _modern(remote, token, method, params=None, headers=None, version='2026-07-28'):
    params = dict(params or {})
    params['_meta'] = {'io.modelcontextprotocol/protocolVersion': version}
    base = {'MCP-Protocol-Version': version, 'Mcp-Method': method}
    if method == 'tools/call':
        base['Mcp-Name'] = params['name']
    base.update(headers or {})
    return rpc(remote, token, method, params, headers=base)


def test_modern_discover_and_list(remote, token):
    discover = _modern(remote, token, 'server/discover').get_json()['result']
    assert discover['resultType'] == 'complete'
    assert discover['supportedVersions'][0] == '2026-07-28'
    assert discover['_meta']['io.modelcontextprotocol/serverInfo']['name'] == 'docist'
    listed = _modern(remote, token, 'tools/list').get_json()['result']
    assert listed['ttlMs'] > 0 and listed['cacheScope'] in ('public', 'private')
    assert [t['name'] for t in listed['tools']][0] == 'docist_list_files'


@pytest.mark.parametrize('headers, code', [
    ({'Mcp-Method': 'tools/list'}, -32020),
    ({'MCP-Protocol-Version': '2025-11-25'}, -32020),
    ({'Mcp-Name': 'docist_merge'}, -32020),
])
def test_modern_header_mismatch(remote, token, headers, code):
    response = _modern(remote, token, 'tools/call', {'name': 'docist_list_files',
                                                     'arguments': {}}, headers=headers)
    assert response.status_code == 400
    assert response.get_json()['error']['code'] == code


def test_modern_base64_name_header(remote, token):
    response = _modern(remote, token, 'tools/call', {'name': 'docist_list_files',
                                                     'arguments': {}},
                       headers={'Mcp-Name': '=?base64?ZG9jaXN0X2xpc3RfZmlsZXM=?='})
    assert response.status_code == 200


def test_modern_unsupported_version(remote, token):
    response = _modern(remote, token, 'tools/list', version='2099-01-01')
    assert response.status_code == 400
    error = response.get_json()['error']
    assert error['code'] == -32022 and '2026-07-28' in error['data']['supported']


def test_modern_unknown_method_is_404(remote, token):
    response = _modern(remote, token, 'prompts/list')
    assert response.status_code == 404 and response.get_json()['error']['code'] == -32601


@pytest.mark.parametrize('body, status', [
    (b'not json', 400), (b'[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]', 400),
    (b'{"id": 1, "method": "ping"}', 400)])
def test_malformed_messages(remote, token, body, status):
    response = remote.post('/mcp', data=body, content_type='application/json',
                           headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == status


def test_get_and_delete_are_405_and_wrong_content_type_415(remote, token):
    auth = {'Authorization': f'Bearer {token}'}
    assert remote.get('/mcp', headers=auth).status_code == 405
    assert remote.delete('/mcp', headers=auth).status_code == 405
    response = remote.post('/mcp', data='x', content_type='text/plain', headers=auth)
    assert response.status_code == 415


@pytest.mark.parametrize('origin, status', [('https://claude.ai', 200),
                                            ('http://localhost:6274', 200),
                                            ('http://evil.example', 403),
                                            ('null', 403)])
def test_origin_check(remote, token, origin, status):
    response = rpc(remote, token, 'tools/list', headers={'Origin': origin})
    assert response.status_code == status


def test_per_connection_throttle(remote, token):
    app.config['OAUTH_THROTTLE_FORCE'] = True
    codes = [rpc(remote, token, 'ping').status_code for _ in range(121)]
    assert codes[-1] == 429 and 429 not in codes[:120]


def test_mcp_posts_skip_the_per_ip_limit(remote, token):
    app.config['RATE_LIMIT_FORCE'] = True
    from utils.ratelimit import RateLimiter
    saved = app.limiter
    app.limiter = RateLimiter(2, 60)
    try:
        assert all(rpc(remote, token, 'ping').status_code == 200 for _ in range(5))
        codes = [remote.post('/api/v1/print/booklet').status_code for _ in range(3)]
        assert codes == [401, 401, 429]     # the IP's two POSTs were still unspent
    finally:
        app.limiter = saved
        app.config.pop('RATE_LIMIT_FORCE', None)


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------
def test_tools_match_the_local_server(remote, token):
    from mcp_remote.tools import catalog
    tools = rpc(remote, token, 'tools/list').get_json()['result']['tools']
    by_name = {tool['name']: tool for tool in tools}
    for spec in catalog.TOOLS:
        tool = by_name[spec.name]
        assert tool['title'] == spec.title
        props = tool['inputSchema']['properties']
        for option, schema in spec.options.items():
            assert props[option] == schema
        assert ('file_ids' if spec.many else 'file_id') in tool['inputSchema']['required']


def test_list_files_and_a_tool_call(remote, make_user, pdf):
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    listing = call_tool(remote, tokens['access_token'], 'docist_list_files', {})
    assert listing['structuredContent']['files'][0]['file_id'] == file_id
    assert listing['structuredContent']['upload_url'] == PUBLIC + '/files'

    result = call_tool(remote, tokens['access_token'], 'docist_extract_pages',
                       {'file_id': file_id, 'ranges': '2'})
    assert result['isError'] is False, result
    data = result['structuredContent']
    assert data['name'] == 'two_extracted.pdf'
    assert data['download_url'] == f"{PUBLIC}/files/{data['file_id']}"
    assert [b['type'] for b in result['content']] == ['text', 'resource_link']

    sign_in(remote, user)
    download = remote.get(f"/files/{data['file_id']}")
    assert download.status_code == 200 and download.data.startswith(b'%PDF')


def test_results_chain_into_the_next_tool(remote, make_user, pdf):
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    first = call_tool(remote, tokens['access_token'], 'docist_watermark',
                      {'file_id': file_id, 'text': 'DRAFT'})['structuredContent']
    second = call_tool(remote, tokens['access_token'], 'docist_merge',
                       {'file_ids': [first['file_id'], file_id],
                        'output_name': 'packet'})['structuredContent']
    assert second['name'] == 'packet.pdf'


def test_text_results_come_back_inline(remote, make_user, pdf):
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    result = call_tool(remote, tokens['access_token'], 'docist_extract_text',
                       {'file_id': file_id})
    inline = [b for b in result['content'] if b['type'] == 'resource']
    assert 'RemoteMarker page 2' in inline[0]['resource']['text']


def test_2025_03_26_clients_get_no_resource_link(remote, make_user, pdf):
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    response = rpc(remote, tokens['access_token'], 'tools/call',
                   {'name': 'docist_booklet', 'arguments': {'file_id': file_id}},
                   headers={'MCP-Protocol-Version': '2025-03-26'})
    types = [b['type'] for b in response.get_json()['result']['content']]
    assert 'resource_link' not in types


@pytest.mark.parametrize('arguments, words', [
    ({}, 'Missing required argument: file_id'),
    ({'file_id': 'x', 'paper': 'tabloid'}, 'paper must be one of'),
    ({'file_id': 'x', 'surprise': 1}, 'Unknown argument'),
    ({'file_id': 7}, 'file_id must be string'),
])
def test_bad_arguments_are_tool_errors(remote, token, arguments, words):
    result = call_tool(remote, token, 'docist_booklet', arguments)
    assert result['isError'] is True and words in result_text(result)


def test_unknown_tool_is_a_protocol_error(remote, token):
    body = rpc(remote, token, 'tools/call', {'name': 'rm_rf', 'arguments': {}}).get_json()
    assert body['error']['code'] == -32602


def test_wrong_type_is_refused_before_any_operation(remote, make_user, metered):
    metered(free=5)
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'notes.md', b'# Hello\n')
    result = call_tool(remote, tokens['access_token'], 'docist_booklet', {'file_id': file_id})
    assert result['isError'] and 'Unsupported file type' in result_text(result)
    with app.app_context():
        assert Usage.get(f'u:{user.id}', today()) == 0


def test_api_errors_come_back_as_tool_errors(remote, make_user, pdf):
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    result = call_tool(remote, tokens['access_token'], 'docist_extract_pages',
                       {'file_id': file_id, 'ranges': '9'})
    assert result['isError'] and '9' in result_text(result)


# --------------------------------------------------------------------------
# The daily limit
# --------------------------------------------------------------------------
def test_daily_limit_applies_to_mcp_calls(remote, make_user, metered, pdf):
    metered(free=2)
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    access = tokens['access_token']
    for left in (1, 0):
        result = call_tool(remote, access, 'docist_booklet', {'file_id': file_id})
        assert not result['isError'], result
        assert result['structuredContent']['operations_left_today'] == left
    refused = call_tool(remote, access, 'docist_booklet', {'file_id': file_id})
    assert refused['isError']
    assert 'Daily limit reached.' in result_text(refused)
    assert 'midnight UTC' in result_text(refused)
    # Listing files and the protocol itself cost nothing.
    assert not call_tool(remote, access, 'docist_list_files', {})['isError']
    assert rpc(remote, access, 'tools/list').status_code == 200
    with app.app_context():
        assert Usage.get(f'u:{user.id}', today()) == 2


def test_mcp_and_api_share_one_daily_count(remote, make_user, metered, pdf):
    metered(free=2)
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    with app.app_context():
        from models import ApiKey
        raw, _key = ApiKey.issue(db.session.get(User, user.id), 'k')
        db.session.commit()
    api = remote.post('/api/v1/print/booklet', headers={'Authorization': f'Bearer {raw}'},
                      data={'file': (io.BytesIO(pdf), 'two.pdf')},
                      content_type='multipart/form-data')
    assert api.status_code == 200 and api.headers['X-Docist-Usage-Remaining'] == '1'
    assert not call_tool(remote, tokens['access_token'], 'docist_booklet',
                         {'file_id': file_id})['isError']
    assert call_tool(remote, tokens['access_token'], 'docist_booklet',
                     {'file_id': file_id})['isError']


def test_failed_calls_cost_nothing(remote, make_user, metered, pdf):
    metered(free=2)
    user = make_user()
    _reg, tokens = connect(remote, user)
    file_id = upload(remote, user, 'two.pdf', pdf)
    for _ in range(3):
        call_tool(remote, tokens['access_token'], 'docist_extract_pages',
                  {'file_id': file_id, 'ranges': '99'})
    with app.app_context():
        assert Usage.get(f'u:{user.id}', today()) == 0


# --------------------------------------------------------------------------
# Ownership
# --------------------------------------------------------------------------
def test_one_users_token_never_reaches_another_users_files(remote, make_user, pdf):
    alice, bob = make_user('alice@x.io'), make_user('bob@x.io')
    _reg, alice_tokens = connect(remote, alice)
    _reg, bob_tokens = connect(remote, bob)
    alice_file = upload(remote, alice, 'alice.pdf', pdf)
    made = call_tool(remote, alice_tokens['access_token'], 'docist_booklet',
                     {'file_id': alice_file})['structuredContent']

    bob_list = call_tool(remote, bob_tokens['access_token'], 'docist_list_files', {})
    assert bob_list['structuredContent']['files'] == []
    for file_id in (alice_file, made['file_id']):
        result = call_tool(remote, bob_tokens['access_token'], 'docist_booklet',
                           {'file_id': file_id})
        assert result['isError'] and 'No file with id' in result_text(result)
        merged = call_tool(remote, bob_tokens['access_token'], 'docist_merge',
                           {'file_ids': [file_id]})
        assert merged['isError']

    sign_in(remote, bob)
    assert remote.get(made['download_url'].replace(PUBLIC, '')).status_code == 404
    assert remote.post(f"/files/{alice_file}/delete",
                       data={'csrf_token': 'test-csrf'}).status_code == 404
    # The shared /download endpoint refuses it too.
    from utils.naming import display_name
    stored = [p.name for p in remote.output_dir.iterdir() if p.name.startswith(made['file_id'])]
    assert stored and display_name(stored[0])
    assert remote.get('/download', query_string={'filename': stored[0]}).status_code == 404
    sign_out(remote)
    assert remote.get(made['download_url'].replace(PUBLIC, '')).status_code == 302  # to login


def test_internal_identity_cannot_be_injected_by_a_client(remote, make_user, pdf):
    user = make_user()
    response = remote.post('/api/v1/print/booklet',
                           headers={'docist.mcp_user_id': str(user.id),
                                    'Docist-Mcp-User-Id': str(user.id)},
                           data={'file': (io.BytesIO(pdf), 'two.pdf')},
                           content_type='multipart/form-data')
    assert response.status_code == 401


# --------------------------------------------------------------------------
# The Files page
# --------------------------------------------------------------------------
def test_files_page_needs_login(remote):
    response = remote.get('/files')
    assert response.status_code == 302 and response.headers['Location'].startswith('/login')


def test_files_upload_checks_content_and_type(remote, make_user, pdf):
    user = make_user()
    sign_in(remote, user)
    for name, data in (('fake.pdf', b'MZ not a pdf'), ('tool.exe', b'MZ')):
        response = remote.post('/files', data={'files[]': (io.BytesIO(data), name),
                                               'csrf_token': 'test-csrf'},
                               content_type='multipart/form-data', follow_redirects=True)
        assert name in response.get_data(as_text=True)
    assert [p for p in remote.output_dir.iterdir() if not p.name.startswith('.')] == []
    upload(remote, user, 'ok.pdf', pdf)
    sign_in(remote, user)
    page = remote.get('/files').get_data(as_text=True)
    assert 'ok.pdf' in page


def test_files_upload_needs_csrf(remote, make_user, csrf_on, pdf):
    sign_in(remote, make_user())
    response = remote.post('/files', data={'files[]': (io.BytesIO(pdf), 'a.pdf')},
                           content_type='multipart/form-data')
    assert response.status_code == 400


def test_files_cap(remote, make_user, pdf, monkeypatch):
    from mcp_remote import files as store
    monkeypatch.setattr(store, 'MAX_FILES', 2)
    user = make_user()
    _reg, tokens = connect(remote, user)
    upload(remote, user, 'a.pdf', pdf)
    file_id = upload(remote, user, 'b.pdf', pdf)
    result = call_tool(remote, tokens['access_token'], 'docist_booklet', {'file_id': file_id})
    assert result['isError'] and 'already have 2 files' in result_text(result)


def test_delete_a_file(remote, make_user, pdf):
    user = make_user()
    file_id = upload(remote, user, 'gone.pdf', pdf)
    sign_in(remote, user)
    assert remote.post(f'/files/{file_id}/delete',
                       data={'csrf_token': 'test-csrf'}).status_code == 302
    assert remote.get(f'/files/{file_id}').status_code == 404


def test_unused_names_stay_unused():
    # The throttles this module adds don't collide with the login ones.
    assert set(oauth.limiters).isdisjoint({'login_ip', 'login_email', 'signup_ip'})
