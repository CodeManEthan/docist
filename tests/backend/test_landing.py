"""The landing page at / behind DOCIST_LANDING, and the merge page at /merge.

Unset, / is the merge page exactly as before and /merge serves it too, with
/ as its canonical address. Set, / is the landing page and the merge page
moves to /merge: the nav, the footer's walkthrough link and the walkthrough
(data-merge-home) follow it, and the sitemap lists both. Every figure on the
landing page comes from config or the registries, so the tests change the
config and look for the new figures.
"""
import html
import re
from pathlib import Path

import pytest

import app as flask_app_module
import transforms
from routes import landing
from routes.legal import PLACEHOLDER
from utils import seo

ROOT = Path(__file__).resolve().parents[2]
NAV_RE = re.compile(r'<nav class="tool-nav"[^>]*>(.*?)</nav>', re.S)
TOOL_PATHS = ['/packet', '/convert', '/pages', '/print', '/export', '/security',
              '/api', '/login', '/pricing', '/convert/heic-to-jpg']


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    """Each test starts from the shipped defaults it relies on: no public
    origin, the legal pages in draft, no maker and no contact address."""
    monkeypatch.delenv('DOCIST_BASE_URL', raising=False)
    config = flask_app_module.app.config
    for key, value in (('LEGAL_DRAFT', True), ('MAKER', ''), ('CONTACT_EMAIL', ''),
                       ('LANDING_PAGE', False)):
        monkeypatch.setitem(config, key, value)


@pytest.fixture
def landing_on(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_PAGE', True)
    return client


def _body(client, path, **kwargs):
    response = client.get(path, **kwargs)
    assert response.status_code == 200, path
    return response.get_data(as_text=True)


def _strip_tokens(body):
    # The CSRF token differs per session.
    body = re.sub(r'name="csrf-token" content="[^"]+"', 'name="csrf-token"', body)
    return re.sub(r'name="csrf_token" value="[^"]+"', 'name="csrf_token"', body)


def _meta(body, attr, name):
    match = re.search(r'<meta %s="%s" content="([^"]*)">' % (attr, re.escape(name)), body)
    return html.unescape(match.group(1)) if match else None


def _title(body):
    return html.unescape(re.search(r'<title>(.*?)</title>', body, re.S).group(1))


def _canonical(body):
    match = re.search(r'<link rel="canonical" href="([^"]*)">', body)
    return html.unescape(match.group(1)) if match else None


def _footer(body):
    # The site footer (the Packet Builder has a <footer> of its own).
    start = body.index('<footer class="site-footer')
    return body[start:body.index('</footer>', start)]


def _sitemap_paths(client, host='http://localhost'):
    body = _body(client, '/sitemap.xml')
    return [loc[len(host):] for loc in re.findall(r'<loc>([^<]+)</loc>', body)]


# ---- Switch off: / is unchanged and /merge serves the same page ----

def test_switch_defaults_off(monkeypatch):
    # app.py reads DOCIST_LANDING once; the test environment leaves it unset.
    monkeypatch.undo()
    assert flask_app_module.app.config['LANDING_PAGE'] is False


def test_switch_off_root_is_the_merge_page(client):
    body = _body(client, '/')
    assert _title(body) == 'Docist — Merge & Convert'
    assert 'id="sampleBtn"' in body and '/static/app.js' in body
    assert 'landing.css' not in body
    nav = NAV_RE.search(body).group(1)
    assert '<a href="/" class="active">Merge</a>' in nav
    assert 'data-merge-home' not in body
    assert 'href="/?walkthrough=start"' in body


def test_switch_off_merge_path_serves_the_same_page(client):
    assert _strip_tokens(_body(client, '/merge')) == _strip_tokens(_body(client, '/'))


def test_switch_off_merge_path_is_canonical_at_root_and_not_listed(client):
    assert _canonical(_body(client, '/merge')) == 'http://localhost/'
    assert _meta(_body(client, '/merge'), 'property', 'og:url') == 'http://localhost/'
    paths = _sitemap_paths(client)
    assert paths[0] == '/'
    assert '/merge' not in paths


def test_merge_path_is_the_merge_endpoint(client):
    # The upload-limit meta tag is keyed on the endpoint name, so /merge must
    # resolve to merge.index like / does.
    with flask_app_module.app.test_request_context('/merge'):
        from flask import request
        assert request.url_rule.endpoint == 'merge.index'
    assert '<meta name="docist-upload-limit"' in _body(client, '/merge')


def test_merge_uploads_still_post_to_upload(client):
    # Only the page moved: the merge form's endpoints are where they were.
    assert client.post('/merge').status_code == 405


# ---- Switch on: / is the landing page, the merge page lives at /merge ----

def test_switch_on_root_is_the_landing_page(landing_on):
    body = _body(landing_on, '/')
    assert '/static/landing.css' in body
    assert 'id="sampleBtn"' not in body
    assert 'Turn a pile of files into one packet, ready to print.' in body
    # The main button and the nav button go to the Packet Builder.
    assert '<a class="btn landing-cta" href="/packet">Make a packet</a>' in body
    assert '<a href="/packet" class="nav-cta">Make a packet</a>' in body


def test_switch_on_merge_path_is_the_merge_page(landing_on):
    body = _body(landing_on, '/merge')
    assert 'id="sampleBtn"' in body and '/static/app.js' in body
    nav = NAV_RE.search(body).group(1)
    assert '<a href="/merge" class="active">Merge</a>' in nav
    assert 'href="/"' not in nav
    assert 'data-merge-home="/merge"' in body
    assert 'href="/merge?walkthrough=start"' in body
    assert _canonical(body) == 'http://localhost/merge'


@pytest.mark.parametrize('path', TOOL_PATHS)
def test_switch_on_every_nav_and_footer_point_merge_at_merge_path(landing_on, path):
    body = _body(landing_on, path)
    nav = NAV_RE.search(body).group(1)
    tools = re.findall(r'<a href="(/[^"]*)"', nav)
    assert '/merge' in tools and '/' not in tools
    assert tools.index('/packet') == tools.index('/merge') + 1
    assert 'data-merge-home="/merge"' in body
    assert 'href="/merge?walkthrough=start"' in _footer(body)


def test_switch_on_sitemap_lists_root_and_merge(landing_on):
    paths = _sitemap_paths(landing_on)
    assert paths[:2] == ['/', '/merge']
    assert len(paths) == len(set(paths))
    for path in paths:
        assert landing_on.get(path).status_code == 200, path


def test_landing_does_not_load_the_merge_scripts(landing_on):
    body = _body(landing_on, '/')
    assert '/static/app.js' not in body
    assert 'data-walkthrough="intro"' not in body
    assert 'data-walkthrough-start' not in body


# ---- Head: through _head.html and utils/seo.py ----

def test_landing_head_comes_from_the_meta_partial(landing_on):
    body = _body(landing_on, '/', base_url='https://docs.example.org')
    title, description = seo.LANDING
    assert _title(body) == title
    assert body.count('<title>') == 1
    assert _meta(body, 'name', 'description') == description
    assert _meta(body, 'property', 'og:title') == title
    assert _meta(body, 'property', 'og:description') == description
    assert _meta(body, 'property', 'og:type') == 'website'
    assert _meta(body, 'property', 'og:site_name') == 'Docist'
    assert _meta(body, 'property', 'og:url') == 'https://docs.example.org/'
    # The default hero is a still: its PNG is the link preview, on the
    # public origin.
    assert _meta(body, 'name', 'twitter:card') == 'summary_large_image'
    assert (_meta(body, 'property', 'og:image')
            == 'https://docs.example.org/static/hero/hero-still-1.png')
    assert _canonical(body) == 'https://docs.example.org/'
    # One set of tags, from the partial, and the shared font preload.
    assert body.count('rel="canonical"') == 1
    assert '/static/fonts/inter/' in body


def test_landing_head_uses_the_public_origin(landing_on, monkeypatch):
    monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example')
    body = _body(landing_on, '/?ref=x', base_url='https://other.example')
    assert _canonical(body) == 'https://docist.example/'
    assert 'curl -X POST https://docist.example/api/v1/merge' in body


def test_landing_title_and_description_are_unique(landing_on):
    title, description = seo.LANDING
    assert len(description) > 50
    others = [entry for entry in seo.PAGES.values() if entry]
    assert title not in [t for t, _ in others]
    assert description not in [d for _, d in others]


# ---- Links ----

def test_landing_internal_links_all_resolve(landing_on, monkeypatch):
    for published in (False, True):
        monkeypatch.setitem(flask_app_module.app.config, 'LEGAL_DRAFT', not published)
        body = _body(landing_on, '/')
        links = set(re.findall(r'href="(/[^"#]*)"', body))
        assert {'/packet', '/merge', '/convert', '/api', '/signup', '/print',
                '/pages', '/security'} <= links
        for link in sorted(links):
            assert landing_on.get(link).status_code < 400, link
        anchors = set(re.findall(r'href="#([^"]+)"', body))
        assert anchors == {'how', 'convert', 'developers', 'pricing'}
        for anchor in anchors:
            assert f'id="{anchor}"' in body


def test_footer_leaves_out_the_legal_pages_while_they_are_drafts(landing_on):
    footer = _footer(_body(landing_on, '/'))
    for label in ('Merge &amp; Convert', 'Packet Builder', 'Convert Files',
                  'API docs', 'Walkthrough'):
        assert label in footer
    body = _body(landing_on, '/')
    for path in ('/privacy', '/terms', '/refunds'):
        assert f'href="{path}"' not in body, path


def test_footer_links_the_legal_pages_once_published(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'LEGAL_DRAFT', False)
    footer = _footer(_body(landing_on, '/'))
    for path in ('/privacy', '/terms', '/refunds'):
        assert f'<a href="{path}">' in footer, path


# ---- Figures come from config and code ----

def test_limits_and_retention_come_from_config(landing_on, monkeypatch):
    config = flask_app_module.app.config
    monkeypatch.setitem(config, 'LIMIT_ANON', 7)
    monkeypatch.setitem(config, 'LIMIT_FREE', 23)
    monkeypatch.setitem(config, 'LIMIT_PAID', 0)
    monkeypatch.setitem(config, 'OUTPUT_MAX_AGE', 3 * 3600)
    monkeypatch.setitem(config, 'STAGING_TTL_MINUTES', 45)
    monkeypatch.setitem(config, 'STAGING_MAX_HOURS', 6)
    body = _body(landing_on, '/')
    assert 'No account needed. 7 free a day.' in body
    assert '<li>7 runs a day</li>' in body
    assert '<li>23 runs a day</li>' in body
    assert 'Results are deleted after 3 hours' in body
    assert 'deleted 45 minutes after you last touch them, and after 6 hours at most' in body
    assert '<h3>Unlimited</h3>' in body


def test_unlimited_tiers_say_so(landing_on, monkeypatch):
    config = flask_app_module.app.config
    monkeypatch.setitem(config, 'LIMIT_ANON', 0)
    monkeypatch.setitem(config, 'LIMIT_PAID', 500)
    body = _body(landing_on, '/')
    assert 'No account needed. No daily limit.' in body
    assert '<h3>Paid</h3>' in body
    assert '<li>500 runs a day</li>' in body


def test_no_hardcoded_figures_in_the_template():
    # Numbers in the copy are template variables, not literals. The only
    # digits left in the template's text are names, not figures: the 2-up
    # layout, the free plans' $0, a phone photo's file name and the API's
    # /api/v1/ prefix.
    src = (ROOT / 'templates' / 'landing.html').read_text(encoding='utf-8')
    src = re.sub(r'\{#.*?#\}', '', src, flags=re.S)
    src = re.sub(r'<[^>]*>', ' ', src)
    src = re.sub(r'\{[{%].*?[}%]\}', ' ', src, flags=re.S)
    for name in ('2-up', '$0', 'IMG_2041', '/api/v1/'):
        src = src.replace(name, '')
    assert not re.findall(r'\d', src)


def test_conversion_counts_fold_aliases():
    matrix = {'.jpg': ['.jpeg', '.png', '.pdf'], '.jpeg': ['.jpg', '.png', '.pdf'],
              '.png': ['.jpg', '.jpeg', '.pdf']}
    # jpg->png, jpg->pdf, png->jpg, png->pdf; .jpeg is .jpg.
    assert landing.conversion_counts(matrix) == (4, 3)


def test_conversion_figures_match_the_registry(landing_on):
    pairs, formats = landing.conversion_counts(transforms.matrix())
    assert pairs > 0 and formats > 0
    body = _body(landing_on, '/')
    assert f'{pairs} conversions between {formats} formats' in body
    assert f'{landing.merge_format_count()} file types' in body


def test_convert_tiles_only_show_supported_pairs(landing_on, monkeypatch):
    real = transforms.get_transform
    monkeypatch.setattr(transforms, 'get_transform',
                        lambda s, d: None if (s, d) == ('.csv', '.json') else real(s, d))
    body = _body(landing_on, '/')
    assert 'CSV → JSON' not in body
    assert 'Word → PDF' in body


def test_api_endpoint_list_comes_from_the_url_map(landing_on):
    body = _body(landing_on, '/')
    rules = {r.rule for r in flask_app_module.app.url_map.iter_rules()
             if r.rule.startswith('/api/v1/')}
    assert len(rules) > 10
    listed = set(re.findall(r'<code>(/api/v1/[^<]+)</code></li>', body))
    assert listed == rules


def test_curl_example_uses_the_sites_own_host(landing_on):
    body = _body(landing_on, '/', base_url='https://docs.example.org')
    assert 'curl -X POST https://docs.example.org/api/v1/merge' in body
    assert 'IMG_2041.HEIC' in body and '.docx' in body


def test_keyless_api_sentence_follows_config(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'API_ANONYMOUS', False)
    assert 'without a key' not in _body(landing_on, '/')
    monkeypatch.setitem(flask_app_module.app.config, 'API_ANONYMOUS', True)
    assert 'without a key, at the guest limit' in _body(landing_on, '/')


# ---- Maker and contact ----

def test_maker_clause_left_out_when_unset(landing_on):
    body = _body(landing_on, '/')
    assert 'made by' not in body.lower()
    assert '[maker' not in body
    contact = body[body.index('class="landing-contact"'):]
    contact = contact[:contact.index('</p>')]
    assert contact.startswith('class="landing-contact">If a file converts badly')


def test_contact_placeholder_is_the_legal_pages_one(landing_on):
    body = _body(landing_on, '/')
    assert body.count(html.escape(PLACEHOLDER)) == 2
    assert 'mailto:' not in body


def test_maker_and_contact_from_config(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'MAKER', 'Sam Example')
    monkeypatch.setitem(flask_app_module.app.config, 'CONTACT_EMAIL', 'help@example.org')
    body = _body(landing_on, '/')
    assert 'Docist is made by Sam Example. If a file converts badly' in body
    assert body.count('href="mailto:help@example.org"') == 2
    assert html.escape(PLACEHOLDER) not in body


def test_maker_is_escaped(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'MAKER', '<script>x</script>')
    body = _body(landing_on, '/')
    assert '<script>x</script>' not in body
    assert '&lt;script&gt;x&lt;/script&gt;' in body


# ---- The paid card follows billing ----

def _paid_card(body):
    start = body.index('id="pricing"')
    cards = body[start:body.index('</section>', start)]
    return cards[cards.rindex('<article'):]


def _billing(monkeypatch, on, price='$4'):
    config = flask_app_module.app.config
    monkeypatch.setitem(config, 'POLAR_SERVER', 'sandbox')
    for key in ('POLAR_ACCESS_TOKEN', 'POLAR_PRODUCT_ID', 'POLAR_WEBHOOK_SECRET'):
        monkeypatch.setitem(config, key, 'sandbox-test-value' if on else '')
    monkeypatch.setitem(config, 'PRICE_MONTHLY', price)
    if on:
        monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example')


def test_paid_card_says_coming_soon_without_billing(landing_on, monkeypatch):
    _billing(monkeypatch, on=False)
    card = _paid_card(_body(landing_on, '/'))
    assert 'Coming soon' in card
    assert '$' not in card and '/pricing' not in card
    assert 'a month' not in card


def test_paid_card_is_off_without_a_public_origin(landing_on, monkeypatch):
    # Billing needs DOCIST_BASE_URL as well as the Polar settings.
    _billing(monkeypatch, on=True)
    monkeypatch.delenv('DOCIST_BASE_URL')
    assert 'Coming soon' in _paid_card(_body(landing_on, '/'))


def test_paid_card_shows_the_pricing_price_with_billing(landing_on, monkeypatch):
    _billing(monkeypatch, on=True, price='$4')
    card = _paid_card(_body(landing_on, '/'))
    assert 'Coming soon' not in card
    assert '$4<small class="landing-per"> a month</small>' in card
    for line in ('Larger uploads', 'Cancel anytime'):
        assert line in card
    assert '<a class="landing-btn-quiet" href="/pricing">See pricing</a>' in card
    monkeypatch.setitem(flask_app_module.app.config, 'PRICE_MONTHLY', '€5')
    assert '€5<small' in _paid_card(_body(landing_on, '/'))


# ---- Flashed messages ----

def test_landing_shows_flashed_messages_above_the_hero(landing_on):
    with landing_on.session_transaction() as session:
        session['_flashes'] = [('ok', 'Your account and its data have been deleted.')]
    body = _body(landing_on, '/')
    flash = body.index('Your account and its data have been deleted.')
    assert body.index('class="landing-flash"') < flash < body.index('class="landing-hero"')
    assert '<p class="flash" role="status">' in body


def test_landing_shows_error_flashes_as_errors(landing_on):
    with landing_on.session_transaction() as session:
        session['_flashes'] = [('error', 'Something went wrong.')]
    assert '<p class="login-error" role="status">Something went wrong.</p>' in _body(landing_on, '/')


# ---- The claims ----

def test_both_claims_stay(landing_on):
    body = _body(landing_on, '/')
    assert 'Files are processed on servers in the US.' in body
    assert 'No ads, no trackers, nothing sold.' in body


def test_us_claim_is_tied_to_the_region_in_the_deployment_notes():
    text = (ROOT / 'DEPLOYMENT.md').read_text(encoding='utf-8')
    assert 'Files are processed on servers in the US' in text
