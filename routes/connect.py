"""The browser side of the remote MCP sign-in: consent, files, connected apps.

    GET/POST /oauth/authorize               the consent page an app sends a person to
    GET      /files                         the person's files for the remote tools
    POST     /files                         upload files there
    GET      /files/<id>                    download one (owner only)
    POST     /files/<id>/delete             delete one
    POST     /account/apps/<id>/disconnect  revoke an app's access

These are ordinary pages: they use the person's existing Docist session
(anyone signed out is sent through /login and back), and every POST carries
the CSRF token. All of them answer 404 unless DOCIST_MCP_REMOTE is on.

The consent page never redirects to an address the app didn't register, and
an unknown app or a redirect address that doesn't match exactly gets an error
page instead of a redirect. The page can't be framed, so it can't be
clickjacked into an approval.
"""
from urllib.parse import quote, urlencode, urlsplit

from flask import (Blueprint, abort, flash, make_response, redirect, render_template,
                   request, send_file)

import mcp_remote
from mcp_remote import files as store
from mcp_remote import oauth
from routes.auth import login_required
from utils import identity, metering

bp = Blueprint('connect', __name__)

ALLOWED_DECISIONS = ('allow', 'deny')
# Fields the consent form posts back; the request is checked again on POST.
REQUEST_FIELDS = ('response_type', 'client_id', 'redirect_uri', 'code_challenge',
                  'code_challenge_method', 'state', 'scope', 'resource')


def _no_framing(body):
    response = make_response(body)
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Content-Security-Policy'] = "frame-ancestors 'none'"
    response.headers['Cache-Control'] = 'no-store'
    return response


def _back_to_app(redirect_uri, **params):
    """Redirect to the app's registered redirect URI with ``params`` added,
    always including ``iss`` (RFC 9207)."""
    params = {key: value for key, value in params.items() if value is not None}
    params['iss'] = mcp_remote.issuer()
    joiner = '&' if '?' in redirect_uri else '?'
    return redirect(redirect_uri + joiner + urlencode(params), code=302)


def _error_page(message, status=400):
    response = _no_framing(render_template(
        'message.html', title="Can't connect this app", body=message,
        link_href='/', link_text='Back to Docist'))
    response.status_code = status
    return response


@bp.route('/oauth/authorize', methods=['GET', 'POST'])
def authorize():
    wait = oauth.throttled('authorize_ip', identity.client_ip())
    if wait:
        return _error_page('Too many sign-in attempts. Try again in a few minutes.', 429)
    params = request.args if request.method == 'GET' else request.form
    try:
        auth = oauth.check_authorize(params)
    except oauth.RedirectError as exc:
        return _back_to_app(exc.redirect_uri, error=exc.error,
                            error_description=exc.description, state=exc.state)
    except oauth.OAuthError as exc:
        return _error_page(exc.description)

    user = identity.current_user()
    if user is None:
        query = urlencode({key: params[key] for key in REQUEST_FIELDS if key in params})
        return redirect('/login?next=' + quote(f'/oauth/authorize?{query}', safe=''))
    if not user.is_verified:
        response = _no_framing(render_template(
            'message.html', title='Verify your email first',
            body=f'Docist connects apps only to verified accounts. Verify {user.email} '
                 'from your Account page, then connect the app again.',
            link_href='/account', link_text='Go to your account'))
        response.status_code = 403
        return response

    if request.method == 'GET':
        return _no_framing(render_template(
            'oauth_consent.html', auth=auth, user=user,
            app_name=oauth.client_display_name(auth.client),
            redirect_host=_host_of(auth.redirect_uri),
            usage=metering.usage_summary(user),
            fields={key: params[key] for key in REQUEST_FIELDS if key in params}))

    decision = request.form.get('decision')
    if decision not in ALLOWED_DECISIONS:
        return _error_page('Choose Allow or Cancel.')
    if decision == 'deny':
        return _back_to_app(auth.redirect_uri, error='access_denied',
                            error_description='The person declined.', state=auth.state)
    code = oauth.issue_code(user, auth)
    return _back_to_app(auth.redirect_uri, code=code, state=auth.state)


def _host_of(uri):
    parts = urlsplit(uri)
    return parts.hostname or f'{parts.scheme}: (an app on your device)'


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------
def _render_files(status=200):
    user = identity.current_user()
    return render_template(
        'files.html', user=user, files=store.list_files(user), max_files=store.MAX_FILES,
        accepted=', '.join(store.accepted_extensions()),
    ), status


@bp.route('/files', methods=['GET', 'POST'])
@login_required
def files_page():
    if request.method == 'GET':
        return _render_files()
    user = identity.current_user()
    if not user.is_verified:
        flash('Verify your email before uploading files for apps.', 'error')
        return redirect('/files')
    uploads = [f for f in request.files.getlist('files[]') if f and f.filename]
    if not uploads:
        flash('Choose at least one file.', 'error')
        return redirect('/files')
    saved = []
    for upload in uploads:
        try:
            saved.append(store.save_upload(user, upload).name)
        except store.FileError as exc:
            flash(str(exc), 'error')
    if saved:
        flash('Uploaded ' + ', '.join(saved) + '. Ask your assistant to use '
              + ('it' if len(saved) == 1 else 'them') + '.', 'ok')
    return redirect('/files')


@bp.route('/files/<file_id>')
@login_required
def download(file_id):
    try:
        info = store.find(identity.current_user(), file_id)
    except store.FileError:
        abort(404)
    return send_file(store.path_of(info), as_attachment=True, download_name=info.name)


@bp.route('/files/<file_id>/delete', methods=['POST'])
@login_required
def delete(file_id):
    try:
        info = store.delete(identity.current_user(), file_id)
    except store.FileError:
        abort(404)
    flash(f'Deleted {info.name}.', 'ok')
    return redirect('/files')


# --------------------------------------------------------------------------
# Connected apps
# --------------------------------------------------------------------------
@bp.route('/account/apps/<int:client_pk>/disconnect', methods=['POST'])
@login_required
def disconnect(client_pk):
    name = oauth.disconnect(identity.current_user(), client_pk)
    if name is None:
        abort(404)
    flash(f'Disconnected {name}. It can no longer use your account.', 'ok')
    return redirect('/account')
