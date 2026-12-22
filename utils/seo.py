"""What search engines see: which pages are listed, under which address, and
with which title and description.

``PAGES`` is the one list of public pages, by endpoint, in sitemap order,
each with the title and description its meta tags carry
(templates/_meta.html, included by templates/_head.html). A template keeps
its own ``<title>``; tests/backend/test_seo.py checks the two agree. The
common-conversion pages (utils/convert_pages.py) are one entry whose slugs
come from :func:`pair_slugs`.

The merge page's endpoint serves two paths (routes/merge.py). While the
landing page is off, / and /merge are the same merge page: / is listed and is
the canonical address of both. While it is on, / is the landing page, with
the title and description in ``LANDING``, and /merge the merge page, and the
sitemap lists both.

``NOT_PAGES`` names every other GET endpoint and why it stays out. A GET
route in neither fails test_seo.py, so a new page is listed or excluded on
purpose.

Addresses: :func:`site_origin` is the public origin from
``utils/public_url.base_url()`` (``DOCIST_BASE_URL``), so the sitemap,
robots.txt, canonical and Open Graph URLs name one address whichever host a
visitor used. With the setting unset they fall back to the scheme and host of
the current request (right behind a proxy when ``DOCIST_TRUSTED_PROXIES`` is
set, app.py).
"""
from flask import g, request, url_for

from utils import public_url
from utils.convert_pages import pair_page, pair_pages

# The common-conversion pages: one endpoint, a page per slug.
PAIR_ENDPOINT = 'convert.convert_pair'
# The merge page, at / and /merge; the landing page at / when it is on.
MERGE_ENDPOINT = 'merge.index'
MERGE_PATH = '/merge'

# The landing page's title and description (templates/landing.html).
LANDING = (
    'Docist: turn a pile of files into one PDF packet',
    'Drop in Word docs, PDFs, phone photos and spreadsheets. Docist turns '
    'each one into PDF pages, puts them in your order, numbers the pages and '
    'hands back one file. No account needed.')

# endpoint -> (title, description). Titles match the templates' <title>s.
# The pair pages' come from utils/convert_pages.py.
PAGES = {
    'merge.index': (
        'Docist — Merge & Convert',
        'Merge PDFs, Word documents, Markdown, images, spreadsheets and more '
        'into one PDF, in the order you choose, with optional page numbers '
        'and bookmarks. No account needed.'),
    'packet.index': (
        'Docist — Packet Builder',
        'Build one PDF packet from files of any kind: arrange their pages, '
        'group them into sections, and add a cover, divider pages, a linked '
        'contents page and page numbers.'),
    'convert.convert_index': (
        'Docist — Convert Files',
        'Convert files between formats: images (HEIC, PNG, JPG, WebP), Word, '
        'Markdown, HTML, CSV, Excel, JSON, YAML and PDF, including PDF to '
        'images and image to text with OCR.'),
    PAIR_ENDPOINT: None,
    'pages.pages_index': (
        'Docist — Page Tools',
        'Extract, remove, rotate or split PDF pages, compress a PDF, or make '
        'a scanned PDF searchable with OCR, picking pages from a thumbnail '
        'grid.'),
    'print.print_index': (
        'Docist — Print Prep',
        'Prepare a PDF for printing: put 2 or 4 pages on each sheet (N-up), '
        'or lay it out as a saddle-stitch booklet to fold and staple.'),
    'export.export_index': (
        'Docist — Export',
        "Turn PDF pages into PNG or JPG images at the resolution you choose, "
        "or extract a PDF's text, with OCR for scanned pages."),
    'security.security': (
        'Docist — Watermark & Security',
        'Add a text watermark, headers and footers or Bates numbers to a '
        'PDF, protect it with an AES-256 password, or unlock a PDF whose '
        'password you know.'),
    'api.api_docs': (
        'Docist — API',
        "Docist's REST API: merge, convert, split, OCR, watermark and protect "
        "documents with one multipart request, and get the finished file "
        "back in the response."),
    'billing.pricing': (
        'Docist — Pricing',
        "Docist's plans: every tool free within a daily limit, and a paid "
        "plan with larger uploads and the full Word engine."),
    'connect.page': (
        'Docist — Connect an AI assistant',
        'Add Docist to Claude, ChatGPT or a coding agent such as Claude Code, '
        'Codex or OpenCode: the connector address, the steps for each one, '
        'and the tools it offers.'),
    'legal.privacy': (
        'Docist — Privacy',
        'What this Docist server keeps about you, where and for how long: '
        'your files, guest use, accounts, payments and email.'),
    'legal.terms': (
        'Docist — Terms',
        'How Docist works and what it expects of you: the daily limits, '
        'upload caps, your account, plans and payment, and refunds and '
        'cancelling.'),
    'legal.refunds': (
        'Docist — Refunds',
        "How refunds and cancelling work for Docist's paid plan: a full "
        "refund on request within the refund window, cancel anytime, and "
        "how to ask."),
}

LEGAL_ENDPOINTS = ('legal.privacy', 'legal.terms', 'legal.refunds')
# The connector's setup page: a 404, and out of the sitemap, while the
# connector is off (DOCIST_MCP_REMOTE).
CONNECT_ENDPOINT = 'connect.page'

# Every other GET endpoint, and why no search engine is pointed at it.
NOT_PAGES = {
    'static': 'stylesheets, scripts, fonts and images',
    'healthz': "the host's health check",
    'landing.hero_preview': 'the hero options, debug and testing mode only',
    'seo.sitemap': 'the sitemap itself',
    'seo.robots': 'robots.txt itself',
    'merge.formats': 'JSON for the tool pages',
    'merge.download_file': 'results, private to whoever made them',
    'convert.convert_matrix': 'JSON for the tool pages',
    'convert.convert_targets': 'JSON for the tool pages',
    'api.api_formats': 'JSON for API clients',
    'packet_stage.page': 'staged files, private to one browser',
    'packet_stage.thumb': 'staged files, private to one browser',
    'account.account': 'signed-in only',
    'auth.login': 'sign-in form',
    'auth.signup': 'sign-up form',
    'auth.forgot': 'password-reset form',
    'auth.reset': 'one-time emailed link',
    'auth.verify': 'one-time emailed link',
    'oauth.resource_metadata': "JSON for assistant apps: the connector's sign-in",
    'oauth.server_metadata': "JSON for assistant apps: the connector's sign-in",
    'oauth.authorize': 'the consent page an app sends a person to; never indexed',
    'mcp.endpoint': "the connector's MCP endpoint, for assistant apps; GET is a 405",
    'files.page': "signed-in only: the files a person's assistant works on",
    'files.download': 'files, private to the account that owns them',
}

# Paths a crawler has no reason to fetch: results, staged files, the JSON and
# file API, the account and sign-in pages, billing (checkout, portal and the
# webhook), the debug-only landing hero preview, and the assistant
# connector's sign-in, protocol, file and discovery paths.
DISALLOW = ('/download', '/api/v1/', '/packet/stage/', '/account',
            '/login', '/signup', '/forgot', '/reset/', '/verify/',
            '/billing/', '/landing/',
            '/oauth/', '/mcp', '/files', '/.well-known/')


def pair_slugs():
    """The slug of every common-conversion page served today."""
    return [page['slug'] for page in pair_pages()]


def _legal_published():
    from routes.legal import legal_pages_published
    return legal_pages_published()


def _landing_on():
    from routes.landing import enabled
    return enabled()


def merge_paths():
    """The paths the sitemap lists for the merge endpoint: / always, and
    /merge too while the landing page has /."""
    return ['/', MERGE_PATH] if _landing_on() else ['/']


def canonical_path(path):
    """The address a page at ``path`` is listed under: /merge is the merge
    page's address only while the landing page has /; otherwise it is /."""
    if path == MERGE_PATH and not _landing_on():
        return '/'
    return path


def listed(endpoint):
    """True when the sitemap may list ``endpoint`` now: /pricing only while
    billing is on, /connect only while the connector is on, the legal pages
    only once published."""
    if endpoint == CONNECT_ENDPOINT:
        import mcp_remote
        return mcp_remote.enabled()
    if endpoint == 'billing.pricing':
        from utils import billing
        return billing.enabled()
    if endpoint in LEGAL_ENDPOINTS:
        return _legal_published()
    return endpoint in PAGES


def sitemap_paths():
    """Every path the sitemap lists, in ``PAGES`` order, ``/`` first."""
    paths = []
    for endpoint in PAGES:
        if not listed(endpoint):
            continue
        if endpoint == PAIR_ENDPOINT:
            paths += [url_for(endpoint, slug=slug) for slug in pair_slugs()]
        elif endpoint == MERGE_ENDPOINT:
            paths += merge_paths()
        else:
            paths.append(url_for(endpoint))
    return paths


def site_origin():
    """The site's public origin, with no trailing slash: ``DOCIST_BASE_URL``
    when it is set to a usable origin, else the scheme and host of the
    current request."""
    return public_url.base_url() or request.host_url.rstrip('/')


def page_meta():
    """The current page's title, description and URL for its meta tags, or
    None for a page not in ``PAGES``. The URL has no query string, and is
    the page's canonical address (:func:`canonical_path`). An error page
    (routes/errors.client_error) has none, whatever address it answers."""
    if g.get('error_page'):
        return None
    endpoint = request.endpoint
    if endpoint == PAIR_ENDPOINT:
        page = pair_page((request.view_args or {}).get('slug'))
        if page is None:
            return None
        title, description = page['title'] + ' — Docist', page['description']
    elif endpoint == MERGE_ENDPOINT and request.path == '/' and _landing_on():
        title, description = LANDING
    else:
        entry = PAGES.get(endpoint)
        if entry is None:
            return None
        title, description = entry
        if endpoint in LEGAL_ENDPOINTS and not _legal_published():
            title += ' (draft)'
    return {'title': title, 'description': description,
            'url': site_origin() + canonical_path(request.path)}
