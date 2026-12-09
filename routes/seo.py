"""Search-engine files: /sitemap.xml and /robots.txt.

Both are built per request from the app's own routes and the host the request
came in on, so any deployment (the Railway domain, a custom domain, localhost)
lists its own URLs and nothing has to be configured.

A page joins the sitemap by being marked with :func:`utils.seo.indexable`:
the sitemap walks the URL map, keeps the GET rules whose view is marked, and
expands a rule with arguments (``/convert/<slug>``) from the values the mark
supplies. JSON endpoints, downloads, account and sign-in pages are never
marked, so they stay out.
"""
from xml.sax.saxutils import escape

from flask import Blueprint, Response, current_app, url_for

from utils.seo import base_url, canonical_path, indexable_values, page_url

bp = Blueprint('seo', __name__)


@bp.app_context_processor
def _page_url():
    # templates/_meta.html: the canonical and og:url of every public page.
    return {'page_url': page_url}


# Paths a crawler has no reason to fetch: results, staged files, the JSON and
# file API, the account pages, billing (checkout, portal and the webhook) and
# the debug-only landing hero preview.
_DISALLOW = ('/download', '/api/v1/', '/packet/stage/', '/account',
             '/login', '/signup', '/forgot', '/reset/', '/verify/',
             '/billing/', '/landing/')


def sitemap_paths():
    """Every path the sitemap lists, sorted with ``/`` first."""
    paths = set()
    for rule in current_app.url_map.iter_rules():
        if 'GET' not in (rule.methods or ()):
            continue
        view = current_app.view_functions.get(rule.endpoint)
        values = indexable_values(view)
        if values is None:
            continue
        for kwargs in values:
            if set(kwargs) != set(rule.arguments):
                continue
            # A view on two rules (merge.index at / and /merge) lists each
            # rule's own path; url_for would name the same one twice.
            path = rule.rule if not rule.arguments else url_for(rule.endpoint, **kwargs)
            paths.add(canonical_path(path))
    return sorted(paths, key=lambda p: (p != '/', p))


@bp.route('/sitemap.xml')
def sitemap():
    root = base_url()
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for path in sitemap_paths():
        lines.append(f'  <url><loc>{escape(root + path)}</loc></url>')
    lines.append('</urlset>')
    return Response('\n'.join(lines) + '\n', mimetype='application/xml')


@bp.route('/robots.txt')
def robots():
    lines = ['User-agent: *']
    lines += [f'Disallow: {path}' for path in _DISALLOW]
    lines += ['', f'Sitemap: {base_url()}/sitemap.xml']
    return Response('\n'.join(lines) + '\n', mimetype='text/plain')
