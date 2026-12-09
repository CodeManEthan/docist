"""The /files page: the files a person puts on Docist for their assistant.

    GET  /files                  the page: upload, list, download, delete
    POST /files                  upload one or more files (CSRF-checked)
    GET  /files/<id>             download one, for its signed-in owner only
    POST /files/<id>/delete      delete one, for its signed-in owner only
                                 (CSRF-checked)

Every path here is the ordinary 404 while the connector's switch is off
(``mcp_remote.gate``, the first step of the request chain). The pages read
only the browser's session: no API key or bearer token signs anyone in here,
and every POST carries the session's CSRF token (``utils/csrf.py`` exempts
none of them). A signed-out visitor is sent to sign in, the same for every
id; a signed-in account that doesn't own a file, and anyone asking for an
expired one, gets the same 404 as for an id that never existed. Uploading
needs a verified email and costs no operation; its size limit is the tier's
Merge limit and the store's caps apply (mcp_remote/files.py).

The pages are never framed, never cached, and send no Referer onward. A
download is always an attachment, under a sandboxing policy, so an uploaded
HTML or SVG file never runs as a page of this site. The page is not in the
main nav; /account links to it.
"""
import os

from flask import (Blueprint, abort, flash, jsonify, make_response, redirect,
                   render_template, request, send_file)

import mcp_remote
from mcp_remote import files, limits
from routes.auth import login_required
from utils import identity
from utils.uploads import limit_mb

bp = Blueprint('files', __name__)

PAGE_HEADERS = {
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "frame-ancestors 'none'",
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
}
DOWNLOAD_CSP = "default-src 'none'; sandbox; frame-ancestors 'none'"


@bp.after_request
def _headers(response):
    # While the switch is off the gate's 404 is left exactly the ordinary one.
    if not mcp_remote.enabled():
        return response
    response.headers.update(PAGE_HEADERS)
    if request.endpoint == 'files.download':
        response.headers['Content-Security-Policy'] = DOWNLOAD_CSP
        response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def _wants_page():
    """JSON for a caller that asks for it (the page's own script does); the
    page and its messages for a form, whatever else it accepts."""
    return request.accept_mimetypes.best != 'application/json'


def _file_json(row):
    return {'id': row.id, 'name': row.name, 'bytes': row.bytes, 'kind': row.kind,
            'expires_at': row.expires_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'download': f'/files/{row.id}'}


def _render(user, status=200, error=None):
    caps = files.caps()
    count, used, _store = files.usage(user.id)
    return render_template(
        'files.html',
        user=user,
        files=files.live_files(user.id),
        accepted=', '.join(files.accepted_extensions()),
        per_file_mb=limit_mb(files.upload_limit(user)),
        cap_files=caps['files'],
        cap_mb=limit_mb(caps['bytes']),
        used_files=count,
        used_mb=max(limit_mb(used), 0.1) if used else 0,   # never '0.0' for a file
        kept=files.max_age_seconds(),
        error=error,
    ), status


def _refuse(user, message, status, retry_after=None):
    if _wants_page():
        response = make_response(*_render(user, status=status, error=message))
    else:
        response = jsonify({'error': message})
        response.status_code = status
    if retry_after:
        response.headers['Retry-After'] = str(int(retry_after))
    return response


@bp.route('/files')
@login_required
def page():
    return _render(identity.current_user())


@bp.route('/files', methods=['POST'])
@login_required
def upload():
    user = identity.current_user()
    if not user.is_verified:
        return _refuse(user, 'Verify your email address before you upload files.', 403)
    chosen = [part for part in request.files.getlist('file') if part and part.filename]
    if not chosen:
        return _refuse(user, 'Choose a file to upload.', 400)
    wait = limits.throttled('files_upload', user.id)
    if wait:
        return _refuse(user, 'Too many uploads in a minute. Wait a moment and try again.',
                       429, retry_after=wait)
    saved, errors = [], []
    for part in chosen:
        try:
            saved.append(files.save_upload(user, part))
        except files.FileError as exc:
            errors.append(str(exc))
    if _wants_page():
        for row in saved:
            flash(f'Uploaded {row.name}.', 'ok')
        for message in errors:
            flash(message, 'error')
        return redirect('/files', code=303)
    status = 201 if saved else 400
    body = {'files': [_file_json(row) for row in saved]}
    if errors:
        body['error'] = ' '.join(errors)
    return jsonify(body), status


@bp.route('/files/<file_id>')
@login_required
def download(file_id):
    user = identity.current_user()
    row = files.find(user.id, file_id)
    if row is None:
        abort(404)
    try:
        # Absolute: send_file reads a relative path against the app's folder,
        # and the store's against the working directory.
        return send_file(os.path.abspath(files.path_for(row.id)), as_attachment=True,
                         download_name=row.name, max_age=0)
    except FileNotFoundError:   # deleted or expired between the lookup and the read
        abort(404)


@bp.route('/files/<file_id>/delete', methods=['POST'])
@login_required
def remove(file_id):
    user = identity.current_user()
    name = files.delete_file(user.id, file_id)
    if name is None:
        abort(404)
    if _wants_page():
        flash(f'Deleted {name}.', 'ok')
        return redirect('/files', code=303)
    return jsonify({'deleted': file_id.lower()})
