"""The connector's sign-in server: the OAuth endpoints and their metadata.

    GET  /.well-known/oauth-protected-resource[/mcp]   RFC 9728 metadata
    GET  /.well-known/oauth-authorization-server       RFC 8414 metadata
    POST /oauth/register                               RFC 7591 registration
    GET  /oauth/authorize                              sign-in and consent (a page)
    POST /oauth/authorize                              Allow or Deny (CSRF-checked)
    POST /oauth/token                                  codes and refresh tokens
    POST /oauth/revoke                                 RFC 7009 revocation

Everything here is the ordinary 404 while the connector's switch is off
(``mcp_remote.gate``, the first step of the request chain). Every address
the metadata names is built from the issuer settled at start, never from
the request, so it is the public one exactly however many proxies sit in
front.

The endpoints apps call read no cookie and carry CORS open to any origin,
without credentials, so a browser-based app can use them; pages a person
signs in on carry none. Apps call from shared addresses, so these endpoints
have their own limits (``mcp_remote.limits``) in place of the per-IP POST
limit.
"""
import json
from urllib.parse import quote, urlencode, urlsplit

from flask import Blueprint, jsonify, redirect, render_template, request

import mcp_remote
from mcp_remote import clients, limits, oauth
from routes.auth import _safe_next
from utils import identity

bp = Blueprint('oauth', __name__)

# Endpoints called by apps rather than shown to a person: CORS, no cookie.
APP_ENDPOINTS = frozenset({
    'oauth.resource_metadata', 'oauth.server_metadata', 'oauth.register',
    'oauth.token', 'oauth.revoke',
})
# The consent page and everything it answers (its errors, its redirects, a
# refused CSRF token, the limit's page): never framed, so an Allow can't be
# click-jacked; never cached; and its query, which names the app's request,
# never sent onward as a Referer.
PAGE_HEADERS = {
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "frame-ancestors 'none'",
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
}
_EXPOSE = 'WWW-Authenticate, Retry-After'
_ALLOW_HEADERS = 'Authorization, Content-Type, MCP-Protocol-Version'


@bp.after_request
def _cors(response):
    if request.endpoint == 'oauth.authorize':
        response.headers.update(PAGE_HEADERS)
        return response
    if not mcp_remote.enabled() or request.endpoint not in APP_ENDPOINTS:
        return response
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Expose-Headers'] = _EXPOSE
    if request.method == 'OPTIONS':
        response.headers['Access-Control-Allow-Headers'] = _ALLOW_HEADERS
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Access-Control-Max-Age'] = '86400'
    return response


def _json(body, status=200, cache='no-store'):
    response = jsonify(body)
    response.status_code = status
    response.headers['Cache-Control'] = cache
    if cache == 'no-store':
        response.headers['Pragma'] = 'no-cache'
    return response


# --------------------------------------------------------------------------
# Metadata
# --------------------------------------------------------------------------
def protected_resource_metadata():
    return {
        'resource': mcp_remote.resource_url(),
        'authorization_servers': [mcp_remote.issuer()],
        'scopes_supported': list(mcp_remote.SCOPES_SUPPORTED),
        'bearer_methods_supported': ['header'],
        'resource_name': 'Docist',
    }


def authorization_server_metadata():
    return {
        'issuer': mcp_remote.issuer(),
        'authorization_endpoint': mcp_remote.url('/oauth/authorize'),
        'token_endpoint': mcp_remote.url('/oauth/token'),
        'registration_endpoint': mcp_remote.url('/oauth/register'),
        'revocation_endpoint': mcp_remote.url('/oauth/revoke'),
        'scopes_supported': list(mcp_remote.SCOPES_SUPPORTED),
        'response_types_supported': ['code'],
        'response_modes_supported': ['query'],
        'grant_types_supported': list(clients.GRANT_TYPES),
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': list(clients.AUTH_METHODS),
        'revocation_endpoint_auth_methods_supported': list(clients.AUTH_METHODS),
        'authorization_response_iss_parameter_supported': True,
    }


@bp.route('/.well-known/oauth-protected-resource')
@bp.route('/.well-known/oauth-protected-resource/mcp')
def resource_metadata():
    return _json(protected_resource_metadata(), cache='public, max-age=300')


@bp.route('/.well-known/oauth-authorization-server')
def server_metadata():
    return _json(authorization_server_metadata(), cache='public, max-age=300')


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------
def _registration_error(error, description, status=400):
    return _json({'error': error, 'error_description': description}, status)


@bp.route('/oauth/register', methods=['POST'])
def register():
    raw = request.stream.read(clients.MAX_BODY + 1)
    if len(raw) > clients.MAX_BODY:
        return _registration_error('invalid_client_metadata',
                                   'The registration request is too large.', 413)
    try:
        meta = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        return _registration_error('invalid_client_metadata',
                                   'Send the client metadata as a JSON object.')
    try:
        client, secret = clients.register(meta)
    except clients.RegistrationError as exc:
        return _registration_error(exc.error, exc.description)
    except clients.StoreFull as exc:
        response = _registration_error(
            'temporarily_unavailable',
            'Too many registrations are waiting to be used. Register again shortly.', 429)
        response.headers['Retry-After'] = str(exc.retry_after)
        return response
    return _json(clients.response_body(client, secret), 201)


# --------------------------------------------------------------------------
# Authorization: sign-in and consent
# --------------------------------------------------------------------------
def _page(title, body, status, link_href='/', link_text='Back to Docist'):
    return render_template('message.html', title=title, body=body, link_href=link_href,
                           link_text=link_text), status


def _back_to_app(redirect_uri, **params):
    """Redirect to the app's validated redirect URI with ``params`` and
    ``iss`` (RFC 9207) added to its query."""
    params = {key: value for key, value in params.items() if value is not None}
    params['iss'] = mcp_remote.issuer()
    joiner = '&' if urlsplit(redirect_uri).query else '?'
    return redirect(redirect_uri + joiner + urlencode(params), code=302)


def _sign_in_first(fields):
    """To /login and back to this same authorization request."""
    target = _safe_next('/oauth/authorize?' + urlencode(fields))
    return redirect('/login?next=' + quote(target, safe=''))


@bp.route('/oauth/authorize', methods=['GET', 'POST'])
def authorize():
    """Check the whole request, then sign in, then ask. The POST checks
    every parameter again from the form and binds the grant to whoever is
    signed in at that moment; nothing is kept between the two requests.

    Nothing goes to the app's address before a signed-in person has chosen
    Allow or Deny: every error until then is Docist's own page. After the
    choice, the code or the error goes back to the app."""
    params = request.args if request.method == 'GET' else request.form
    try:
        req = oauth.check_authorize(params)
    except oauth.OAuthError as exc:
        return _page("Can't connect this app", exc.description, 400)
    if request.method == 'GET':
        clients.protect(req.client, identity.client_ip())

    user = identity.current_user()
    if user is None:
        return _sign_in_first(req.fields)
    if not user.is_verified:
        return _page('Verify your email first',
                     'Only a verified Docist account can connect an app. Verify your '
                     'email from your account page, then connect the app again.', 403,
                     link_href='/account', link_text='Go to your account')

    if request.method == 'GET':
        return render_template('oauth_consent.html', req=req, user=user,
                               app_name=oauth.client_name(req.client),
                               redirect_host=oauth.redirect_host(req.redirect_uri))

    decision = request.form.get('decision')
    if decision == 'deny':
        return _back_to_app(req.redirect_uri, error='access_denied',
                            error_description='The person declined.', state=req.state)
    if decision != 'allow':
        return _page("Can't connect this app", 'Choose Allow or Deny.', 400)
    try:
        code = oauth.issue_code(user.id, req)
    except oauth.OAuthError as exc:
        if exc.error == 'access_denied':
            return _back_to_app(req.redirect_uri, error=exc.error,
                                error_description=exc.description, state=req.state)
        # The registration is gone, so its address is no longer one an app
        # registered: the page, not a redirect.
        return _page("Can't connect this app", exc.description, exc.status)
    return _back_to_app(req.redirect_uri, code=code, state=req.state)


# --------------------------------------------------------------------------
# Token and revocation: called by an app's server, form-encoded
# --------------------------------------------------------------------------
def _oauth_error(exc):
    response = _json(exc.body(), exc.status)
    if exc.status == 401 and request.headers.get('Authorization', '').lower().startswith(
            'basic'):
        response.headers['WWW-Authenticate'] = 'Basic realm="docist"'
    return response


def _form():
    """The request's form, which must be form-encoded and name each
    parameter at most once (RFC 6749 section 3.2)."""
    if request.mimetype != 'application/x-www-form-urlencoded':
        raise oauth.OAuthError('invalid_request',
                               'Send the request as application/x-www-form-urlencoded.')
    form = request.form
    for key in form:
        if key != 'resource' and len(form.getlist(key)) > 1:
            raise oauth.OAuthError('invalid_request', f'{key} is given more than once.')
    return form


@bp.route('/oauth/token', methods=['POST'])
def token():
    try:
        form = _form()
        client = oauth.authenticate_client(form, request.headers.get('Authorization'))
        wait = limits.throttled('token_client', client.client_id)
        if wait:
            return limits.too_many(wait)
        grant_type = form.get('grant_type')
        if grant_type == 'authorization_code':
            body = oauth.exchange_code(client, form)
        elif grant_type == 'refresh_token':
            body = oauth.refresh(client, form)
        else:
            raise oauth.OAuthError('unsupported_grant_type',
                                   'grant_type must be authorization_code or refresh_token.')
    except oauth.OAuthError as exc:
        return _oauth_error(exc)
    return _json(body)


@bp.route('/oauth/revoke', methods=['POST'])
def revoke():
    try:
        form = _form()
        client = oauth.authenticate_client(form, request.headers.get('Authorization'))
        if not form.get('token'):
            raise oauth.OAuthError('invalid_request', 'token is missing.')
    except oauth.OAuthError as exc:
        return _oauth_error(exc)
    oauth.revoke(client, form.get('token'))
    return _json({})
