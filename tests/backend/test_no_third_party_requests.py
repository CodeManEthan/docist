"""A Docist page asks only Docist for anything it loads.

The site says "no ads, no trackers"; this keeps it true. A visitor's browser
must fetch every font, stylesheet, script, image and icon from the site
itself, and no page may hint a connection to another host (preconnect,
dns-prefetch). The tests render every page the page tests cover, plus the
landing page (each hero option), pricing, the legal pages, every
common-conversion page and the account page's billing and delete sections,
with the launch switches both off and on, and also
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
import os
import re

import pytest

import app as flask_app_module
from models import BillingSubscription, EmailToken, User, db, utcnow
from routes.landing import HERO_OPTIONS
from utils.convert_pages import pair_pages

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TEMPLATES = os.path.join(PROJECT_ROOT, "templates")
STATIC = os.path.join(PROJECT_ROOT, "static")

# Hosts the test client answers as: the site itself.
SITE_HOSTS = {"localhost", "localhost:80"}

# Namespace names, never fetched (see the module docstring).
NAMESPACE_PREFIXES = ("http://www.w3.org/",)

# Pages that answer a plain GET for a guest; the message page is reached
# through a dead reset link. The same list the page tests use.
GUEST_PAGES = ("/", "/packet", "/convert", "/pages", "/print", "/export",
               "/security", "/api", "/login", "/signup", "/forgot",
               "/reset/not-a-token")
# Pages the launch branches added, also rendered for a guest: the merge page
# at /merge, pricing, the legal pages and every common-conversion page.
LAUNCH_PAGES = ("/merge", "/pricing", "/privacy", "/terms", "/refunds") + tuple(
    f"/convert/{page['slug']}" for page in pair_pages())

# An absolute or protocol-relative URL: scheme://host or //host.
URL_RE = re.compile(r"(?:\b[a-zA-Z][a-zA-Z0-9+.-]*:)?//([A-Za-z0-9.-]+(?::\d+)?)[^\s\"'<>)]*")
# Any <a ...> start tag: its href is a link, not a load.
A_TAG_RE = re.compile(r"<a\b[^>]*>", re.I | re.S)
# In CSS and JS, // also starts a comment, so only full URLs and url(//...)
# count there.
ASSET_URL_RE = re.compile(r"\b(?:https?|ftp|wss?):(//[^\s\"'<>)`]+)|url\(\s*[\"']?(//[^\s\"')]+)", re.I)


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
    """Make a verified user and a live verify token for a second, unverified
    one. Returns a function that signs the client in and gives the token, so
    /account and the verify page render once the guest pages are done."""
    user = make_user("guard@x.io")
    pending = make_user("pending@x.io", verified=False)
    with flask_app_module.app.app_context():
        token = EmailToken.issue(db.session.get(User, pending.id), "verify")
        db.session.commit()

    def _sign_in():
        login(client, user)
        return token
    return _sign_in


@pytest.fixture
def launch_config(monkeypatch):
    """Every launch switch on: the landing page at /, billing configured with
    fake sandbox values, the legal pages published with a date, and a maker
    and contact address set, so each optional block of every page renders."""
    config = flask_app_module.app.config
    for key, value in {"POLAR_SERVER": "sandbox", "POLAR_ACCESS_TOKEN": "polar_oat_fake",
                       "POLAR_PRODUCT_ID": "prod-fake", "POLAR_WEBHOOK_SECRET": "whsec_fake",
                       "PRICE_MONTHLY": "$4", "MAKER": "Sam Example",
                       "CONTACT_EMAIL": "help@example.org"}.items():
        monkeypatch.setitem(config, key, value)
    # Saved here so the switches the test flips are put back afterwards.
    for key in ("LANDING_PAGE", "LANDING_HERO", "LEGAL_DRAFT", "LEGAL_EFFECTIVE_DATE"):
        monkeypatch.setitem(config, key, config.get(key))
    return config


def _get(client, path, pages, key=None, status=200):
    response = client.get(path)
    assert response.status_code == status, path
    pages[key or path] = response.get_data(as_text=True)


def _rendered_pages(client, sign_in, config):
    pages = {}
    # Today's site: every switch at its default.
    for path in GUEST_PAGES + LAUNCH_PAGES:
        response = client.get(path)
        assert response.status_code < 500, path
        pages[path] = response.get_data(as_text=True)
    # The launch: landing on (every hero option), billing on, legal published.
    config["LANDING_PAGE"] = True
    for option in HERO_OPTIONS:
        config["LANDING_HERO"] = option
        _get(client, "/", pages, f"/ (landing, hero {option})")
    for path in ("/merge", "/pricing", "/terms", "/refunds", "/privacy"):
        _get(client, path, pages, f"{path} (launch)")
    _get(client, "/landing/hero-preview", pages)
    config["LEGAL_DRAFT"] = False
    config["LEGAL_EFFECTIVE_DATE"] = "1 January 2027"
    for path in ("/terms", "/refunds"):
        _get(client, path, pages, f"{path} (published)")
    verify_token = sign_in()
    for path in ("/account", f"/verify/{verify_token}"):
        _get(client, path, pages)
    _get(client, "/pricing", pages, "/pricing (signed in)")
    _get(client, "/account?checkout_id=fake", pages, "/account (checkout returning)")
    # The account page's billing and delete sections, with a live subscription.
    with flask_app_module.app.app_context():
        user = db.session.execute(db.select(User).filter_by(email="guard@x.io")).scalar_one()
        user.plan = "monthly"
        db.session.add(BillingSubscription(user_id=user.id, polar_subscription_id="sub-fake",
                                           status="active", current_period_end=utcnow()))
        db.session.commit()
    _get(client, "/account", pages, "/account (subscribed)")
    _get(client, "/pricing", pages, "/pricing (subscribed)")
    return pages


def test_rendered_pages_load_nothing_from_another_host(client, sign_in, launch_config):
    pages = _rendered_pages(client, sign_in, launch_config)
    # The pages really rendered: each one loads the site's stylesheet and the
    # self-hosted fonts.
    for path, html in pages.items():
        assert 'href="/static/style.css"' in html, path
        assert "/static/fonts/inter/inter-latin-wght-normal.woff2" in html, path
    # The variants really differ: the landing page, billing and the delete
    # section were all on screen.
    assert "landing.css" in pages["/ (landing, hero still-1)"]
    assert "/static/hero/hero-clip" in pages["/ (landing, hero clip)"]
    assert 'href="/pricing"' in pages["/ (landing, hero none)"]
    assert "Manage billing" in pages["/account (subscribed)"]
    assert 'id="delete"' in pages["/account (subscribed)"]
    assert "Subscribe for $4 a month" in pages["/pricing (signed in)"]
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
    ('src: url("fonts/inter/inter-latin-wght-normal.woff2")', 0),
    ("url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg'%3E\")", 0),
])
def test_the_asset_check_catches_what_it_should(snippet, expected):
    assert len(_foreign_urls_in_asset(snippet)) == expected
