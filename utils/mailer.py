"""Outgoing email: one ``send()`` call, three pluggable backends.

Named ``mailer`` rather than ``email`` so it never shadows the stdlib package.
The backend comes from ``DOCIST_EMAIL_BACKEND``:

    console  (default) log the subject and body at WARNING, so verify and
             reset links show up in the dev terminal and in Railway logs
    smtp     smtplib with STARTTLS (``DOCIST_SMTP_TLS=starttls``, default),
             implicit TLS (``ssl``) or plain (``none``)
    resend   one HTTPS POST to the Resend API, no SDK

``send()`` never raises: every failure is logged and returns False, so a
broken sender can never fail a signup or a reset request. A failure is logged
as one line naming the message kind, the backend and the error's type, never
the recipient's address and never the error's own text, which can echo it
(SMTP's recipient refusals do). It ends every email
with one footer line: how to stop all email from Docist (delete the account)
and the contact address.

Links in emails are built from ``DOCIST_BASE_URL``, read through
``utils.public_url.base_url()``, and never from the request Host header, since
a poisoned Host would let an attacker receive someone else's reset link. Only
the console backend falls back to the request's own root URL; smtp and resend
refuse to send while ``DOCIST_BASE_URL`` is unset or is not a public origin.

Settings are read from the environment at call time, not import time.
"""
import json
import logging
import os
import smtplib
import urllib.error
import urllib.request
from email.message import EmailMessage

from flask import current_app, has_app_context, has_request_context, request

from utils import public_url

log = logging.getLogger(__name__)

RESEND_URL = 'https://api.resend.com/emails'
TIMEOUT = 10
DEFAULT_FROM = 'Docist <no-reply@localhost>'
# Resend's edge refuses urllib's default User-Agent ("error code: 1010"),
# so every request names the client.
USER_AGENT = 'docist-mailer/1.0'


class _NotSent(Exception):
    """A backend refused before sending; the message is safe to log."""


def backend():
    return (os.environ.get('DOCIST_EMAIL_BACKEND') or 'console').strip().lower()


def configured():
    """True when mail actually leaves the box (any backend but console)."""
    return backend() != 'console'


def _base_url():
    return public_url.base_url() or ''


def absolute_url(path):
    """``DOCIST_BASE_URL`` + ``path``; the console backend may use the request root.

    Real senders refuse to send without ``DOCIST_BASE_URL`` (see ``send``), so
    a Host-derived link built here can only ever reach the console log.
    """
    base = _base_url()
    if not base and not configured() and has_request_context():
        base = request.url_root.rstrip('/')
    return f'{base}{path}'


def _from_address():
    return os.environ.get('DOCIST_EMAIL_FROM') or DEFAULT_FROM


def _send_console(to, subject, text):
    # The console backend's whole job is to show the email in the log.
    log.warning('Email (console backend) to %s\nSubject: %s\n\n%s', to, subject, text)
    return True


def _send_smtp(to, subject, text):
    host = os.environ.get('DOCIST_SMTP_HOST', '').strip()
    if not host:
        raise _NotSent('DOCIST_SMTP_HOST is unset')
    try:
        port = int(os.environ.get('DOCIST_SMTP_PORT') or 587)
    except ValueError:
        raise _NotSent('DOCIST_SMTP_PORT is not a number') from None
    tls = (os.environ.get('DOCIST_SMTP_TLS') or 'starttls').strip().lower()
    user = os.environ.get('DOCIST_SMTP_USER', '')
    password = os.environ.get('DOCIST_SMTP_PASSWORD', '')

    msg = EmailMessage()
    msg['From'] = _from_address()
    msg['To'] = to
    msg['Subject'] = subject
    msg.set_content(text)

    if tls == 'ssl':
        server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT)
    else:
        server = smtplib.SMTP(host, port, timeout=TIMEOUT)
    with server:
        if tls == 'starttls':
            server.starttls()
        if user:
            server.login(user, password)
        server.send_message(msg)
    return True


def _send_resend(to, subject, text):
    api_key = os.environ.get('DOCIST_RESEND_API_KEY', '').strip()
    if not api_key:
        raise _NotSent('DOCIST_RESEND_API_KEY is unset')
    body = json.dumps({
        'from': _from_address(),
        'to': [to],
        'subject': subject,
        'text': text,
    }).encode()
    req = urllib.request.Request(
        RESEND_URL, data=body, method='POST',
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
            'User-Agent': USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        status = getattr(resp, 'status', 200)
    if not 200 <= status < 300:
        raise _NotSent(f'Resend answered {status}')
    return True


_BACKENDS = {
    'console': _send_console,
    'smtp': _send_smtp,
    'resend': _send_resend,
}


def get_sender():
    """The send function for the configured backend, or None if unknown."""
    return _BACKENDS.get(backend())


def contact_address():
    """The contact address (``DOCIST_CONTACT_EMAIL``), or '' when unset.

    Read from the app config like every page that names it; ``send`` can run
    on a thread with no app context, and then reads the same setting from
    the environment.
    """
    if has_app_context():
        return (current_app.config.get('CONTACT_EMAIL') or '').strip()
    return (os.environ.get('DOCIST_CONTACT_EMAIL') or '').strip()


def footer():
    """The line at the end of every Docist email: how to stop all of them,
    and where to write. Docist sends only account email, so stopping it all
    means deleting the account."""
    contact = contact_address()
    line = 'To stop all email from Docist, delete your Docist account.'
    if contact:
        line += f' Questions: {contact}'
    return f'--\n{line}\n'


def with_footer(text):
    """``text`` with :func:`footer` after it, separated by a blank line."""
    return f'{text.rstrip()}\n\n{footer()}'


def _error_type(exc):
    """The error's class name, plus the status for an HTTP error; never its
    text, which can carry the recipient's address."""
    name = type(exc).__name__
    if isinstance(exc, urllib.error.HTTPError):
        return f'{name} {exc.code}'
    return name


def send(to, subject, text, kind='unnamed'):
    """Send one plain-text email, with the footer every Docist email carries.

    ``kind`` names the message (``verify``, ``reset``, ``goodbye``) in the
    log line a failure writes; that line never holds ``to``. Never raises;
    returns True on success.
    """
    text = with_footer(text)
    name = backend()
    sender = get_sender()
    if sender is None:
        log.error('Email not sent (%s): unknown DOCIST_EMAIL_BACKEND %r', kind, name)
        return False
    if name != 'console' and not _base_url():
        log.error('Email not sent (%s): DOCIST_BASE_URL must be set to the public '
                  'origin for the %s backend', kind, name)
        return False
    try:
        return bool(sender(to, subject, text))
    except _NotSent as exc:
        log.error('Email not sent (%s, %s backend): %s', kind, name, exc)
        return False
    except Exception as exc:  # noqa: BLE001 -- a sender failure must never escape
        log.error('Email not sent (%s, %s backend): %s', kind, name, _error_type(exc))
        return False
