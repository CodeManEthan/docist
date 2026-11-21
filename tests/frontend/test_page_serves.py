"""Integration tests: the refactored page and its static asset are served.

These exercise the real Flask app via its test_client, confirming the page
references the extracted /static/app.js, that the asset is served non-empty,
and that /formats still advertises PDF support.
"""
import json
import os
import re
import sys

import pytest

# Make the project root importable so `import app` works regardless of cwd.
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import app as app_module  # noqa: E402
from utils import csrf  # noqa: E402


@pytest.fixture()
def client():
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def test_index_serves_and_references_app_js(client):
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "/static/app.js" in body
    # The big inline script should be gone after extraction.
    assert "function displayFiles" not in body


def test_static_app_js_served_non_empty(client):
    resp = client.get("/static/app.js")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert body.strip() != ""
    # A pure function we extracted should be present in the served asset.
    assert "formatFileSize" in body


def test_formats_returns_json_with_pdf(client):
    resp = client.get("/formats")
    assert resp.status_code == 200
    data = resp.get_json()
    assert isinstance(data, dict)
    assert "extensions" in data
    assert ".pdf" in data["extensions"]


def test_index_anonymous_shows_sign_in_and_csrf_meta(client):
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Sign in" in body
    assert 'href="/login"' in body
    assert '<meta name="csrf-token" content="' in body
    assert "/static/csrf.js" in body
    # The old shared-password sign-out link is gone.
    assert 'href="/logout"' not in body


def test_every_tool_page_includes_csrf_head(client):
    for path in ("/", "/convert", "/pages", "/print", "/export", "/security", "/api"):
        body = client.get(path).get_data(as_text=True)
        assert '<meta name="csrf-token"' in body, path
        assert "/static/csrf.js" in body, path


def test_static_csrf_js_served(client):
    resp = client.get("/static/csrf.js")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "withCsrf" in body
    assert "X-CSRF-Token" in body


# Every page that includes _csrf_head.html and answers a plain GET. The
# message page is reached through a dead reset link.
HEAD_PAGES = ("/", "/packet", "/convert", "/pages", "/print", "/export",
              "/security", "/api", "/login", "/signup", "/forgot",
              "/reset/not-a-token")
HEAD_SCRIPTS = ("/static/csrf.js", "/static/upload-limit.js", "/static/usage.js")


def test_every_page_loads_the_fetch_wrappers_in_order(client):
    # Each script wraps window.fetch; usage.js comes last so it sees the
    # response every other wrapper returns, the synthesized 413 included.
    for path in HEAD_PAGES:
        body = client.get(path).get_data(as_text=True)
        tags = re.findall(r'<script src="(/static/[^"]+)"', body)
        head = [src for src in tags if src in HEAD_SCRIPTS]
        assert head == list(HEAD_SCRIPTS), path


def test_static_usage_js_served(client):
    resp = client.get("/static/usage.js")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "__docistUsage" in body
    assert "X-Docist-Usage-Remaining" in body
    assert "X-Docist-Usage-Limit" in body


def test_usage_js_text_matches_the_nav(client):
    # The script writes the same words the template renders.
    nav = re.search(r'<span class="nav-usage"[^>]*>([^<]*)</span>',
                    client.get("/").get_data(as_text=True))
    assert nav, "an anonymous visitor has a daily limit"
    assert re.fullmatch(r"\d+ of \d+ left today", nav.group(1))
    script = client.get("/static/usage.js").get_data(as_text=True)
    assert "' of ' + usage.limit + ' left today'" in script


def test_packet_page_serves_with_its_assets(client):
    resp = client.get("/packet")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    for asset in ("/static/packet-model.js", "/static/packet.js", "/static/packet.css"):
        assert asset in body
    assert '<meta name="csrf-token"' in body
    assert "/static/csrf.js" in body
    assert 'href="/login"' in body          # the account nav
    # SortableJS is pinned with SRI, since it loads from a CDN.
    assert "sortablejs@1.15.7/Sortable.min.js" in body
    assert 'integrity="sha384-' in body
    # It loads async, so a hung CDN never holds the deferred page scripts.
    sortable_tag = body[body.index("<script", body.index("sortablejs") - 200):body.index("</script>", body.index("sortablejs"))]
    assert " async" in sortable_tag and " defer" not in sortable_tag
    # Anonymous visitors have a daily limit, so the page knows what is left.
    assert 'data-ops-left="' in body
    assert 'data-ttl-minutes="' in body


def test_packet_static_assets_served(client):
    for path, needle in (("/static/packet-model.js", "pagePlan"),
                         ("/static/packet.js", "stageWithRelief"),
                         ("/static/packet.css", ".pk-card")):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert needle in resp.get_data(as_text=True), path


TEMPLATES = os.path.join(PROJECT_ROOT, "templates")
NAV_RE = re.compile(r'<nav class="tool-nav"[^>]*>(.*?)</nav>', re.S)
NAV_PAGES = ("/", "/packet", "/convert", "/pages", "/print", "/export",
             "/security", "/api", "/login", "/signup", "/forgot")


def test_no_template_carries_its_own_tool_nav():
    # The nav lives in templates/_nav.html only; a page includes it.
    for name in sorted(os.listdir(TEMPLATES)):
        if not name.endswith(".html") or name == "_nav.html":
            continue
        with open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
            src = fh.read()
        assert "tool-nav" not in src, name


def test_every_tool_nav_links_to_the_packet_builder(client):
    for path in NAV_PAGES:
        nav = NAV_RE.search(client.get(path).get_data(as_text=True)).group(1)
        links = re.findall(r'<a href="(/[^"]*)"([^>]*)>([^<]*)</a>', nav)
        tools = [href for href, _, _ in links]
        assert tools.count("/packet") == 1, path
        # Beside Merge, as the packet builder sits beside the merge page.
        assert tools.index("/packet") == tools.index("/") + 1, path
        attrs = dict((href, (a, text)) for href, a, text in links)
        assert attrs["/packet"][1] == "Packet Builder", path
        active = [href for href, a, _ in links if 'class="active"' in a]
        if path == "/packet":
            assert active == ["/packet"], path
        else:
            assert "/packet" not in active, path


def test_served_pages_link_to_the_packet_builder(client):
    for path in NAV_PAGES:
        body = client.get(path).get_data(as_text=True)
        nav = NAV_RE.search(body)
        assert nav, path
        assert 'href="/packet"' in nav.group(1), path
    packet_nav = NAV_RE.search(client.get("/packet").get_data(as_text=True)).group(1)
    assert '<a href="/packet" class="active">Packet Builder</a>' in packet_nav
    assert packet_nav.count('class="active"') == 1


def test_the_merge_page_links_to_the_packet_builder(client):
    # The packet builder sits beside the merge page, with a
    # link from it, outside the nav.
    body = client.get("/").get_data(as_text=True)
    page = NAV_RE.sub("", body)
    assert '<a href="/packet">Packet Builder</a>' in page


def test_packet_fixture_csrf_text_matches_the_server():
    # The page tells the CSRF refusal from other code-less 400s by the
    # error text, which packet-api.json pins. If the
    # server's message changes, this fails before the page stops seeing it.
    fixture = os.path.join(PROJECT_ROOT, "tests", "fixtures", "packet-api.json")
    with open(fixture, encoding="utf-8") as fh:
        shared = json.load(fh)["shared"]["csrf"]
    assert shared["body"]["error"] == csrf._MESSAGE
    assert csrf._MESSAGE.startswith("Session expired")
