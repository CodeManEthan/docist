"""Request limits of the connector's sign-in endpoints, of its MCP endpoint,
and of uploads to its /files store.

Like the login throttles they live in memory, per gunicorn worker: with two
workers each real limit is twice the number here, and all of them start
over at every deploy. None of them is what stops guessing (codes and tokens
carry 256 random bits); they stop floods. Storage growth is capped in the
database instead (``clients``), where the cap holds across workers.

The endpoints apps call (registration, token, revocation, /mcp) are limited here
*instead of* the app's per-IP POST limit of 30 a minute, because each
assistant platform sends every one of its users' requests from a few shared
addresses. Each refusal is a 429 with ``Retry-After``.
"""
import time
from collections import deque

from flask import current_app, jsonify, render_template, request

from utils.identity import client_ip
from utils.ratelimit import RateLimiter

MINUTE = 60
HOUR = 60 * MINUTE

# name: (requests, window in seconds), per worker.
LIMITS = {
    'register': (300, HOUR),          # per IP
    'authorize': (60, 10 * MINUTE),   # per IP
    'token_ip': (600, MINUTE),        # per IP
    'token_client': (60, MINUTE),     # per client, checked by the token view
    'revoke': (60, MINUTE),           # per IP
    'files_upload': (30, MINUTE),     # per account, checked by the /files upload view
    'mcp_grant': (120, MINUTE),       # per connection (grant), checked by the /mcp view
    'mcp_ip': (120, MINUTE),          # per IP, /mcp with no token or a bad one
}

# The IP-keyed limit each endpoint gets at the head of the request chain.
_BY_ENDPOINT = {
    'oauth.register': 'register',
    'oauth.authorize': 'authorize',
    'oauth.token': 'token_ip',
    'oauth.revoke': 'revoke',
}

# Endpoints that skip the app's per-IP POST limit: apps call them from
# shared addresses, and their own limit above stands in for it.
SKIP_POST_LIMIT = frozenset({'oauth.register', 'oauth.token', 'oauth.revoke',
                             'mcp.endpoint'})

# Browser pages answer a refusal with a page; everything else with JSON.
_PAGES = frozenset({'oauth.authorize'})


def _new_limiters():
    return {name: RateLimiter(count, window) for name, (count, window) in LIMITS.items()}


_limiters = _new_limiters()


def reset():
    """Forget every count (tests)."""
    _limiters.clear()
    _limiters.update(_new_limiters())
    _protections.clear()


def active():
    """Limits apply outside tests, and in a test that sets RATE_LIMIT_FORCE."""
    return not current_app.testing or bool(current_app.config.get('RATE_LIMIT_FORCE'))


def throttled(name, key):
    """Count one request for ``key`` under limit ``name``; the seconds to wait
    when it is over the limit, else 0."""
    if not active():
        return 0
    limiter = _limiters[name]
    if limiter.allow(key):
        return 0
    return max(1, round(limiter.retry_after(key)))


def skips_post_limit():
    """True when this request is limited here instead of per IP for POSTs."""
    return request.endpoint in SKIP_POST_LIMIT


def too_many(wait):
    """The 429 refusal, a page for a browser page and JSON otherwise."""
    if request.endpoint in _PAGES:
        body = render_template(
            'message.html', title='Too many requests',
            body='Too many sign-in requests came from your network. '
                 'Wait a few minutes and try again.',
            link_href='/', link_text='Back to Docist')
        response = current_app.make_response((body, 429))
    else:
        response = jsonify({'error': 'too_many_requests',
                            'error_description': 'Too many requests. Try again shortly.'})
        response.status_code = 429
    response.headers['Retry-After'] = str(int(wait))
    response.headers['Cache-Control'] = 'no-store'
    return response


def check():
    """The IP-keyed limit of a sign-in endpoint, run where the per-IP POST
    limit runs in the request chain. A 429 response, or None."""
    name = _BY_ENDPOINT.get(request.endpoint)
    if name is None:
        return None
    wait = throttled(name, client_ip())
    return too_many(wait) if wait else None


# --------------------------------------------------------------------------
# Protection of registrations in use
#
# An unapproved registration that an authorization request named in the last
# PROTECTED_FOR seconds is never evicted from a full store (clients.py). So
# that no caller can claim that protection for as many registrations as it
# likes, each address may protect at most PROTECT_PER_IP distinct ones within
# that window, per worker. A person signing in needs one; a request past the
# share still goes on, its registration just isn't protected.
# --------------------------------------------------------------------------
PROTECTED_FOR = 10 * MINUTE
PROTECT_PER_IP = 5

_protections = {}   # ip -> deque[(time, client_id)]


def may_protect(ip, client_id, now=None):
    """Record that ``ip`` named ``client_id`` at /authorize; True when that
    is within the address's share and the registration may be protected."""
    if now is None:
        now = time.time()
    seen = _protections.setdefault(ip, deque())
    while seen and seen[0][0] <= now - PROTECTED_FOR:
        seen.popleft()
    named = {cid for _, cid in seen}
    if client_id not in named and len(named) >= PROTECT_PER_IP:
        return False
    seen.append((now, client_id))
    if len(_protections) > 4096:
        for other in list(_protections):
            entries = _protections[other]
            while entries and entries[0][0] <= now - PROTECTED_FOR:
                entries.popleft()
            if not entries:
                del _protections[other]
    return True
