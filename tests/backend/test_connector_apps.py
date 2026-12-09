"""Connected apps on /account, Disconnect, the password reset that ends
every grant, and the CSRF exemptions the connector adds."""
import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from models import EmailToken, OAuthCode, OAuthGrant, OAuthToken, User, db, utcnow
from test_connector_auth import (  # noqa: F401 - fixtures used by name
    ISSUER, REDIRECT, _connect, _count, _db, _fresh_limits, _refresh, _register,
    _token_row, app, connector, user)
from utils import csrf

ROOT = Path(__file__).resolve().parents[2]
CONNECTOR_EXEMPT = {'oauth.register', 'oauth.token', 'oauth.revoke', 'mcp.endpoint'}


def _grant_ids(user_id=None):
    query = select(OAuthGrant.id)
    if user_id is not None:
        query = query.where(OAuthGrant.user_id == user_id)
    return set(_db(lambda: db.session.execute(query).scalars().all()))


# --- the section ----------------------------------------------------------------------------

def test_account_shows_no_connected_apps_with_the_switch_off(client, make_user, login):
    login(client, make_user())
    page = client.get('/account').data.decode()
    assert 'Connected apps' not in page and 'connected-apps' not in page
    assert client.post('/account/apps/1/disconnect').status_code == 404


def test_account_shows_the_section_with_the_switch_on(user, connector):
    page = connector.get('/account').data.decode()
    assert 'id="connected-apps"' in page and 'No apps are connected.' in page


def test_each_grant_is_listed_with_its_app_redirect_host_and_last_use(user, connector,
                                                                      make_user, login):
    reg = _register(connector, client_name='Claude <script>')
    _connect(connector, reg=reg)
    _connect(connector, reg=reg)
    other_app = _register(connector, uris=('http://127.0.0.1/cb',), client_name='')
    _connect(connector, reg=other_app, redirect='http://127.0.0.1/cb')
    page = connector.get('/account').data.decode()
    section = page.split('id="connected-apps"')[1].split('</section>')[0]
    assert section.count('/disconnect"') == 3          # one row per grant
    assert section.count('Claude &lt;script&gt;') == 2 and '<script>' not in section
    assert 'An unnamed app' in section
    assert 'app.example' in section and '127.0.0.1 (a program on this computer)' in section
    assert utcnow().strftime('%Y-%m-%d') in section

    someone = make_user(email='else@x.io')
    login(connector, someone)
    page = connector.get('/account').data.decode()
    assert 'No apps are connected.' in page


def test_connected_apps_names_the_redirect_host_in_ascii(user, connector):
    registered = 'https://аpp.example/cb'                # Cyrillic а
    reg = _register(connector, uris=(registered,))
    _connect(connector, reg=reg, redirect=registered)
    page = connector.get('/account').data.decode()
    section = page.split('id="connected-apps"')[1].split('</section>')[0]
    assert 'xn--pp-6kc.example' in section and 'аpp.example' not in section


def test_an_idle_grant_is_not_listed(user, connector):
    _connect(connector)

    def age():
        db.session.execute(OAuthGrant.__table__.update().values(
            last_used_at=utcnow() - timedelta(days=31)))
        db.session.commit()
    _db(age)
    assert 'No apps are connected.' in connector.get('/account').data.decode()


# --- Disconnect -----------------------------------------------------------------------------

def test_disconnect_ends_that_grant_with_its_codes_and_tokens(user, connector):
    reg, tokens = _connect(connector)
    _, kept = _connect(connector, reg=reg)
    target = _db(lambda: db.session.execute(
        select(OAuthToken.grant_id).where(OAuthToken.token_hash.is_not(None))
        .order_by(OAuthToken.id)).scalars().first())
    resp = connector.post(f'/account/apps/{target}/disconnect')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('#connected-apps')
    assert target not in _grant_ids()
    assert _count(OAuthToken, OAuthToken.grant_id == target) == 0
    assert _count(OAuthCode, OAuthCode.grant_id == target) == 0
    assert _token_row(tokens['access_token']) is None
    assert _refresh(connector, reg, tokens['refresh_token']).get_json()['error'] == \
        'invalid_grant'
    assert _refresh(connector, reg, kept['refresh_token']).status_code == 200
    assert 'Disconnected Test App' in connector.get('/account').data.decode()


def test_disconnect_of_another_accounts_grant_or_an_unknown_one_is_a_404(
        connector, make_user, login):
    owner = make_user(email='owner@x.io')
    login(connector, owner)
    _connect(connector)
    (grant_id,) = _grant_ids(owner.id)
    login(connector, make_user(email='other@x.io'))
    assert connector.post(f'/account/apps/{grant_id}/disconnect').status_code == 404
    assert connector.post('/account/apps/999/disconnect').status_code == 404
    assert _grant_ids(owner.id) == {grant_id}


def test_disconnect_signed_out_goes_to_login_and_ends_nothing(user, connector):
    _connect(connector)
    (grant_id,) = _grant_ids()
    with connector.session_transaction() as sess:
        sess.clear()
    resp = connector.post(f'/account/apps/{grant_id}/disconnect')
    assert resp.status_code == 302 and '/login' in resp.headers['Location']
    assert _grant_ids() == {grant_id}


def test_disconnect_takes_no_bearer_token(user, connector):
    _, tokens = _connect(connector)
    (grant_id,) = _grant_ids()
    with connector.session_transaction() as sess:
        sess.clear()
    resp = connector.post(f'/account/apps/{grant_id}/disconnect',
                          headers={'Authorization': 'Bearer ' + tokens['access_token']})
    assert resp.status_code == 302 and '/login' in resp.headers['Location']
    assert _grant_ids() == {grant_id}


def test_disconnect_needs_the_csrf_token(user, connector):
    _connect(connector)
    (grant_id,) = _grant_ids()
    app.config['CSRF_ENABLED'] = True
    try:
        resp = connector.post(f'/account/apps/{grant_id}/disconnect')
        assert resp.status_code == 400 and _grant_ids() == {grant_id}
        page = connector.get('/account').data.decode()
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        resp = connector.post(f'/account/apps/{grant_id}/disconnect',
                              data={'csrf_token': token})
        assert resp.status_code == 302 and _grant_ids() == set()
    finally:
        app.config['CSRF_ENABLED'] = False


# --- what ends grants and what keeps them ----------------------------------------------------

def test_a_password_reset_ends_every_grant(user, connector, make_user, login):
    reg, tokens = _connect(connector)
    _connect(connector, reg=reg)
    bystander = make_user(email='by@x.io')
    login(connector, bystander)
    _connect(connector, reg=reg)
    raw = _db(lambda: _issue_reset(user.id))
    with connector.session_transaction() as sess:
        sess.clear()
    resp = connector.post(f'/reset/{raw}', data={'password': 'new-pw-123456',
                                                 'confirm': 'new-pw-123456'})
    assert resp.status_code == 302
    assert _grant_ids(user.id) == set()
    assert _token_row(tokens['refresh_token']) is None
    assert len(_grant_ids(bystander.id)) == 1
    assert 'Every connected app was disconnected.' in connector.get('/account').data.decode()


def _issue_reset(user_id):
    raw = EmailToken.issue(db.session.get(User, user_id), 'reset')
    db.session.commit()
    return raw


def test_a_password_change_and_sign_out_everywhere_keep_grants(user, connector):
    _connect(connector)
    before = _grant_ids()
    resp = connector.post('/account/password', data={
        'current': 'pw-12345678', 'password': 'new-pw-123456', 'confirm': 'new-pw-123456'})
    assert resp.status_code in (200, 302)
    assert _grant_ids() == before
    assert connector.post('/account/signout-all').status_code == 302
    assert _grant_ids() == before


# --- CSRF: four endpoints by name, no blueprint --------------------------------------------

def test_the_connector_adds_four_csrf_exemptions_by_name_each_with_a_reason():
    assert CONNECTOR_EXEMPT <= csrf._EXEMPT_ENDPOINTS
    connector_names = {name for name in csrf._EXEMPT_ENDPOINTS
                       if name.split('.')[0] in ('oauth', 'mcp', 'account')}
    assert connector_names == CONNECTOR_EXEMPT
    assert 'oauth.authorize' not in csrf._EXEMPT_ENDPOINTS
    assert 'account.disconnect_app' not in csrf._EXEMPT_ENDPOINTS
    source = (ROOT / 'utils' / 'csrf.py').read_text()
    for name in CONNECTOR_EXEMPT:
        line = next(line for line in source.splitlines() if f"'{name}'," in line)
        assert '#' in line and len(line.split('#', 1)[1].strip()) > 10, name
    # The one blueprint exemption stays the API's.
    assert re.findall(r"request\.blueprint == '(\w+)'", source) == ['api']
    assert 'request.blueprint in' not in source


def test_the_reset_page_and_the_terms_say_a_reset_disconnects_apps_only_when_on(
        client, make_user, monkeypatch):
    person = make_user()
    raw = _db(lambda: _issue_reset(person.id))
    line = 'disconnects every connected app'
    assert line not in client.get(f'/reset/{raw}').data.decode()
    assert line not in client.get('/terms').data.decode()
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', ISSUER)
    assert line in client.get(f'/reset/{raw}').data.decode()
    assert line in client.get('/terms').data.decode()
