"""A Docist page asks only Docist for anything it loads.

The site says "no ads, no trackers"; this keeps it true. A visitor's browser
must fetch every font, stylesheet, script, image and icon from the site
itself, and no page may hint a connection to another host (preconnect,
dns-prefetch). The tests render every page the page tests cover, and also
read every template and every CSS and JS file under static/ as text, so a
new template or asset that names another host fails here even before any
test renders it.

Allowed, by name:

- An ordinary link the visitor clicks (``<a href="https://...">``): it
  loads nothing until it is followed.
- XML namespace names (``http://www.w3.org/2000/svg`` and the like) in
  inline SVG, CSS data: URIs and createElementNS calls. They are
  identifiers, never fetched.
"""
import json
import os
import re
from urllib.parse import urlencode

import pytest

import app as flask_app_module
from models import EmailToken, User, db

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TEMPLATES = os.path.join(PROJECT_ROOT, "templates")
STATIC = os.path.join(PROJECT_ROOT, "static")

# Hosts the test client answers as: the site itself.
SITE_HOSTS = {"localhost", "localhost:80"}

# Namespace names, never fetched (see the module docstring).
NAMESPACE_PREFIXES = ("http://www.w3.org/",)

# Pages that answer a plain GET for a guest; the message page is reached
# through a dead reset link, and the landing hero preview, which shows every
# hero option, answers because the tests run in testing mode. With /reset and /verify on live links and
# /account signed in (_rendered_pages), every page template renders. A new
# page template fails test_every_page_template_renders until its path is
# added.
GUEST_PAGES = ("/", "/packet", "/convert", "/pages", "/print", "/export",
               "/security", "/api", "/login", "/signup", "/forgot",
               "/reset/not-a-token", "/privacy", "/terms", "/refunds", "/pricing",
               "/landing/hero-preview")

# Pages a template already in GUEST_PAGES also renders, with more in them: a
# common-conversion page is convert.html with its own words, meta tags and
# preset, and /merge is the merge page again. They are rendered and checked
# too, but add no template to the count.
SHARED_TEMPLATE_PAGES = ("/convert/heic-to-jpg", "/merge")

# The landing page, rendered at / with DOCIST_LANDING on and a maker and
# contact address set, and kept under this key.
LANDING_KEY = "/ (landing page)"

# An absolute or protocol-relative URL: scheme://host or //host.
URL_RE = re.compile(r"(?:\b[a-zA-Z][a-zA-Z0-9+.-]*:)?//([A-Za-z0-9.-]+(?::\d+)?)[^\s\"'<>)]*")
# Any <a ...> start tag: its href is a link, not a load.
A_TAG_RE = re.compile(r"<a\b[^>]*>", re.I | re.S)
# In CSS and JS, // also starts a comment, so a protocol-relative URL counts
# there only inside url(...) or as a quoted string that opens with //host.tld
# (s.src = '//cdn.example.com/x.js'); full URLs with a scheme always count.
ASSET_URL_RE = re.compile(
    r"\b(?:https?|ftp|wss?):(//[^\s\"'<>)`]+)"
    r"|url\(\s*[\"']?(//[^\s\"')]+)"
    r"|[\"'`](//[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z][^\s\"'`]*)", re.I)


def _strip_links(html):
    return A_TAG_RE.sub("<a>", html)


def _foreign_urls_in_html(html):
    """Every URL in ``html`` outside an <a> tag whose host isn't the site."""
    found = []
    for m in URL_RE.finditer(_strip_links(html)):
        url, host = m.group(0), m.group(1).lower()
        if url.startswith(NAMESPACE_PREFIXES):
            continue
        if not url.startswith(("http:", "https:", "//")) and "://" not in url:
            continue
        if url.startswith("//") and not _looks_like_host(host):
            continue
        if host in SITE_HOSTS:
            continue
        found.append(url)
    return found


def _looks_like_host(host):
    return "." in host or host.startswith("localhost")


def _foreign_urls_in_asset(text):
    found = []
    for m in ASSET_URL_RE.finditer(text):
        url = m.group(0)
        if url.startswith(NAMESPACE_PREFIXES):
            continue
        found.append(url)
    return found


@pytest.fixture
def sign_in(client, make_user, login):
    """Make a verified user, and live reset and verify tokens for a second,
    unverified one. Returns a function that signs the client in and gives
    the two tokens, so /account and the reset and verify pages render once
    the guest pages are done."""
    user = make_user("guard@x.io")
    pending = make_user("pending@x.io", verified=False)
    with flask_app_module.app.app_context():
        reset = EmailToken.issue(db.session.get(User, pending.id), "reset")
        verify = EmailToken.issue(db.session.get(User, pending.id), "verify")
        db.session.commit()

    def _sign_in():
        login(client, user)
        return reset, verify
    return _sign_in


def _rendered_pages(client, sign_in):
    pages = {}
    for path in GUEST_PAGES + SHARED_TEMPLATE_PAGES:
        response = client.get(path)
        assert response.status_code < 500, path
        pages[path] = response.get_data(as_text=True)
    config = flask_app_module.app.config
    saved = {key: config.get(key) for key in ("LANDING_PAGE", "MAKER", "CONTACT_EMAIL")}
    config.update(LANDING_PAGE=True, MAKER="Sam Example", CONTACT_EMAIL="help@example.org")
    try:
        response = client.get("/")
        assert response.status_code == 200
        pages[LANDING_KEY] = response.get_data(as_text=True)
    finally:
        config.update(saved)
    reset_token, verify_token = sign_in()
    for path in ("/account", f"/reset/{reset_token}", f"/verify/{verify_token}"):
        response = client.get(path)
        assert response.status_code == 200, path
        pages[path] = response.get_data(as_text=True)
    pages[CONSENT_KEY] = _consent_page(client)
    pages[FILES_KEY] = _files_page(client)
    pages[CONNECT_KEY] = _connect_page(client)
    return pages


# The remote connector's consent page, for a signed-in account, with the
# connector switched on and an app registered.
CONSENT_KEY = "/oauth/authorize (consent page)"


def _consent_page(client):
    config = flask_app_module.app.config
    saved = {key: config.get(key) for key in ("MCP_REMOTE", "OAUTH_ISSUER")}
    config.update(MCP_REMOTE=True, OAUTH_ISSUER="https://docist.example")
    try:
        registered = client.post("/oauth/register", content_type="application/json",
                                  data=json.dumps({"redirect_uris": ["com.example.app:/cb"]}))
        query = urlencode({"response_type": "code", "client_id": registered.get_json()["client_id"],
                           "redirect_uri": "com.example.app:/cb", "code_challenge": "c" * 43,
                           "code_challenge_method": "S256"})
        response = client.get("/oauth/authorize?" + query)
        assert response.status_code == 200
        return response.get_data(as_text=True)
    finally:
        config.update(saved)


# The remote connector's /files page, for the same signed-in account, with
# the connector switched on.
FILES_KEY = "/files (the connector's file store)"


def _files_page(client):
    config = flask_app_module.app.config
    saved = {key: config.get(key) for key in ("MCP_REMOTE", "OAUTH_ISSUER")}
    config.update(MCP_REMOTE=True, OAUTH_ISSUER="https://docist.example")
    try:
        response = client.get("/files")
        assert response.status_code == 200
        assert "Your files</h1>" in response.get_data(as_text=True)
        return response.get_data(as_text=True)
    finally:
        config.update(saved)


# The remote connector's setup page, with the connector switched on. It
# prints the connector's address as text, so the issuer is the site itself,
# as it is on a real instance.
CONNECT_KEY = "/connect (the connector's setup page)"


def _connect_page(client):
    config = flask_app_module.app.config
    saved = {key: config.get(key) for key in ("MCP_REMOTE", "OAUTH_ISSUER", "MCP_RESOURCE")}
    config.update(MCP_REMOTE=True, OAUTH_ISSUER="http://localhost", MCP_RESOURCE=None)
    try:
        response = client.get("/connect")
        assert response.status_code == 200
        return response.get_data(as_text=True)
    finally:
        config.update(saved)


def _page_templates():
    return sorted(n for n in os.listdir(TEMPLATES)
                  if n.endswith(".html") and not n.startswith("_"))


def test_every_page_template_renders(client, sign_in):
    """The rendered list keeps up with the templates: one page per page
    template, so a page added without a path here fails."""
    pages = _rendered_pages(client, sign_in)
    assert len(pages) == len(_page_templates()) + len(SHARED_TEMPLATE_PAGES)
    assert all(pages[path].count("<title>") == 1 for path in SHARED_TEMPLATE_PAGES)
    assert 'href="/static/landing.css"' in pages[LANDING_KEY]
    # The preview draws the stills and the clip, so their markup is checked.
    preview = pages["/landing/hero-preview"]
    assert "<video" in preview and "<picture>" in preview
    resets = [html for path, html in pages.items() if path.startswith("/reset/")]
    assert sum("Choose a new password</h1>" in html for html in resets) == 1
    assert "Link expired</h1>" in pages["/reset/not-a-token"]


def test_rendered_pages_load_nothing_from_another_host(client, sign_in):
    pages = _rendered_pages(client, sign_in)
    # The pages really rendered: each one loads the site's stylesheet.
    for path, html in pages.items():
        assert 'href="/static/style.css"' in html, path
    offenders = {path: _foreign_urls_in_html(html) for path, html in pages.items()}
    assert {p: u for p, u in offenders.items() if u} == {}


def test_no_template_names_another_host():
    """Covers templates no test renders, and partials on their own."""
    offenders = {}
    for name in sorted(os.listdir(TEMPLATES)):
        if not name.endswith(".html"):
            continue
        with open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
            urls = _foreign_urls_in_html(fh.read())
        if urls:
            offenders[name] = urls
    assert offenders == {}


def _static_assets():
    for root, _dirs, files in os.walk(STATIC):
        for name in files:
            if name.endswith((".css", ".js")):
                yield os.path.join(root, name)


def test_no_static_css_or_js_names_another_host():
    assets = list(_static_assets())
    assert any(p.endswith("style.css") for p in assets)
    offenders = {}
    for path in assets:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        urls = _foreign_urls_in_asset(text)
        # CSS may also pull a file in with @import; only a local one is fine.
        urls += [m for m in re.findall(r"@import\s+[^;]+;", text)
                 if re.search(r"//|https?:", m)]
        if urls:
            offenders[os.path.relpath(path, PROJECT_ROOT)] = urls
    assert offenders == {}


def test_fonts_and_their_licences_are_served(client):
    """The @font-face rules point at files the site serves itself."""
    with open(os.path.join(STATIC, "style.css"), encoding="utf-8") as fh:
        css = fh.read()
    sources = re.findall(r'src:\s*url\("([^"]+)"\)\s*format\("woff2"\)', css)
    assert sources, "no @font-face src in style.css"
    for src in sources:
        assert src.startswith("fonts/") and src.endswith(".woff2"), src
        response = client.get("/static/" + src)
        assert response.status_code == 200, src
        assert response.data[:4] == b"wOF2", src
    for family in ("inter", "jetbrains-mono"):
        assert os.path.isfile(os.path.join(STATIC, "fonts", family, "OFL.txt"))
    assert "font-display: swap" in css


def test_the_preloaded_font_is_one_the_css_uses(client):
    html = client.get("/").get_data(as_text=True)
    preloads = re.findall(r'<link rel="preload" href="/static/([^"]+)" as="font"[^>]*>', html)
    assert preloads == ["fonts/inter/inter-latin-wght-normal.woff2"]
    tag = re.search(r'<link rel="preload"[^>]*as="font"[^>]*>', html).group(0)
    assert "crossorigin" in tag and 'type="font/woff2"' in tag
    with open(os.path.join(STATIC, "style.css"), encoding="utf-8") as fh:
        assert preloads[0] in fh.read()


@pytest.mark.parametrize("snippet, expected", [
    ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter">', 1),
    ('<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>', 1),
    ('<link rel="dns-prefetch" href="//cdn.example.com">', 1),
    ('<script src="https://cdn.example.com/x.js"></script>', 1),
    ('<img src="//img.example.com/a.png">', 1),
    ('<script>fetch("https://api.example.com/t")</script>', 1),
    ('<a href="https://github.com/x/y">Source</a>', 0),
    ('<svg xmlns="http://www.w3.org/2000/svg"></svg>', 0),
    ('<link rel="stylesheet" href="/static/style.css">', 0),
    ('<a href="http://localhost/api">API</a> <img src="http://localhost/static/logo.svg">', 0),
])
def test_the_html_check_catches_what_it_should(snippet, expected):
    assert len(_foreign_urls_in_html(snippet)) == expected


@pytest.mark.parametrize("snippet, expected", [
    ("@font-face { src: url(https://fonts.gstatic.com/s/inter.woff2); }", 1),
    ("body { background: url(//cdn.example.com/bg.png); }", 1),
    ('fetch("https://api.example.com/t")', 1),
    ("// a comment, not a URL", 0),
    ("s.src = '//cdn.example.com/x.js';", 1),
    ('const u = `//api.example.com/t`;', 1),
    ("x = 1; // see cdn.example.com for the docs", 0),
    ('const re = "//"; // two slashes, no host', 0),
    ('src: url("fonts/inter/inter-latin-wght-normal.woff2")', 0),
    ("url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg'%3E\")", 0),
])
def test_the_asset_check_catches_what_it_should(snippet, expected):
    assert len(_foreign_urls_in_asset(snippet)) == expected
