"""What search engines see: which pages are listed, and under which address.

:func:`indexable` marks a view as a public page for the sitemap
(routes/seo.py). A view whose rule takes arguments passes ``values``, a
callable returning one dict of rule arguments per page to list.

:func:`base_url` is the scheme and host of the current request, so the
sitemap, robots.txt and each page's canonical and Open Graph URLs name the
address the visitor actually used. The scheme is right behind a proxy when
``DOCIST_TRUSTED_PROXIES`` is set (app.py), since ProxyFix then applies
``X-Forwarded-Proto``.
"""
from flask import current_app, request


def indexable(view=None, *, values=None):
    """Mark ``view`` for the sitemap. Use as ``@indexable`` or
    ``@indexable(values=lambda: [{'slug': 'a'}, ...])``, under the route
    decorator."""
    def mark(func):
        func.sitemap_values = values or (lambda: [{}])
        return func
    return mark(view) if view is not None else mark


def indexable_values(view):
    """The rule-argument dicts to list for ``view``, or None if unmarked."""
    values = getattr(view, 'sitemap_values', None)
    return None if values is None else list(values())


def base_url():
    """``https://host`` of the current request, with no trailing slash."""
    return request.host_url.rstrip('/')


def canonical_path(path):
    """The address a page is listed under. With the landing page off, / and
    /merge serve the same merge page, and / is its address."""
    if path == '/merge' and not current_app.config.get('LANDING_PAGE'):
        return '/'
    return path


def page_url():
    """The current page's URL without its query string."""
    return base_url() + canonical_path(request.path)
