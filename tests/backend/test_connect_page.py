"""The connector's setup page, /connect, and the footer's link to it.

The page and the link exist only while the connector is on; the page gives
the connector's address, steps for every assistant (every coding agent Moxi
supports among them), the tools the endpoint lists, how files reach it, and
where the privacy page, terms and contact address are. No step clones a
repository, installs a package or carries a key.
"""
import dataclasses
import re
import xml.etree.ElementTree as ET

import pytest

import app as flask_app_module
from mcp_remote import tools as connector_tools
from routes import connect

app = flask_app_module.app

# The coding agents Moxi supports, by the row keys the page uses.
MOXI_HARNESSES = {'claude-code', 'codex', 'opencode', 'grok', 'muse', 'antigravity'}
SITEMAP_NS = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
# What no step may ask for: a checkout, a package, or a key or header.
FORBIDDEN_IN_STEPS = re.compile(
    r'git clone|clone|uvx|pipx|pip install|npx|npm|docist-mcp|github\.com/CodeManEthan'
    r'|--env|\s-e\s|--header|\s-H\s|bearer|authorization|api[ _-]?key|DOCIST_', re.I)


@pytest.fixture
def config(monkeypatch):
    def _set(**values):
        for key, value in values.items():
            monkeypatch.setitem(app.config, key, value)
    return _set


@pytest.fixture
def connector(client, config):
    """The test client with the connector on, its endpoint on the site."""
    config(MCP_REMOTE=True, OAUTH_ISSUER='https://docist.example', MCP_RESOURCE=None)
    return client


def _page(client):
    response = client.get('/connect')
    assert response.status_code == 200
    return response.get_data(as_text=True)


def _footer(body):
    return re.search(r'<footer class="site-footer[^"]*">(.*?)</footer>', body, re.S).group(1)


def _sitemap_paths(client):
    root = ET.fromstring(client.get('/sitemap.xml').data)
    return [re.sub(r'^https?://[^/]+', '', loc.text)
            for loc in root.findall('sm:url/sm:loc', SITEMAP_NS)]


# ---- Off: no page, no link ----

@pytest.mark.parametrize('path', ['/connect', '/connect/'])
def test_connect_is_the_ordinary_404_while_the_connector_is_off(client, path):
    response = client.get(path)
    assert response.status_code == 404
    assert 'X-Frame-Options' not in response.headers


def test_no_footer_link_while_the_connector_is_off(client, config):
    assert '/connect' not in _footer(client.get('/').get_data(as_text=True))
    config(LANDING_PAGE=True)
    assert '/connect' not in client.get('/').get_data(as_text=True)


def test_sitemap_leaves_connect_out_while_the_connector_is_off(client):
    assert '/connect' not in _sitemap_paths(client)


# ---- On: the page ----

def test_page_answers_unframed_while_the_connector_is_on(connector):
    response = connector.get('/connect')
    assert response.status_code == 200
    assert response.headers['X-Frame-Options'] == 'DENY'
    assert "frame-ancestors 'none'" in response.headers['Content-Security-Policy']


def test_page_gives_the_endpoint_address(connector, config):
    assert 'data-connector-url>https://docist.example/mcp</code>' in _page(connector)
    # On a host of its own, the page (on the site's host) names that address.
    config(OAUTH_ISSUER='http://localhost', MCP_RESOURCE='https://mcp.docist.example/mcp')
    body = _page(connector)
    assert 'data-connector-url>https://mcp.docist.example/mcp</code>' in body
    assert 'claude mcp add --transport http --scope user docist https://mcp.docist.example/mcp' in body


def test_page_lists_every_tool_the_endpoint_lists(connector):
    body = _page(connector)
    names = [tool['name'] for tool in connector_tools.definitions()]
    assert names
    for name in names:
        assert f'data-tool="{name}"' in body, name
    assert len(re.findall(r'data-tool="', body)) == len(names)


def test_every_harness_has_a_row_with_its_steps(connector):
    body = _page(connector)
    keys = [h.key for h in connect.HARNESSES]
    assert len(keys) == len(set(keys))
    assert MOXI_HARNESSES <= set(keys)
    assert {'claude', 'chatgpt'} <= set(keys)
    for key in keys:
        assert f'data-harness="{key}"' in body, key


def test_every_row_says_how_and_when_it_was_checked(connector):
    body = _page(connector)
    for h in connect.HARNESSES:
        assert h.check in (connect.TESTED, connect.DOCS, connect.UNVERIFIED), h.key
        assert re.fullmatch(r'\d{4}-\d{2}-\d{2}', h.checked_on), h.key
        assert h.how.strip(), h.key
        assert f'data-harness="{h.key}" data-check="{h.check}"' in body, h.key
    assert body.count('>Unverified</span>') == sum(
        h.check == connect.UNVERIFIED for h in connect.HARNESSES)


def test_every_row_adds_the_connector_by_its_address(connector):
    url = 'https://docist.example/mcp'
    for row in connect.harness_rows(url):
        assert any(url in step.text or url in step.command for step in row['steps']), \
            row['harness'].key



def test_claude_steps_cover_both_kinds_of_account():
    # Connect is the Team/Enterprise member's step; an account of one's own
    # ends at Add and switches the connector on from a chat's + menu.
    claude = next(h for h in connect.HARNESSES if h.key == 'claude')
    text = ' '.join(step.text for step in claude.steps)
    assert 'Organization settings' in text
    assert 'On Free, Pro and Max: in a chat, click +' in text
    assert 'each member' in text and 'click Connect' in text
    assert not any(step.text.startswith('Click Connect') for step in claude.steps)

def test_an_unverified_row_gives_only_the_address():
    url = 'https://docist.example/mcp'
    unverified = [row for row in connect.harness_rows(url)
                  if row['harness'].check == connect.UNVERIFIED]
    assert unverified
    for row in unverified:
        assert [step.command for step in row['steps'] if step.command] == [url], \
            row['harness'].key


def test_no_step_clones_installs_or_carries_a_key():
    for row in connect.harness_rows('https://docist.example/mcp'):
        for step in row['steps']:
            for text in (step.text, step.command):
                assert not FORBIDDEN_IN_STEPS.search(text), (row['harness'].key, text)


def test_a_live_listing_is_offered_first(connector, monkeypatch):
    listed = tuple(dataclasses.replace(h, listed=True) if h.key == 'claude' else h
                   for h in connect.HARNESSES)
    monkeypatch.setattr(connect, 'HARNESSES', listed)
    body = _page(connector)
    assert "Find Docist in Claude&#39;s Connectors Directory" in body
    assert body.count('Find Docist in ') == 1


def test_page_explains_files_and_their_lifetime(connector, config):
    config(OUTPUT_MAX_AGE=3 * 3600)
    body = _page(connector)
    assert '<a href="/files">' in body
    assert '<span data-retention="files">3 hours</span>' in body
    assert 'docist_list_files' in body


def test_legal_links_only_once_published_and_contact_always(connector, config):
    config(CONTACT_EMAIL='support@docist.example', LEGAL_DRAFT=True)
    body = _page(connector)
    assert 'href="/privacy"' not in body and 'href="/terms"' not in body
    assert 'mailto:support@docist.example' in body
    config(LEGAL_DRAFT=False)
    body = _page(connector)
    assert 'href="/privacy"' in body and 'href="/terms"' in body


# ---- On: the link and the sitemap ----

def test_footer_links_the_page_while_the_connector_is_on(connector, config):
    for path in ('/', '/api', '/connect'):
        footer = _footer(connector.get(path).get_data(as_text=True))
        assert footer.endswith(' · <a href="/connect">Use with AI assistants</a>'), path
    config(LANDING_PAGE=True)
    assert '<a href="/connect">Use with AI assistants</a>' in _footer(
        connector.get('/').get_data(as_text=True))


def test_sitemap_lists_connect_while_the_connector_is_on(connector):
    assert '/connect' in _sitemap_paths(connector)
