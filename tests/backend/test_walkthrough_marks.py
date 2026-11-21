"""The walkthrough's marks, start links and script on the served pages.

static/walkthrough.js finds each step's element by its data-walkthrough key
when the step is drawn; a template that loses a mark would leave that step
with no highlight. These tests read the served pages, as a guest and signed
in, so a lost mark, start link or script tag fails here.
"""
import re

import pytest

import app as flask_app_module
from models import EmailToken, User, db

FOOTER_RE = re.compile(r'<footer class="site-footer">(.*?)</footer>', re.S)
NAV_OPEN_RE = re.compile(r'<nav class="tool-nav"([^>]*)>')
SCRIPT_TAG = '<script src="/static/walkthrough.js" defer></script>'
WALKTHROUGH_LINK = '<a href="/?walkthrough=start" data-walkthrough-start>Walkthrough</a>'

# Each step's page and the key it rings (step 9 has two, by visitor).
STEP_KEYS = {
    "/": ["intro", "samples", "merge"],
    "/packet": ["packet"],
    "/convert": ["convert"],
    "/pages": ["pages"],
    "/security": ["security"],
    "/api": ["api"],
}
TOOL_PAGES = ("/", "/packet", "/convert", "/pages", "/print", "/export", "/security", "/api")


def _token(user, purpose):
    app = flask_app_module.app
    with app.app_context():
        raw = EmailToken.issue(db.session.get(User, user.id), purpose)
        db.session.commit()
    return raw


def _get(client, path, status=200):
    resp = client.get(path)
    assert resp.status_code == status, path
    return resp.get_data(as_text=True)


@pytest.fixture
def every_page(client, make_user, login):
    """{name: served body} for all fifteen page templates, the account page
    signed in and the rest as a guest."""
    pages = {path: _get(client, path) for path in TOOL_PAGES}
    for name in ("login", "signup", "forgot"):
        pages[name] = _get(client, f"/{name}")
    user = make_user(verified=False)
    pages["reset"] = _get(client, f"/reset/{_token(user, 'reset')}")
    pages["verify"] = _get(client, f"/verify/{_token(user, 'verify')}")
    pages["message"] = _get(client, "/reset/no-such-token", 400)
    login(client, user)
    pages["account"] = _get(client, "/account")
    assert len(pages) == 15
    return pages


@pytest.fixture
def signed_in(client, make_user, login):
    login(client, make_user())
    return client


def _has_key(body, key):
    return f'data-walkthrough="{key}"' in body


# ---- The script and the footer link, on every page ----

def test_every_page_loads_the_script_once(every_page):
    for page, body in every_page.items():
        assert body.count("/static/walkthrough.js") == 1, page
        assert SCRIPT_TAG in body, page


def test_the_script_loads_after_the_other_head_scripts(client):
    body = _get(client, "/")
    head = body[:body.index("</head>")]
    assert head.index("/static/usage.js") < head.index(SCRIPT_TAG)


def test_every_footer_starts_with_the_walkthrough_link(every_page):
    for page, body in every_page.items():
        footers = FOOTER_RE.findall(body)
        assert len(footers) == 1, page
        assert footers[0].startswith("Docist by Ethan · " + WALKTHROUGH_LINK + " · "), page


# ---- Each step's mark on its page ----

def test_each_step_key_is_on_its_page_as_a_guest(client):
    for path, keys in STEP_KEYS.items():
        body = _get(client, path)
        for key in keys:
            assert _has_key(body, key), (path, key)


def test_each_step_key_is_on_its_page_signed_in(signed_in):
    for path, keys in STEP_KEYS.items():
        body = _get(signed_in, path)
        for key in keys:
            assert _has_key(body, key), (path, key)


def test_the_marks_sit_on_the_elements_the_steps_name(client):
    index = _get(client, "/")
    assert re.search(r'<section class="intro-strip" id="introStrip"[^>]* data-walkthrough="intro"', index)
    assert re.search(r'<button [^>]*id="sampleBtn"[^>]* data-walkthrough="samples"', index)
    assert re.search(r'<div class="upload-area" id="uploadArea"[^>]* data-walkthrough="merge"', index)

    packet = _get(client, "/packet")
    assert re.search(r'<section class="pk-empty" id="pkEmpty"[^>]* data-walkthrough="packet"', packet)
    assert re.search(r'<div class="pk-work" id="pkWork"[^>]* data-walkthrough="packet"', packet)

    convert = _get(client, "/convert")
    assert re.search(r'<div class="upload-area" id="uploadArea"[^>]* data-walkthrough="convert"', convert)

    pages = _get(client, "/pages")
    panel = re.search(r'<div class="options-panel" data-walkthrough="pages">(.*?)</div>', pages, re.S)
    assert panel and 'name="operation" value="extract"' in panel.group(1)

    security = _get(client, "/security")
    panel = re.search(r'<div class="options-panel" data-walkthrough="security">(.*?)</div>', security, re.S)
    assert panel and 'id="operation"' in panel.group(1)

    api = _get(client, "/api")
    h1_end = api.index("</h1>")
    assert api.index('<p class="subtitle" data-walkthrough="api">') > h1_end


def test_each_key_marks_one_element_per_page(client):
    for path, keys in STEP_KEYS.items():
        body = _get(client, path)
        for key in keys:
            expected = 2 if key == "packet" else 1
            assert body.count(f'data-walkthrough="{key}"') == expected, (path, key)


# ---- Step 9: the counter, Sign in or Account ----

def test_guest_with_a_limit_has_the_counter_and_sign_in_marked(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, "LIMIT_ANON", 30)
    body = _get(client, "/api")
    assert '<span class="nav-usage" data-walkthrough="allowance">30 of 30 left today</span>' in body
    assert '<a href="/login" data-walkthrough="account">Sign in</a>' in body


def test_guest_with_no_limit_has_sign_in_marked_and_no_counter(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, "LIMIT_ANON", 0)
    body = _get(client, "/api")
    assert not _has_key(body, "allowance")
    assert '<a href="/login" data-walkthrough="account">Sign in</a>' in body


def test_signed_in_has_account_marked(signed_in):
    # The nav partial is shared; /api itself reads no session (below).
    body = _get(signed_in, "/")
    assert '<a href="/account" data-walkthrough="account">Account</a>' in body
    assert '<a href="/login"' not in body


# ---- The nav says who is visiting ----

def test_nav_says_signed_out_to_a_guest(every_page):
    for page, body in every_page.items():
        attrs = NAV_OPEN_RE.findall(body)
        assert len(attrs) == 1, page
        expected = '1' if page == "account" else '0'
        assert attrs[0] == f' data-signed-in="{expected}"', page


# /api is served by the API blueprint, which identifies callers by API key
# only, so its nav renders as a guest's even with a signed-in session.
SESSION_PAGES = tuple(p for p in TOOL_PAGES if p != "/api")


def test_nav_says_signed_in_on_every_tool_page_with_a_session(signed_in):
    for path in SESSION_PAGES:
        attrs = NAV_OPEN_RE.findall(_get(signed_in, path))
        assert attrs == [' data-signed-in="1"'], path


# ---- The strip's start button ----

def test_index_has_the_start_button_after_the_sample_button(client):
    body = _get(client, "/")
    strip = body[body.index('<section class="intro-strip"'):body.index("</section>")]
    button = ('<button type="button" class="intro-btn intro-btn-quiet" id="walkthroughBtn" '
              'data-walkthrough-start hidden>Take the walkthrough</button>')
    assert button in strip
    assert strip.index('id="sampleBtn"') < strip.index('id="walkthroughBtn"')


def test_only_index_has_the_start_button(every_page):
    for page, body in every_page.items():
        assert ('id="walkthroughBtn"' in body) == (page == "/"), page
