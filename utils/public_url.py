"""The site's one public origin, ``DOCIST_BASE_URL``.

Everything that needs the public address (email links, billing's return
links, and the page tags, sitemap and robots.txt of utils/seo.py) reads it
through :func:`base_url` and nowhere else, so the setting has one meaning and
one check. Links are never built from a request's Host header here: a
poisoned Host would otherwise land in an email or a redirect. Only the page
tags fall back to the request's host, in utils/seo.py, when this is None.

The value must be an origin: ``scheme://host`` with an optional port and no
path, query, fragment or user info. The scheme is https, or http only for
localhost (``localhost``, ``127.0.0.1`` or ``[::1]``), so a local dev server
can still send itself links. Trailing slashes are dropped; the rest of the
value is kept as written.

The setting is read from the environment at call time, not import time.
"""
import logging
import os
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

ENV = 'DOCIST_BASE_URL'
LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})

# Values already warned about, so a bad setting logs once per process rather
# than once per email or page.
_warned = set()


def normalize(value):
    """``value`` as a public origin with no trailing slash, or None if blank.

    Raises ValueError, naming the problem, when ``value`` is set but is not
    an https origin (or an http one on localhost) with no path.
    """
    value = (value or '').strip().rstrip('/')
    if not value:
        return None
    if any(ch.isspace() for ch in value):
        raise ValueError('it contains whitespace')
    parts = urlsplit(value)
    scheme = parts.scheme.lower()
    if scheme not in ('https', 'http') or not parts.netloc:
        raise ValueError('it is not an http(s) address such as https://docist.example')
    if parts.username is not None or parts.password is not None:
        raise ValueError('it carries user info')
    host = (parts.hostname or '').lower()
    if not host:
        raise ValueError('it names no host')
    try:
        parts.port
    except ValueError:
        raise ValueError('its port is not a number from 0 to 65535') from None
    if parts.path or '?' in value or '#' in value:
        raise ValueError('it has a path, query or fragment; give the origin alone')
    if scheme == 'http' and host not in LOCAL_HOSTS:
        raise ValueError('http is allowed only for localhost; use https')
    return value


def base_url():
    """``DOCIST_BASE_URL`` as an origin with no trailing slash, or None.

    None when the setting is unset or blank, and also when it is set to a
    value :func:`normalize` refuses; that case logs a warning naming the
    problem, so callers treat a bad value as no public origin at all.
    """
    raw = os.environ.get(ENV)
    try:
        return normalize(raw)
    except ValueError as exc:
        if raw not in _warned:
            _warned.add(raw)
            log.warning('%s is ignored: %s (got %r)', ENV, exc, raw)
        return None
