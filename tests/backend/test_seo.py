"""Common-conversion pages, /sitemap.xml, /robots.txt and the tool pages' meta
tags (utils/convert_pages.py, utils/seo.py, routes/seo.py, templates/_meta.html).

Reuses the ``client`` fixture from tests/backend/conftest.py.
"""
import html
import re
import xml.etree.ElementTree as ET

import pytest

import transforms
from utils.convert_pages import pair_pages

HOST = 'https://docs.example.test'
SITEMAP_NS = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}

PAGES = pair_pages()
SLUGS = [page['slug'] for page in PAGES]

TOOL_PAGES = ['/', '/packet', '/convert', '/pages', '/print', '/export',
              '/security', '/api']

# The pages named when this feature was asked for: each must be served.
EXPECTED_SLUGS = ['heic-to-jpg', 'word-to-pdf', 'markdown-to-pdf',
                  'csv-to-json', 'pdf-to-images', 'image-to-text']


def _sitemap_locs(client):
    resp = client.get('/sitemap.xml', base_url=HOST)
    assert resp.status_code == 200
    root = ET.fromstring(resp.data)
    return [loc.text for loc in root.findall('sm:url/sm:loc', SITEMAP_NS)]


def _meta(body, attr, name):
    match = re.search(r'<meta %s="%s" content="([^"]*)">' % (attr, re.escape(name)), body)
    return html.unescape(match.group(1)) if match else None


def _h1_text(body):
    match = re.search(r'<h1>(.*?)</h1>', body, re.S)
    return re.sub(r'<[^>]+>', '', match.group(1)).strip()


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
    assert f'{HOST}/convert/heic-to-jpg' not in _sitemap_locs(client)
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
    resp = client.get(f'/convert/{slug}', base_url=HOST)
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)

    assert html.unescape(re.search(r'<title>(.*?)</title>', body).group(1)) == \
        page['title'] + ' — Docist'
    assert _meta(body, 'name', 'description') == page['description']
    assert _meta(body, 'property', 'og:title') == page['title'] + ' — Docist'
    assert _meta(body, 'property', 'og:url') == f'{HOST}/convert/{slug}'
    assert f'<link rel="canonical" href="{HOST}/convert/{slug}">' in body
    assert _h1_text(body) == page['heading']
    assert html.escape(page['explanation'], quote=False) in body
    # The Convert tool, preset to this pair.
    assert f'data-preset-target="{page["target"]}"' in body
    assert f'accept="{page["accept"]}"' in body
    assert 'id="runBtn"' in body and '/static/convert.js' in body


@pytest.mark.parametrize('slug', SLUGS)
def test_pair_page_is_in_sitemap(client, slug):
    assert f'{HOST}/convert/{slug}' in _sitemap_locs(client)


@pytest.mark.parametrize('slug', [
    'pdf-to-word',        # no such transform
    'mp4-to-pdf',         # no such source
    'jpg-to-jpg',
    'heic-to-gif',        # a real transform without a page of its own
    'HEIC-to-JPG',
    'nonsense',
])
def test_unsupported_pair_is_404(client, slug):
    assert client.get(f'/convert/{slug}').status_code == 404


def test_titles_and_descriptions_are_distinct(client):
    titles, descriptions = set(), set()
    for loc in _sitemap_locs(client):
        body = client.get(loc[len(HOST):], base_url=HOST).get_data(as_text=True)
        titles.add(re.search(r'<title>(.*?)</title>', body).group(1))
        descriptions.add(_meta(body, 'name', 'description'))
    count = len(_sitemap_locs(client))
    assert len(titles) == count and len(descriptions) == count


def test_convert_page_links_every_pair_page(client):
    body = client.get('/convert').get_data(as_text=True)
    for slug in SLUGS:
        assert f'href="/convert/{slug}"' in body
    assert 'data-preset-target' not in body


def test_pair_copy_makes_no_speed_or_ranking_claims():
    banned = re.compile(r'\b(fast|fastest|quick|instant|best|better|unlike|'
                        r'perfect|highest|lossless quality)\b', re.I)
    for page in PAGES:
        for key in ('title', 'heading', 'description', 'explanation'):
            assert not banned.search(page[key]), (page['slug'], key)


# --------------------------------------------------------------------------
# Sitemap and robots.txt
# --------------------------------------------------------------------------
def test_sitemap_uses_request_host_and_lists_tool_pages(client):
    locs = _sitemap_locs(client)
    assert locs[0] == f'{HOST}/'
    for path in TOOL_PAGES:
        assert HOST + path in locs
    assert all(loc.startswith(HOST + '/') for loc in locs)
    assert len(locs) == len(set(locs))
    other = client.get('/sitemap.xml', base_url='http://localhost:5010').get_data(as_text=True)
    assert '<loc>http://localhost:5010/convert</loc>' in other


def test_sitemap_leaves_out_non_pages(client):
    paths = {loc[len(HOST):] for loc in _sitemap_locs(client)}
    for path in ('/formats', '/convert/matrix', '/convert/targets', '/download',
                 '/healthz', '/api/v1/formats', '/account', '/login', '/signup',
                 '/forgot', '/sitemap.xml', '/robots.txt'):
        assert path not in paths


def test_every_sitemap_url_serves(client):
    for loc in _sitemap_locs(client):
        assert client.get(loc[len(HOST):], base_url=HOST).status_code == 200, loc


def test_robots_points_at_sitemap_on_request_host(client):
    resp = client.get('/robots.txt', base_url=HOST)
    assert resp.status_code == 200
    assert resp.mimetype == 'text/plain'
    text = resp.get_data(as_text=True)
    assert text.startswith('User-agent: *\n')
    assert f'Sitemap: {HOST}/sitemap.xml' in text
    assert 'Disallow: /download' in text
    assert 'Disallow: /api/v1/' in text
    assert '\nDisallow: /\n' not in text


# --------------------------------------------------------------------------
# Tool pages' meta tags
# --------------------------------------------------------------------------
@pytest.mark.parametrize('path', TOOL_PAGES)
def test_tool_page_has_description_and_open_graph(client, path):
    resp = client.get(path, base_url=HOST)
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    title = html.unescape(re.search(r'<title>(.*?)</title>', body).group(1))
    description = _meta(body, 'name', 'description')
    assert title.startswith('Docist — ')
    assert description and len(description) > 50
    assert _meta(body, 'property', 'og:title') == title
    assert _meta(body, 'property', 'og:description') == description
    assert _meta(body, 'property', 'og:type') == 'website'
    assert _meta(body, 'property', 'og:site_name') == 'Docist'
    assert _meta(body, 'property', 'og:url') == HOST + path
    assert f'<link rel="canonical" href="{HOST}{path}">' in body
    assert body.count('<title>') == 1


def test_canonical_drops_the_query_string(client):
    body = client.get('/?walkthrough=start', base_url=HOST).get_data(as_text=True)
    assert f'<link rel="canonical" href="{HOST}/">' in body


# ---- The launch pages: landing, pricing and the legal pages ----

import app as flask_app_module  # noqa: E402

PUBLIC_PAGES = ['/pricing', '/privacy', '/terms', '/refunds']
PRIVATE_PREFIXES = ['/account', '/billing/', '/login', '/signup', '/landing/']


def test_sitemap_lists_the_public_launch_pages(client):
    paths = {loc[len(HOST):] for loc in _sitemap_locs(client)}
    for path in PUBLIC_PAGES:
        assert path in paths, path
    for prefix in PRIVATE_PREFIXES:
        assert not any(p.startswith(prefix) for p in paths), prefix


def test_landing_switch_decides_what_slash_is(client, monkeypatch):
    # Off: / is the merge page, listed once; /merge is the same page.
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_PAGE', False)
    paths = [loc[len(HOST):] for loc in _sitemap_locs(client)]
    assert paths[0] == '/' and '/merge' not in paths
    merge = client.get('/merge', base_url=HOST).get_data(as_text=True)
    assert f'<link rel="canonical" href="{HOST}/">' in merge
    # On: / is the landing page and /merge is listed as the merge page.
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_PAGE', True)
    paths = [loc[len(HOST):] for loc in _sitemap_locs(client)]
    assert paths[0] == '/' and '/merge' in paths
    merge = client.get('/merge', base_url=HOST).get_data(as_text=True)
    assert f'<link rel="canonical" href="{HOST}/merge">' in merge


def test_robots_keeps_account_billing_and_webhook_out(client):
    text = client.get('/robots.txt', base_url=HOST).get_data(as_text=True)
    for path in ('/account', '/billing/', '/landing/'):
        assert f'Disallow: {path}\n' in text, path
    for path in PUBLIC_PAGES:
        assert f'Disallow: {path}\n' not in text, path


@pytest.mark.parametrize('path', PUBLIC_PAGES)
def test_launch_pages_have_meta_tags(client, path):
    body = client.get(path, base_url=HOST).get_data(as_text=True)
    assert _meta(body, 'name', 'description')
    assert f'<link rel="canonical" href="{HOST}{path}">' in body
    assert _meta(body, 'property', 'og:url') == HOST + path


BASE = 'https://docist.example.org'


def test_base_url_setting_names_one_address_everywhere(client, monkeypatch):
    monkeypatch.setenv('DOCIST_BASE_URL', BASE + '/')
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_PAGE', True)
    for path in ['/', '/merge', '/convert', '/convert/heic-to-jpg', '/api'] + PUBLIC_PAGES:
        body = client.get(path, base_url=HOST).get_data(as_text=True)
        canonical = re.search(r'<link rel="canonical" href="([^"]+)">', body).group(1)
        assert canonical == BASE + path, path
        assert HOST not in body, path
    locs = _sitemap_locs(client)
    assert locs and all(loc.startswith(BASE + '/') for loc in locs)
    robots = client.get('/robots.txt', base_url=HOST).get_data(as_text=True)
    assert f'Sitemap: {BASE}/sitemap.xml' in robots
