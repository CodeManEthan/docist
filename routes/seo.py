"""Search-engine files: /sitemap.xml and /robots.txt.

Both are built per request from utils/seo.py: the sitemap lists the pages in
``seo.PAGES`` that may be listed now, and robots.txt keeps crawlers off
``seo.DISALLOW``. Every URL starts with ``seo.site_origin()``. No
``lastmod``, ``changefreq`` or ``priority``: there is no honest date to give.
"""
from xml.sax.saxutils import escape

from flask import Blueprint, Response

from utils import seo

bp = Blueprint('seo', __name__)


@bp.app_context_processor
def _page_meta():
    # templates/_meta.html: each public page's description, canonical and
    # Open Graph tags.
    return {'page_meta': seo.page_meta}


@bp.route('/sitemap.xml')
def sitemap():
    root = seo.site_origin()
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for path in seo.sitemap_paths():
        lines.append(f'  <url><loc>{escape(root + path)}</loc></url>')
    lines.append('</urlset>')
    return Response('\n'.join(lines) + '\n', mimetype='application/xml')


@bp.route('/robots.txt')
def robots():
    lines = ['User-agent: *']
    lines += [f'Disallow: {path}' for path in seo.DISALLOW]
    lines += ['', f'Sitemap: {seo.site_origin()}/sitemap.xml']
    return Response('\n'.join(lines) + '\n', mimetype='text/plain')
