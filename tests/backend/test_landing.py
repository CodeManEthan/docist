"""The landing page at / behind DOCIST_LANDING, and the merge page at /merge.

Unset, / is the merge page exactly as before and /merge serves it too. Set,
/ is the landing page and the merge page moves to /merge: the nav, the
footer's walkthrough link and the walkthrough (data-merge-home) follow it.
Every figure on the landing page comes from config or the registries, so
the tests change the config and look for the new figures.
"""
import re

import pytest

import app as flask_app_module
import transforms
from routes import landing

NAV_RE = re.compile(r'<nav class="tool-nav"[^>]*>(.*?)</nav>', re.S)


@pytest.fixture
def landing_on(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_PAGE', True)
    return client


def _body(client, path):
    response = client.get(path)
    assert response.status_code == 200, path
    return response.get_data(as_text=True)


def _strip_tokens(body):
    # The CSRF token differs per session.
    body = re.sub(r'name="csrf-token" content="[^"]+"', 'name="csrf-token"', body)
    return re.sub(r'name="csrf_token" value="[^"]+"', 'name="csrf_token"', body)


# ---- Flag off: / is unchanged and /merge serves the same page ----

def test_flag_defaults_off():
    # app.py reads DOCIST_LANDING once; the test environment leaves it unset.
    assert flask_app_module.app.config['LANDING_PAGE'] is False


def test_flag_off_root_is_the_merge_page(client):
    body = _body(client, '/')
    assert '<title>Docist — Merge &amp; Convert</title>' in body
    assert 'id="sampleBtn"' in body and '/static/app.js' in body
    assert 'landing.css' not in body
    nav = NAV_RE.search(body).group(1)
    assert '<a href="/" class="active">Merge</a>' in nav
    assert 'data-merge-home' not in body
    assert 'href="/?walkthrough=start"' in body


def test_flag_off_merge_path_serves_the_same_page(client):
    assert _strip_tokens(_body(client, '/merge')) == _strip_tokens(_body(client, '/'))


def test_merge_path_is_the_merge_endpoint(client):
    # The upload-limit meta tag is keyed on the endpoint name, so /merge must
    # resolve to merge.index like / does.
    with flask_app_module.app.test_request_context('/merge'):
        from flask import request
        assert request.url_rule.endpoint == 'merge.index'
    assert '<meta name="docist-upload-limit"' in _body(client, '/merge')


# ---- Flag on: / is the landing page, the merge page lives at /merge ----

def test_flag_on_root_is_the_landing_page(landing_on):
    body = _body(landing_on, '/')
    assert '/static/landing.css' in body
    assert 'id="sampleBtn"' not in body
    assert 'Turn a pile of files into one packet, ready to print.' in body
    # The main button goes to the Packet Builder.
    assert '<a class="btn landing-cta" href="/packet">Make a packet</a>' in body


def test_flag_on_merge_path_is_the_merge_page(landing_on):
    body = _body(landing_on, '/merge')
    assert 'id="sampleBtn"' in body and '/static/app.js' in body
    nav = NAV_RE.search(body).group(1)
    assert '<a href="/merge" class="active">Merge</a>' in nav
    assert 'href="/"' not in nav
    assert 'data-merge-home="/merge"' in body
    assert 'href="/merge?walkthrough=start"' in body


@pytest.mark.parametrize('path', ['/packet', '/convert', '/pages', '/print',
                                  '/export', '/security', '/api', '/login'])
def test_flag_on_tool_navs_point_merge_at_merge_path(landing_on, path):
    body = _body(landing_on, path)
    nav = NAV_RE.search(body).group(1)
    tools = re.findall(r'<a href="(/[^"]*)"', nav)
    assert '/merge' in tools and '/' not in tools
    assert tools.index('/packet') == tools.index('/merge') + 1
    assert 'href="/merge?walkthrough=start"' in body


def test_landing_head_has_title_description_and_open_graph(landing_on):
    body = _body(landing_on, '/')
    assert re.search(r'<title>[^<]*Docist[^<]*</title>', body)
    for tag in ('name="description"', 'property="og:title"', 'property="og:description"',
                'property="og:type"', 'property="og:url"', 'property="og:site_name"'):
        assert re.search(r'<meta %s content="[^"]+">' % re.escape(tag), body), tag
    assert '<meta property="og:url" content="http://localhost/">' in body


def test_landing_internal_links_all_resolve(landing_on):
    body = _body(landing_on, '/')
    links = set(re.findall(r'href="(/[^"#]*)"', body))
    assert {'/packet', '/merge', '/convert', '/api', '/signup', '/print',
            '/pages', '/security'} <= links
    for link in sorted(links):
        response = landing_on.get(link)
        assert response.status_code in (200, 302), link
    anchors = set(re.findall(r'href="#([^"]+)"', body))
    assert anchors == {'how', 'convert', 'developers', 'pricing'}
    for anchor in anchors:
        assert f'id="{anchor}"' in body


def test_landing_does_not_load_the_merge_scripts(landing_on):
    body = _body(landing_on, '/')
    assert '/static/app.js' not in body
    assert 'data-walkthrough="intro"' not in body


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
    assert 'Coming soon' in body
    # No price on the paid card.
    paid = body[body.index('<h3>Unlimited</h3>'):]
    paid = paid[:paid.index('</article>')]
    assert '$' not in paid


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
    with open('templates/landing.html', encoding='utf-8') as fh:
        src = fh.read()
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
    body = landing_on.get('/', base_url='https://docs.example.org').get_data(as_text=True)
    assert 'curl -X POST https://docs.example.org/api/v1/merge' in body
    assert '-F &#34;page_numbers=true&#34;' in body or '-F "page_numbers=true"' in body
    assert 'IMG_2041.HEIC' in body and '.docx' in body


def test_keyless_api_sentence_follows_config(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'API_ANONYMOUS', False)
    assert 'without a key' not in _body(landing_on, '/')
    monkeypatch.setitem(flask_app_module.app.config, 'API_ANONYMOUS', True)
    assert 'without a key, at the guest limit' in _body(landing_on, '/')


# ---- Maker and contact ----

def test_maker_and_contact_placeholders_when_unset(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'MAKER', '')
    monkeypatch.setitem(flask_app_module.app.config, 'CONTACT_EMAIL', '')
    body = _body(landing_on, '/')
    assert '<span class="landing-blank">[maker name]</span>' in body
    assert body.count('<span class="landing-blank">[contact address]</span>') == 2
    assert 'mailto:' not in body


def test_maker_and_contact_from_config(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'MAKER', 'Sam Example')
    monkeypatch.setitem(flask_app_module.app.config, 'CONTACT_EMAIL', 'help@example.org')
    body = _body(landing_on, '/')
    assert 'Docist is made by Sam Example.' in body
    assert body.count('<a href="mailto:help@example.org">help@example.org</a>') == 2
    assert 'landing-blank' not in body


def test_maker_is_escaped(landing_on, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'MAKER', '<script>x</script>')
    body = _body(landing_on, '/')
    assert '<script>x</script>' not in body
    assert '&lt;script&gt;x&lt;/script&gt;' in body


def test_landing_footer_links_the_legal_pages(landing_on):
    body = _body(landing_on, '/')
    footer = body[body.index('<footer'):body.index('</footer>')]
    for path in ('/privacy', '/terms', '/refunds'):
        assert f'<a href="{path}">' in footer, path
        assert landing_on.get(path).status_code == 200, path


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


def test_paid_card_says_coming_soon_without_billing(landing_on, monkeypatch):
    _billing(monkeypatch, on=False)
    card = _paid_card(_body(landing_on, '/'))
    assert 'Coming soon' in card
    assert '$' not in card and '/pricing' not in card


def test_paid_card_shows_the_pricing_price_with_billing(landing_on, monkeypatch):
    _billing(monkeypatch, on=True, price='$4')
    card = _paid_card(_body(landing_on, '/'))
    assert 'Coming soon' not in card
    assert '$4<small class="landing-per"> a month</small>' in card
    assert '<a class="landing-btn-quiet" href="/pricing">' in card
    # The same setting /pricing reads.
    pricing = _body(landing_on, '/pricing')
    assert '$4 <small>a month</small>' in pricing
    monkeypatch.setitem(flask_app_module.app.config, 'PRICE_MONTHLY', '€5')
    assert '€5<small' in _paid_card(_body(landing_on, '/'))
