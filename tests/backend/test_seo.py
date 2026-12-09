"""Common-conversion pages, /sitemap.xml, /robots.txt and the public pages'
meta tags (utils/convert_pages.py, utils/seo.py, routes/seo.py,
templates/_meta.html).

Reuses the ``client`` fixture from tests/backend/conftest.py.
"""
import html
import re
import xml.etree.ElementTree as ET

import pytest

import app as flask_app_module
import transforms
from billing_helpers import billing_off, billing_on  # noqa: F401 (fixtures)
from utils import seo
from utils.convert_pages import pair_pages

HOST = 'https://docs.example.test'
BASE = 'https://docist.example.org'
SITEMAP_NS = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}

PAGES = pair_pages()
SLUGS = [page['slug'] for page in PAGES]

TOOL_PAGES = ['/', '/packet', '/convert', '/pages', '/print', '/export',
              '/security', '/api']
LEGAL_PAGES = ['/privacy', '/terms', '/refunds']

# The pages named when this feature was asked for: each must be served.
EXPECTED_SLUGS = ['heic-to-jpg', 'word-to-pdf', 'markdown-to-pdf',
                  'csv-to-json', 'pdf-to-images', 'image-to-text']


@pytest.fixture(autouse=True)
def _no_base_url(monkeypatch):
    """Each test starts with DOCIST_BASE_URL unset and sets it itself."""
    monkeypatch.delenv('DOCIST_BASE_URL', raising=False)


@pytest.fixture
def config(monkeypatch):
    def _set(**values):
        for key, value in values.items():
            monkeypatch.setitem(flask_app_module.app.config, key, value)
    return _set


def _sitemap_locs(client, host=HOST):
    resp = client.get('/sitemap.xml', base_url=host)
    assert resp.status_code == 200
    assert resp.mimetype == 'application/xml'
    root = ET.fromstring(resp.data)
    return [loc.text for loc in root.findall('sm:url/sm:loc', SITEMAP_NS)]


def _sitemap_paths(client, origin=HOST):
    locs = _sitemap_locs(client)
    assert all(loc.startswith(origin + '/') for loc in locs), locs
    return [loc[len(origin):] for loc in locs]


def _meta(body, attr, name):
    match = re.search(r'<meta %s="%s" content="([^"]*)">' % (attr, re.escape(name)), body)
    return html.unescape(match.group(1)) if match else None


def _title(body):
    return html.unescape(re.search(r'<title>(.*?)</title>', body, re.S).group(1))


def _canonical(body):
    match = re.search(r'<link rel="canonical" href="([^"]*)">', body)
    return html.unescape(match.group(1)) if match else None


def _h1_text(body):
    match = re.search(r'<h1>(.*?)</h1>', body, re.S)
    return re.sub(r'<[^>]+>', '', match.group(1)).strip()


def _get(client, path, host=HOST):
    resp = client.get(path, base_url=host)
    assert resp.status_code == 200, path
    return resp.get_data(as_text=True)


def _all_listed_paths():
    """Every page in the list, whether or not the sitemap lists it now."""
    with flask_app_module.app.test_request_context():
        paths = []
        for endpoint in seo.PAGES:
            if endpoint == seo.PAIR_ENDPOINT:
                paths += [f'/convert/{slug}' for slug in seo.pair_slugs()]
            else:
                paths.append(flask_app_module.app.url_for(endpoint))
        return paths


# --------------------------------------------------------------------------
# The pair catalogue follows the registry
# --------------------------------------------------------------------------
def test_expected_pages_are_served():
    assert set(EXPECTED_SLUGS) <= set(SLUGS)


def test_every_page_names_real_pairs():
    assert len(SLUGS) == len(set(SLUGS))
    for page in PAGES:
        assert page['sources']
        for src in page['sources']:
            assert transforms.get_transform(src, page['target']) is not None, (
                page['slug'], src)


def test_a_pair_the_registry_drops_loses_its_page(client, monkeypatch):
    monkeypatch.setattr(transforms, '_DIRECT', {
        key: func for key, func in transforms._DIRECT.items()
        if key[0] not in ('.heic', '.heif')
    })
    assert client.get('/convert/heic-to-jpg').status_code == 404
    assert '/convert/heic-to-jpg' not in _sitemap_paths(client)
    # image-to-pdf stays, without the HEIC sources.
    resp = client.get('/convert/image-to-pdf')
    assert resp.status_code == 200
    assert '.heic' not in re.search(r'accept="([^"]*)"', resp.get_data(as_text=True)).group(1)


# --------------------------------------------------------------------------
# Each pair page
# --------------------------------------------------------------------------
@pytest.mark.parametrize('slug', SLUGS)
def test_pair_page_renders(client, slug):
    page = next(p for p in PAGES if p['slug'] == slug)
    body = _get(client, f'/convert/{slug}')
    assert _title(body) == page['title'] + ' — Docist'
    assert page['title'] == f"{page['name']} converter"
    assert _meta(body, 'name', 'description') == page['description']
    assert _meta(body, 'property', 'og:title') == page['title'] + ' — Docist'
    assert _meta(body, 'property', 'og:url') == f'{HOST}/convert/{slug}'
    assert _canonical(body) == f'{HOST}/convert/{slug}'
    assert _h1_text(body) == page['heading']
    assert html.escape(page['explanation'], quote=False) in body
    # The Convert tool, preset to this pair.
    assert f'data-preset-target="{page["target"]}"' in body
    assert f'accept="{page["accept"]}"' in body
    assert 'id="runBtn"' in body and '/static/convert.js' in body


@pytest.mark.parametrize('slug', [
    'pdf-to-word',        # no such transform
    'mp4-to-pdf',         # no such source
    'jpg-to-jpg',
    'heic-to-gif',        # a real transform without a page of its own
    'HEIC-to-JPG',
    'nonsense',
    'run',                # GET /convert/run; its POST is the tool's
])
def test_unsupported_pair_is_404(client, slug):
    assert client.get(f'/convert/{slug}').status_code == 404


def test_convert_run_still_takes_posts(client):
    # No file: the tool's own refusal, not a 404 or 405.
    resp = client.post('/convert/run', data={'target': '.pdf'})
    assert resp.status_code == 400


def test_convert_page_links_every_pair_page(client):
    body = _get(client, '/convert')
    for slug in SLUGS:
        assert f'href="/convert/{slug}"' in body
    assert 'Common conversions' in body
    assert 'data-preset-target' not in body


def test_pair_page_links_the_others_and_back(client):
    body = _get(client, '/convert/word-to-pdf')
    assert 'href="/convert"' in body
    for slug in SLUGS:
        if slug != 'word-to-pdf':
            assert f'href="/convert/{slug}"' in body
    assert 'href="/convert/word-to-pdf"' not in body


def test_pair_copy_makes_no_speed_or_ranking_claims():
    banned = re.compile(r'\b(fast|faster|fastest|quick|quickly|instant|instantly|'
                        r'best|better|unlike|perfect|highest|lossless quality|'
                        r'#1|top|free forever)\b', re.I)
    texts = [(page['slug'], page[key]) for page in PAGES
             for key in ('title', 'heading', 'description', 'explanation')]
    texts += [(endpoint, part) for endpoint, entry in seo.PAGES.items() if entry
              for part in entry]
    for where, text in texts:
        assert not banned.search(text), (where, text)


def test_word_page_says_what_each_tier_gets():
    word = next(p for p in PAGES if p['slug'] == 'word-to-pdf')
    assert 'simplified' in word['explanation']
    assert 'paid accounts get the full Word engine' in word['explanation']


# --------------------------------------------------------------------------
# The one page list
# --------------------------------------------------------------------------
def test_every_get_route_is_listed_or_excluded():
    """A new GET route fails here until it joins seo.PAGES or seo.NOT_PAGES."""
    app = flask_app_module.app
    endpoints = {rule.endpoint for rule in app.url_map.iter_rules()
                 if 'GET' in (rule.methods or ())}
    unknown = endpoints - set(seo.PAGES) - set(seo.NOT_PAGES)
    assert unknown == set(), unknown
    assert not set(seo.PAGES) & set(seo.NOT_PAGES)
    # Neither list names an endpoint that no longer exists.
    assert set(seo.PAGES) | set(seo.NOT_PAGES) <= endpoints
    assert all(seo.NOT_PAGES.values())


def test_no_route_module_marks_its_own_pages():
    """The list is in utils/seo.py, not spread over the route files."""
    from pathlib import Path
    routes = Path(flask_app_module.app.root_path) / 'routes'
    for path in routes.glob('*.py'):
        if path.name == 'seo.py':
            continue
        assert 'indexable' not in path.read_text(encoding='utf-8'), path.name


def test_titles_agree_with_the_templates_and_are_unique(client, config):
    """The table's title is the page's own <title>, drafts included, and no
    two pages share a title or a description. The connector is on, so its
    setup page answers."""
    config(MCP_REMOTE=True, OAUTH_ISSUER='https://docist.example')
    for published in (False, True):
        config(LEGAL_DRAFT=not published)
        titles, descriptions = [], []
        for path in _all_listed_paths():
            body = _get(client, path)
            title = _title(body)
            assert _meta(body, 'property', 'og:title') == title, path
            if path in LEGAL_PAGES:
                assert title.endswith(' (draft)') is not published, path
            description = _meta(body, 'name', 'description')
            assert description and len(description) > 50, path
            assert _meta(body, 'property', 'og:description') == description, path
            titles.append(title)
            descriptions.append(description)
        assert len(titles) == len(set(titles))
        assert len(descriptions) == len(set(descriptions))


def test_tool_page_titles_name_docist_first(client):
    for path in TOOL_PAGES:
        assert _title(_get(client, path)).startswith('Docist — '), path


@pytest.mark.parametrize('path', TOOL_PAGES + ['/pricing'] + LEGAL_PAGES)
def test_public_page_has_its_meta_tags(client, path):
    body = _get(client, path)
    head = body.split('</head>', 1)[0]
    assert _meta(head, 'property', 'og:type') == 'website'
    assert _meta(head, 'property', 'og:site_name') == 'Docist'
    assert _meta(head, 'property', 'og:url') == HOST + path
    assert _meta(head, 'name', 'twitter:card') == 'summary'
    assert _canonical(head) == HOST + path
    assert 'og:image' not in body
    for tag in ('<title>', 'name="description"', 'rel="canonical"', 'og:url'):
        assert body.count(tag) == 1, (path, tag)
    # After the shared head's font preload, before the stylesheet.
    assert head.index('rel="preload"') < head.index('rel="canonical"') \
        < head.index('href="/static/style.css"')


@pytest.mark.parametrize('path', ['/login', '/signup', '/forgot',
                                  '/reset/not-a-token'])
def test_other_pages_get_no_meta_tags(client, path):
    body = client.get(path, base_url=HOST).get_data(as_text=True)
    for tag in ('name="description"', 'rel="canonical"', 'og:'):
        assert tag not in body, (path, tag)


def test_account_page_gets_no_meta_tags(client, make_user, login):
    login(client, make_user())
    body = _get(client, '/account', host='http://localhost')
    assert 'rel="canonical"' not in body and 'og:' not in body


def test_canonical_drops_the_query_string(client):
    body = _get(client, '/?walkthrough=start')
    assert _canonical(body) == f'{HOST}/'
    body = _get(client, '/convert/heic-to-jpg?x=1')
    assert _canonical(body) == f'{HOST}/convert/heic-to-jpg'


# --------------------------------------------------------------------------
# Sitemap and robots.txt
# --------------------------------------------------------------------------
def test_sitemap_lists_the_tool_and_pair_pages_on_the_request_host(client):
    paths = _sitemap_paths(client)
    assert paths[0] == '/'
    for path in TOOL_PAGES:
        assert path in paths, path
    for slug in SLUGS:
        assert f'/convert/{slug}' in paths, slug
    assert len(paths) == len(set(paths))
    other = client.get('/sitemap.xml', base_url='http://localhost:5010').get_data(as_text=True)
    assert '<loc>http://localhost:5010/convert</loc>' in other


def test_sitemap_has_no_dates_or_priorities(client):
    body = client.get('/sitemap.xml', base_url=HOST).get_data(as_text=True)
    for tag in ('lastmod', 'changefreq', 'priority'):
        assert tag not in body


def test_sitemap_leaves_out_non_pages(client):
    paths = set(_sitemap_paths(client))
    for path in ('/formats', '/convert/matrix', '/convert/targets', '/download',
                 '/healthz', '/api/v1/formats', '/account', '/login', '/signup',
                 '/forgot', '/sitemap.xml', '/robots.txt'):
        assert path not in paths


def test_every_sitemap_url_serves(client, config):
    config(LEGAL_DRAFT=False)
    for path in _sitemap_paths(client):
        assert client.get(path, base_url=HOST).status_code == 200, path


def test_pricing_is_listed_only_while_billing_is_on(billing_off):
    client = billing_off
    assert '/pricing' not in _sitemap_paths(client)


def test_pricing_is_listed_while_billing_is_on(billing_on):
    client = billing_on
    paths = _sitemap_paths(client, origin='https://docist.example')
    assert '/pricing' in paths


def test_legal_pages_are_listed_only_once_published(client, config):
    config(LEGAL_DRAFT=True)
    paths = _sitemap_paths(client)
    for path in LEGAL_PAGES:
        assert path not in paths, path
    config(LEGAL_DRAFT=False)
    paths = _sitemap_paths(client)
    for path in LEGAL_PAGES:
        assert path in paths, path


def test_robots_disallows_exactly_the_private_paths(client):
    resp = client.get('/robots.txt', base_url=HOST)
    assert resp.status_code == 200
    assert resp.mimetype == 'text/plain'
    assert resp.get_data(as_text=True) == (
        'User-agent: *\n'
        'Disallow: /download\n'
        'Disallow: /api/v1/\n'
        'Disallow: /packet/stage/\n'
        'Disallow: /account\n'
        'Disallow: /login\n'
        'Disallow: /signup\n'
        'Disallow: /forgot\n'
        'Disallow: /reset/\n'
        'Disallow: /verify/\n'
        'Disallow: /billing/\n'
        'Disallow: /landing/\n'
        'Disallow: /oauth/\n'
        'Disallow: /mcp\n'
        'Disallow: /files\n'
        'Disallow: /.well-known/\n'
        '\n'
        f'Sitemap: {HOST}/sitemap.xml\n')


def test_robots_blocks_no_listed_page(client, config):
    config(LEGAL_DRAFT=False)
    for path in _all_listed_paths():
        for prefix in seo.DISALLOW:
            assert not path.startswith(prefix), (path, prefix)


# --------------------------------------------------------------------------
# DOCIST_BASE_URL names one address everywhere
# --------------------------------------------------------------------------
def test_base_url_setting_names_one_address_everywhere(client, monkeypatch, config):
    monkeypatch.setenv('DOCIST_BASE_URL', BASE + '/')
    config(LEGAL_DRAFT=False)
    for path in ['/', '/convert', '/convert/heic-to-jpg', '/api', '/pricing'] + LEGAL_PAGES:
        body = _get(client, path)
        assert _canonical(body) == BASE + path, path
        assert _meta(body, 'property', 'og:url') == BASE + path, path
        assert HOST not in body, path
    paths = _sitemap_paths(client, origin=BASE)
    assert '/convert' in paths
    robots = client.get('/robots.txt', base_url=HOST).get_data(as_text=True)
    assert f'Sitemap: {BASE}/sitemap.xml' in robots
    assert HOST not in robots


def test_api_curl_examples_use_the_base_url(client, monkeypatch):
    assert f'curl -X POST {HOST}/api/v1/merge' in _get(client, '/api')
    monkeypatch.setenv('DOCIST_BASE_URL', BASE)
    assert f'curl -X POST {BASE}/api/v1/merge' in _get(client, '/api')


def test_a_refused_base_url_falls_back_to_the_request_host(client, monkeypatch):
    monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example/app')
    assert _canonical(_get(client, '/convert')) == f'{HOST}/convert'
    assert f'Sitemap: {HOST}/sitemap.xml' in client.get(
        '/robots.txt', base_url=HOST).get_data(as_text=True)


def test_page_addresses_come_from_one_place():
    """seo.site_origin() is the only builder of a page's public address."""
    from pathlib import Path
    root = Path(flask_app_module.app.root_path)
    source = (root / 'utils' / 'seo.py').read_text(encoding='utf-8')
    assert 'public_url.base_url()' in source
    assert source.count('host_url') == 1          # the request-host fallback
    for rel in ('routes/seo.py', 'routes/api.py', 'routes/convert.py'):
        assert 'host_url' not in (root / rel).read_text(encoding='utf-8'), rel
