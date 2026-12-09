"""Helpers for the connector's endpoint tests: a connected app's tokens made
through the real sign-in (register, consent, token), or rows written
directly, and MCP messages of both protocol eras."""
import json
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import app as flask_app_module
from mcp_remote import oauth
from models import OAuthClient, OAuthGrant, OAuthToken, db, hash_token, utcnow

app = flask_app_module.app
ISSUER = 'https://docist.example'
REDIRECT = 'https://app.example/cb'
MODERN = '2026-07-28'
LEGACY = ('2025-11-25', '2025-06-18', '2025-03-26')
JSON_ACCEPT = 'application/json, text/event-stream'


def in_app(fn):
    with app.app_context():
        return fn()


def sign_in(client, user, base_url=ISSUER):
    """Sign ``client`` in as ``user`` for the host of ``base_url``."""
    with client.session_transaction(base_url=base_url) as sess:
        sess['uid'] = user.id
        sess['epoch'] = user.session_epoch


def connect(client, user, login=None, resource=None, base_url=ISSUER):
    """Sign ``user`` in on ``client`` and connect an app through the real
    endpoints: register, Allow, redeem. Returns the token response."""
    if login is not None:
        login(client, user)
    sign_in(client, user, base_url)
    reg = client.post('/oauth/register', base_url=base_url, data=json.dumps(
        {'client_name': 'Test App', 'redirect_uris': [REDIRECT]}),
        content_type='application/json')
    assert reg.status_code == 201, reg.get_json()
    client_id = reg.get_json()['client_id']
    verifier = secrets.token_urlsafe(48)
    params = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': REDIRECT,
              'code_challenge': oauth.s256(verifier), 'code_challenge_method': 'S256',
              'state': 's', 'scope': 'docist'}
    if resource is not None:
        params['resource'] = resource
    allowed = client.post('/oauth/authorize', base_url=base_url,
                          data={**params, 'decision': 'allow'})
    assert allowed.status_code == 302, allowed.data
    code = parse_qs(urlsplit(allowed.headers['Location']).query)['code'][0]
    form = {'grant_type': 'authorization_code', 'code': code, 'redirect_uri': REDIRECT,
            'code_verifier': verifier, 'client_id': client_id}
    if resource is not None:
        form['resource'] = resource
    tokens = client.post('/oauth/token', base_url=base_url, data=form)
    assert tokens.status_code == 200, tokens.get_json()
    return tokens.get_json()


def mint(user_id, resource=None, kind='access', expires_in=timedelta(hours=1),
         scope='docist', last_used=None):
    """A token row for ``user_id`` written directly; returns (raw, grant id)."""
    def _do():
        now = utcnow()
        client = OAuthClient(client_id=secrets.token_urlsafe(16), auth_method='none',
                             name='Direct', redirect_uris=json.dumps([REDIRECT]),
                             created_at=now, approved_at=now)
        db.session.add(client)
        db.session.flush()
        target = resource or (ISSUER + '/mcp')
        grant = OAuthGrant(user_id=user_id, client_pk=client.id, redirect_uri=REDIRECT,
                           scope=scope, resource=target, created_at=now,
                           last_used_at=last_used or now)
        db.session.add(grant)
        db.session.flush()
        prefix = oauth.ACCESS_PREFIX if kind == 'access' else oauth.REFRESH_PREFIX
        raw = prefix + secrets.token_urlsafe(32)
        db.session.add(OAuthToken(token_hash=hash_token(raw), kind=kind, grant_id=grant.id,
                                  resource=target, scope=scope, created_at=now,
                                  expires_at=now + expires_in))
        db.session.commit()
        return raw, grant.id
    return in_app(_do)


def headers(token=None, version=None, method=None, name=None, **extra):
    out = {'Accept': JSON_ACCEPT}
    if token:
        out['Authorization'] = f'Bearer {token}'
    if version:
        out['MCP-Protocol-Version'] = version
    if method:
        out['Mcp-Method'] = method
    if name is not None:
        out['Mcp-Name'] = name
    out.update(extra)
    return out


def rpc(method, params=None, msg_id=1, modern=False):
    params = dict(params or {})
    if modern:
        params['_meta'] = {'io.modelcontextprotocol/protocolVersion': MODERN}
    message = {'jsonrpc': '2.0', 'method': method, 'params': params}
    if msg_id is not None:
        message['id'] = msg_id
    return message


def post(client, message, token=None, base_url=ISSUER, **kw):
    """POST one MCP message; a modern one gets its matching headers unless
    ``kw`` overrides them."""
    params = (message.get('params') or {}) if isinstance(message, dict) else {}
    modern = isinstance(params.get('_meta'), dict)
    hdrs = headers(token)
    if modern:
        hdrs.update({'MCP-Protocol-Version': MODERN, 'Mcp-Method': message['method']})
        if message['method'] == 'tools/call':
            hdrs['Mcp-Name'] = params.get('name')
    hdrs.update(kw.pop('headers', {}))
    hdrs = {k: v for k, v in hdrs.items() if v is not None}
    data = message if isinstance(message, (bytes, str)) else json.dumps(message)
    return client.post('/mcp', base_url=base_url, data=data,
                       content_type=kw.pop('content_type', 'application/json'),
                       headers=hdrs, **kw)


def grant_last_used(grant_id):
    return in_app(lambda: db.session.get(OAuthGrant, grant_id).last_used_at)

