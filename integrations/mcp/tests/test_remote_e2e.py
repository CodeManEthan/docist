"""The remote MCP endpoint, end to end, the way a real client uses it.

One live Docist (the repository's app) runs behind a reverse proxy with
DOCIST_MCP_REMOTE on. The test then does what an assistant's connector does,
in order, through the official MCP Python SDK wherever the SDK does it:

  1. an unauthenticated POST to /mcp gets a 401 whose WWW-Authenticate names
     the protected resource metadata; that document and the authorization
     server metadata are fetched without redirects, and their issuer and
     resource are the public URL exactly;
  2. the SDK's OAuth client registers itself (RFC 7591), sends a scripted
     browser to the authorization URL (sign in, consent page, Allow) with
     PKCE and the resource indicator, and swaps the code for tokens;
  3. on the same endpoint it runs ``initialize``, ``tools/list`` and real
     tool calls on a file the person put on /files, legacy era, then a
     modern (2026-07-28) connection with the same tokens;
  4. the access token is made to look expired, so the SDK refreshes it, and
     calls keep working with the rotated token;
  5. the refresh token is revoked, and the next call with the access token
     from that grant is refused.

Along the way it checks what most often makes a client say "unable to
connect" after a sign-in that seemed to work: CORS preflight and exposed
headers, content types, and the protocol version headers (the endpoint is
stateless: it never issues an Mcp-Session-Id).
"""
import asyncio
import re
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from pydantic import AnyUrl
from pypdf import PdfReader

from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

from conftest import SAMPLES

REDIRECT = 'http://localhost:53682/callback'


class _Inputs(HTMLParser):
    """Every <input> in a page: name -> value (the last one wins)."""

    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('input', 'meta') and attrs.get('name'):
            self.fields[attrs['name']] = attrs.get('value', attrs.get('content', ''))


def form_fields(html):
    parser = _Inputs()
    parser.feed(html)
    return parser.fields


class Browser:
    """The person's browser: a cookie jar that signs in to Docist and clicks
    Allow on the consent page."""

    def __init__(self, public, email, password):
        self.public = public
        self.http = httpx.Client(base_url=public, follow_redirects=False, timeout=60)
        self.email, self.password = email, password
        self.consent_pages = 0

    def csrf(self, path):
        page = self.http.get(path)
        assert page.status_code == 200, page.text
        return form_fields(page.text).get('csrf-token') or form_fields(page.text)['csrf_token']

    def sign_in(self):
        token = self.csrf('/login')
        response = self.http.post('/login', data={'email': self.email, 'password': self.password,
                                                  'csrf_token': token, 'next': '/account'})
        assert response.status_code == 302, response.text

    def upload(self, path):
        token = self.csrf('/files')
        with open(path, 'rb') as handle:
            response = self.http.post('/files', data={'csrf_token': token},
                                      files={'file': (path.name, handle)})
        assert response.status_code == 303, response.text
        assert response.headers['location'] == '/files'

    def approve(self, authorization_url):
        """Open the authorization URL, sign in when asked, press Allow.
        Returns the redirect back to the app."""
        assert authorization_url.startswith(self.public + '/oauth/authorize?')
        response = self.http.get(authorization_url)
        if response.status_code == 302 and response.headers['location'].startswith('/login'):
            # Signed out: the login page, then straight back to the consent page.
            login = self.http.get(response.headers['location'])
            fields = form_fields(login.text)
            assert fields['next'].startswith('/oauth/authorize?')
            done = self.http.post('/login', data={
                'email': self.email, 'password': self.password,
                'csrf_token': fields['csrf_token'], 'next': fields['next']})
            assert done.status_code == 302
            assert done.headers['location'].startswith('/oauth/authorize?')
            response = self.http.get(done.headers['location'])
        assert response.status_code == 200, response.text
        assert 'frame-ancestors' in response.headers['content-security-policy']
        self.consent_pages += 1
        fields = form_fields(response.text)
        fields.pop('csrf-token', None)
        fields['decision'] = 'allow'
        done = self.http.post('/oauth/authorize', data=fields)
        assert done.status_code == 302, done.text
        return done.headers['location']


class MemoryStorage:
    def __init__(self):
        self.tokens = None
        self.client_info = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client_info

    async def set_client_info(self, client_info):
        self.client_info = client_info


def make_provider(remote, browser, storage):
    redirects = []

    async def redirect_handler(url):
        redirects.append(browser.approve(url))

    async def callback_handler():
        query = parse_qs(urlsplit(redirects[-1]).query)
        assert 'error' not in query, query
        return AuthorizationCodeResult(code=query['code'][0], state=query['state'][0],
                                       iss=query['iss'][0])

    metadata = OAuthClientMetadata(
        client_name='Docist e2e test client',
        redirect_uris=[AnyUrl(REDIRECT)],
        grant_types=['authorization_code', 'refresh_token'],
        response_types=['code'],
        token_endpoint_auth_method='none',
    )
    provider = OAuthClientProvider(server_url=remote['public'] + '/mcp',
                                   client_metadata=metadata, storage=storage,
                                   redirect_handler=redirect_handler,
                                   callback_handler=callback_handler)
    return provider, redirects


def sdk_client(remote, provider, mode):
    http = httpx2.AsyncClient(auth=provider, timeout=120)
    transport = streamable_http_client(remote['public'] + '/mcp', http_client=http)
    return Client(transport, mode=mode), http


def test_discovery_from_the_401(docist_remote):
    public = docist_remote['public']
    http = httpx.Client(follow_redirects=False, timeout=30)

    response = http.post(public + '/mcp', json={
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-11-25', 'capabilities': {},
                   'clientInfo': {'name': 'probe', 'version': '1'}}},
        headers={'Accept': 'application/json, text/event-stream'})
    assert response.status_code == 401
    challenge = response.headers['www-authenticate']
    assert challenge.startswith('Bearer ')
    metadata_url = re.search(r'resource_metadata="([^"]+)"', challenge).group(1)
    assert metadata_url == public + '/.well-known/oauth-protected-resource/mcp'

    prm = http.get(metadata_url)
    assert prm.status_code == 200          # served directly: never a redirect
    assert prm.headers['content-type'].startswith('application/json')
    assert prm.json()['resource'] == public + '/mcp'
    assert prm.json()['authorization_servers'] == [public]
    assert http.get(public + '/.well-known/oauth-protected-resource').json() == prm.json()

    asm = http.get(public + '/.well-known/oauth-authorization-server')
    assert asm.status_code == 200
    assert asm.headers['content-type'].startswith('application/json')
    body = asm.json()
    assert body['issuer'] == public        # no trailing slash, the public scheme and host
    for key in ('authorization_endpoint', 'token_endpoint', 'registration_endpoint',
                'revocation_endpoint'):
        assert body[key].startswith(public + '/oauth/'), body[key]
    assert body['code_challenge_methods_supported'] == ['S256']
    assert body['authorization_response_iss_parameter_supported'] is True

    # A browser-based client's preflight, and what it may read back.
    preflight = http.options(public + '/mcp', headers={
        'Origin': 'https://claude.ai', 'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'authorization, content-type, mcp-protocol-version, '
                                          'mcp-method, mcp-name'})
    assert preflight.status_code == 200
    assert preflight.headers['access-control-allow-origin'] == '*'
    allowed = preflight.headers['access-control-allow-headers'].lower()
    for header in ('authorization', 'content-type', 'mcp-protocol-version', 'mcp-method',
                   'mcp-name'):
        assert header in allowed
    assert 'POST' in preflight.headers['access-control-allow-methods']
    exposed = response.headers['access-control-expose-headers'].lower()
    assert 'www-authenticate' in exposed and 'mcp-protocol-version' in exposed
    assert 'mcp-session-id' not in exposed


def test_whole_connection_like_a_real_client(docist_remote, tmp_path):
    remote = docist_remote
    browser = Browser(remote['public'], remote['emails']['good'], remote['password'])
    storage = MemoryStorage()
    provider, redirects = make_provider(remote, browser, storage)

    async def legacy_session():
        client, http = sdk_client(remote, provider, 'legacy')
        async with http, client:
            init = (client.protocol_version, client.server_info)
            assert client.protocol_version == '2025-11-25'
            assert client.server_info.name == 'docist'
            assert 'docist_list_files' in client.instructions
            tools = (await client.list_tools()).tools
            listing = await client.call_tool('docist_list_files', {})
            return init, tools, listing

    # The person has a file in Docist before asking (the upload page).
    browser.sign_in()
    browser.upload(SAMPLES / 'sample-report.pdf')

    init, tools, listing = asyncio.run(legacy_session())
    assert len(redirects) == 1 and browser.consent_pages == 1
    assert storage.client_info is not None and storage.tokens.refresh_token
    names = {tool.name for tool in tools}
    assert {'docist_merge', 'docist_convert', 'docist_booklet', 'docist_list_files'} <= names
    assert not listing.is_error
    files = listing.structured_content['files']
    assert [f['name'] for f in files] == ['sample-report.pdf']
    file_id = files[0]['file_id']

    # A real tool call, and the result downloaded by its owner's browser.
    async def booklet():
        client, http = sdk_client(remote, provider, 'legacy')
        async with http, client:
            return await client.call_tool('docist_booklet', {'file_id': file_id,
                                                             'paper': 'a4'})
    result = asyncio.run(booklet())
    assert not result.is_error, result.content
    data = result.structured_content
    assert data['name'].endswith('.pdf') and data['pages'] >= 1
    assert data['download_url'] == f"{remote['public']}/files/{data['file_id']}"
    assert 'operations left today' in data['summary']
    links = [block for block in result.content if block.type == 'resource_link']
    assert links and str(links[0].uri) == data['download_url']
    download = browser.http.get(data['download_url'])
    assert download.status_code == 200
    out = tmp_path / 'booklet.pdf'
    out.write_bytes(download.content)
    assert len(PdfReader(str(out)).pages) == data['pages']
    # The result is one of the person's files now, for the next call.
    assert out.read_bytes() == download.content

    # The modern era, statelessly, with the same tokens: no new sign-in.
    async def modern():
        client, http = sdk_client(remote, provider, '2026-07-28')
        async with http, client:
            tools = (await client.list_tools()).tools
            text = await client.call_tool('docist_extract_text', {'file_id': file_id})
            return tools, text
    modern_tools, text = asyncio.run(modern())
    assert {tool.name for tool in modern_tools} == names
    assert not text.is_error
    assert not text.is_error, text.content
    inline = [block for block in text.content if block.type == 'resource']
    assert inline and inline[0].resource.text.strip()
    assert len(redirects) == 1

    # Refresh: the SDK sees an expired access token and rotates both tokens.
    old_access, old_refresh = storage.tokens.access_token, storage.tokens.refresh_token
    provider.context.token_expiry_time = time.time() - 1
    _init, _tools, listing = asyncio.run(legacy_session())
    assert not listing.is_error
    assert storage.tokens.access_token != old_access
    assert storage.tokens.refresh_token != old_refresh
    assert len(redirects) == 1          # refreshed, not signed in again

    # The old refresh token no longer works on its own (it was rotated).
    client_id = storage.client_info.client_id
    reuse = httpx.post(remote['public'] + '/oauth/token', data={
        'grant_type': 'refresh_token', 'refresh_token': old_refresh, 'client_id': client_id})
    assert reuse.status_code == 400 and reuse.json()['error'] == 'invalid_grant'

    # Reusing it revoked the whole grant, as it must: so connect once more,
    # then revoke on purpose and check the next call is refused.
    refused = httpx.post(remote['public'] + '/mcp', json={
        'jsonrpc': '2.0', 'id': 9, 'method': 'tools/list'},
        headers={'Authorization': f'Bearer {storage.tokens.access_token}',
                 'MCP-Protocol-Version': '2025-11-25'})
    assert refused.status_code == 401
    assert 'error="invalid_token"' in refused.headers['www-authenticate']

    _init, _tools, listing = asyncio.run(legacy_session())
    assert not listing.is_error and len(redirects) == 2

    access = storage.tokens.access_token
    revoked = httpx.post(remote['public'] + '/oauth/revoke', data={
        'token': storage.tokens.refresh_token, 'token_type_hint': 'refresh_token',
        'client_id': client_id})
    assert revoked.status_code == 200
    after = httpx.post(remote['public'] + '/mcp', json={
        'jsonrpc': '2.0', 'id': 10, 'method': 'tools/list'},
        headers={'Authorization': f'Bearer {access}', 'MCP-Protocol-Version': '2025-11-25',
                 'Accept': 'application/json, text/event-stream'})
    assert after.status_code == 401
    assert 'error="invalid_token"' in after.headers['www-authenticate']


def test_raw_wire_details(docist_remote):
    """Headers and content types on the authenticated endpoint, checked on
    the wire rather than through the SDK, which forgives some of them."""
    remote = docist_remote
    browser = Browser(remote['public'], remote['emails']['good'], remote['password'])
    storage = MemoryStorage()
    provider, _redirects = make_provider(remote, browser, storage)

    async def connect():
        client, http = sdk_client(remote, provider, 'legacy')
        async with http, client:
            await client.list_tools()
    asyncio.run(connect())
    auth = {'Authorization': f'Bearer {storage.tokens.access_token}',
            'Accept': 'application/json, text/event-stream'}
    http = httpx.Client(base_url=remote['public'], timeout=30, follow_redirects=False)

    init = http.post('/mcp', headers=auth, json={
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                   'clientInfo': {'name': 'wire', 'version': '1'}}})
    assert init.status_code == 200
    assert init.headers['content-type'] == 'application/json'
    assert init.json()['result']['protocolVersion'] == '2025-06-18'
    assert 'mcp-session-id' not in init.headers        # stateless: no session to carry

    note = http.post('/mcp', headers=auth, json={'jsonrpc': '2.0',
                                                 'method': 'notifications/initialized'})
    assert note.status_code == 202 and note.content == b''

    wrong = http.post('/mcp', headers={**auth, 'MCP-Protocol-Version': '1999-01-01'},
                      json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
    assert wrong.status_code == 400

    modern = http.post('/mcp', headers={**auth, 'MCP-Protocol-Version': '2026-07-28',
                                        'Mcp-Method': 'server/discover'},
                       json={'jsonrpc': '2.0', 'id': 3, 'method': 'server/discover', 'params': {
                           '_meta': {'io.modelcontextprotocol/protocolVersion': '2026-07-28'}}})
    assert modern.status_code == 200
    assert '2026-07-28' in modern.json()['result']['supportedVersions']

    assert http.get('/mcp', headers=auth).status_code == 405
    assert http.delete('/mcp', headers=auth).status_code == 405
    rebinding = http.post('/mcp', headers={**auth, 'Origin': 'http://evil.example'},
                          json={'jsonrpc': '2.0', 'id': 4, 'method': 'tools/list'})
    assert rebinding.status_code == 403


@pytest.mark.parametrize('path', ['/mcp', '/oauth/register', '/oauth/token'])
def test_endpoints_are_on_through_the_proxy(docist_remote, path):
    response = httpx.post(docist_remote['public'] + path, json={})
    assert response.status_code in (400, 401)
