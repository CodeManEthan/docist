"""Helpers for the remote MCP tests: switch the feature on, connect an app as
a user the way a client would (register, consent, PKCE, token), and talk MCP.
"""
import base64
import hashlib
import io
import secrets
from urllib.parse import parse_qs, urlsplit

import app as flask_app_module
from mcp_remote import oauth
from models import OAuthToken, db

PUBLIC = 'https://docist.example'
RESOURCE = PUBLIC + '/mcp'
REDIRECT = 'http://localhost:7777/callback'
LEGACY = {'MCP-Protocol-Version': '2025-11-25', 'Accept': 'application/json, text/event-stream'}


def pkce():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b'=').decode()


def remote_on():
    """Switch the feature on at PUBLIC with fresh throttles; returns a
    function that restores the config (the ``remote`` fixture in conftest)."""
    app = flask_app_module.app
    saved = {key: app.config.get(key) for key in ('MCP_REMOTE', 'PUBLIC_BASE_URL')}
    app.config.update(MCP_REMOTE=True, PUBLIC_BASE_URL=PUBLIC)
    oauth.reset_throttles()

    def restore():
        app.config.update(saved)
        app.config.pop('OAUTH_THROTTLE_FORCE', None)
        oauth.reset_throttles()
    return restore


def register(client, **overrides):
    meta = {'client_name': 'Test Assistant', 'redirect_uris': [REDIRECT],
            'token_endpoint_auth_method': 'none',
            'grant_types': ['authorization_code', 'refresh_token']}
    meta.update(overrides)
    response = client.post('/oauth/register', json=meta)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def sign_in(client, user):
    with client.session_transaction() as sess:
        sess['uid'] = user.id
        sess['epoch'] = user.session_epoch
        sess['csrf'] = 'test-csrf'


def authorize_params(client_id, challenge, **overrides):
    params = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': REDIRECT,
              'code_challenge': challenge, 'code_challenge_method': 'S256',
              'state': 'xyz', 'resource': RESOURCE, 'scope': 'docist'}
    params.update(overrides)
    return {key: value for key, value in params.items() if value is not None}


def approve(client, user, client_id, challenge, **overrides):
    """Sign ``user`` in, press Allow; returns the redirect's query dict."""
    sign_in(client, user)
    params = authorize_params(client_id, challenge, **overrides)
    response = client.post('/oauth/authorize',
                           data={**params, 'decision': 'allow', 'csrf_token': 'test-csrf'})
    assert response.status_code == 302, response.data
    location = response.headers['Location']
    assert location.startswith(REDIRECT + '?')
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


def token_request(client, **form):
    return client.post('/oauth/token', data=form)


def connect(client, user, registration=None):
    """Connect a new app as ``user``; returns (registration, tokens)."""
    registration = registration or register(client)
    verifier, challenge = pkce()
    query = approve(client, user, registration['client_id'], challenge)
    response = token_request(client, grant_type='authorization_code', code=query['code'],
                             code_verifier=verifier, redirect_uri=REDIRECT,
                             client_id=registration['client_id'], resource=RESOURCE)
    assert response.status_code == 200, response.get_json()
    sign_out(client)
    return registration, response.get_json()


def sign_out(client):
    with client.session_transaction() as sess:
        sess.pop('uid', None)
        sess.pop('epoch', None)


def rpc(client, token, method, params=None, msg_id=1, headers=None):
    body = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
    if params is not None:
        body['params'] = params
    all_headers = dict(LEGACY)
    if token is not None:
        all_headers['Authorization'] = f'Bearer {token}'
    all_headers.update(headers or {})
    return client.post('/mcp', json=body, headers=all_headers)


def call_tool(client, token, name, arguments):
    response = rpc(client, token, 'tools/call', {'name': name, 'arguments': arguments})
    assert response.status_code == 200, response.data
    return response.get_json()['result']


def result_text(result):
    return ' '.join(block.get('text', '') for block in result['content'])


def upload(client, user, name, data):
    """Upload a file for ``user`` through the Files page; returns its id."""
    sign_in(client, user)
    response = client.post('/files', data={'files[]': (io.BytesIO(data), name),
                                           'csrf_token': 'test-csrf'},
                           content_type='multipart/form-data')
    assert response.status_code == 302
    sign_out(client)
    from mcp_remote import files as store
    from models import User
    with flask_app_module.app.app_context():
        owner = db.session.get(User, user.id)
        with flask_app_module.app.test_request_context():
            infos = [info for info in store.list_files(owner) if info.name == name]
    assert infos, f'{name} was not stored'
    return infos[0].id


def expire_tokens(kind=None):
    from models import utcnow
    from datetime import timedelta
    with flask_app_module.app.app_context():
        query = db.update(OAuthToken).values(expires_at=utcnow() - timedelta(seconds=1))
        if kind:
            query = query.where(OAuthToken.kind == kind)
        db.session.execute(query)
        db.session.commit()
