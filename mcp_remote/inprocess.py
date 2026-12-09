"""A connector tool call, run through the real ``/api/v1`` view in-process.

So the upload checks, the tier's body limit, the job limits and the daily
limit apply to a tool call exactly as to an API call, and can't drift from
it. How the view learns who the caller is, is the lock on the whole
connector:

- :func:`post` builds a fresh WSGI environ for ``POST /api/v1/<op>``: the
  multipart body from the caller's stored files, no header copied from the
  outer request (no ``Authorization``, no cookie), and ``REMOTE_ADDR`` the
  outer request's address as ProxyFix resolved it.
- Under ``docist.internal_call`` it puts an ``InternalCall`` that is in the
  live set only for this call (utils/identity.py, which accepts nothing
  else there, and re-reads the account as verified and not disabled).
- The outer ``/mcp`` request commits its own writes first, so the inner
  request never waits on the outer one's open transaction.
- The inner request runs in a fresh app context and request context,
  through ``Flask.wsgi_app`` and so ``full_dispatch_request``: its own
  ``g``, its own database session, and the whole before/after chain,
  metering's count included. ProxyFix is not on that path; the address is
  already resolved.

One call per account at a time (:func:`account_lane`): the gunicorn workers
are synchronous and a call can hold one for its whole render budget, so a
second call from the same account is told "busy" at once instead of taking
the other worker.
"""
import contextlib
import fcntl
import functools
import json
import os

from flask import Flask, current_app, request
from werkzeug.datastructures import MultiDict
from werkzeug.test import EnvironBuilder, run_wsgi_app

import mcp_remote
from models import db
from utils.identity import INTERNAL_CALL_KEY, internal_call
from utils.metering import COUNTED_KEY

LANES_DIR = '.lanes'


# --------------------------------------------------------------------------
# One call per account
# --------------------------------------------------------------------------
def lane_path(user_id, config=None):
    """The account's lane file, ``files/.lanes/<user id>.call``, there only
    while a call of the account runs. The files janitor judges regular files
    directly in ``files/`` only, so it never touches this folder."""
    config = config or current_app.config
    return os.path.join(config['FILES_FOLDER'], LANES_DIR, f'{int(user_id)}.call')


def _take_lane(path):
    """An fd holding the lane at ``path``, or None when another call holds
    it. A lane is removed when its call ends, so a lock taken on a file that
    was removed meanwhile is no lane: take the new file instead."""
    for _attempt in range(5):
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        try:
            if os.fstat(fd).st_ino == os.stat(path).st_ino:
                return fd
        except FileNotFoundError:
            pass
        os.close(fd)
    return None


@contextlib.contextmanager
def account_lane(user_id):
    """Hold ``user_id``'s call lane for the block: yields True, or False at
    once when another call of the account holds it, in this worker or any
    other (``flock`` on one file, which every worker opens). The lock goes
    with the process, so a killed worker never leaves an account busy; the
    file is removed, still locked, when the call ends, so no account leaves
    one behind."""
    path = lane_path(user_id)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = _take_lane(path)
    if fd is None:
        yield False
        return
    try:
        yield True
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        os.close(fd)   # releases the lock


# --------------------------------------------------------------------------
# The inner request
# --------------------------------------------------------------------------
class Answer:
    """The inner request's answer: ``status`` (int), ``headers`` and
    ``body``, an iterable of bytes, read before the ``post`` block ends;
    ``counted`` is the ``(subject, day)`` metering counted it under, or None
    when it counted nothing."""

    def __init__(self, status, headers, body, counted=None):
        self.status, self.headers, self.body = status, headers, body
        self.counted = counted

    def json(self):
        try:
            value = json.loads(b''.join(self.body) or b'{}')
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}


def _form_value(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


def build_environ(endpoint, field, uploads, data):
    """The inner request's environ, without its identity: ``uploads`` are
    ``(path, name)`` pairs sent under ``field``, ``data`` the form fields.
    Returns ``(environ, open handles)``; the caller closes the handles."""
    form = MultiDict()
    for key, value in data.items():
        if value is not None:
            form.add(key, _form_value(value))
    handles = []
    try:
        for path, name in uploads:
            handle = open(path, 'rb')
            handles.append(handle)
            form.add(field, (handle, name, 'application/octet-stream'))
        builder = EnvironBuilder(path=endpoint, method='POST', data=form,
                                 base_url=mcp_remote.issuer(),
                                 environ_base={'REMOTE_ADDR': request.remote_addr or '127.0.0.1'})
        try:
            environ = builder.get_environ()
        finally:
            builder.close()
    except BaseException:
        for handle in handles:
            handle.close()
        raise
    return environ, handles


@contextlib.contextmanager
def post(user_id, endpoint, field, uploads, data):
    """POST ``endpoint`` in-process as ``user_id``; yields an :class:`Answer`
    whose body is closed when the block ends.

    Commits the outer request's session first: everything the caller read
    must be read before this (committed rows expire)."""
    app = current_app._get_current_object()
    environ, handles = build_environ(endpoint, field, uploads, data)
    body = None
    counted = []
    try:
        db.session.commit()
        with internal_call(user_id) as marker:
            environ[INTERNAL_CALL_KEY] = marker
            environ[COUNTED_KEY] = counted
            # A fresh app context: Flask reuses the current one for a request
            # of the same app, and the inner request must not share ``g`` or
            # the database session with the outer one.
            with app.app_context():
                body, status, headers = run_wsgi_app(
                    functools.partial(Flask.wsgi_app, app), environ)
        yield Answer(int(str(status).split()[0]), headers, body, counted[0] if counted else None)
    finally:
        if body is not None:
            getattr(body, 'close', lambda: None)()
        for handle in handles:
            handle.close()
