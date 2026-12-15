"""/privacy, /terms and /refunds: served, filled from the app config, marked
as drafts until they are published, and linked from no other page.

Every retention time, limit and the contact address on these pages comes from
the config at render time, so these tests change the config and read the
page, rather than matching the defaults.
"""
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

import app as flask_app_module
from routes import legal
from routes.legal import DATE_PLACEHOLDER, PLACEHOLDER, REFUND_DAYS

ROOT = Path(__file__).resolve().parents[2]
PAGES = ("/privacy", "/terms", "/refunds")
TITLES = {"/privacy": "Privacy", "/terms": "Terms", "/refunds": "Refunds"}
LEGAL_TEMPLATES = {"privacy.html", "terms.html", "refunds.html",
                   "_contact.html", "_legal_status.html", "_refund_rule.html"}
FOOTER_RE = re.compile(r'<footer class="site-footer">(.*?)</footer>', re.S)
NOINDEX = '<meta name="robots" content="noindex">'
# A link to one of the three pages, in a template or a script.
LINK_RE = re.compile(r"""(?:href=|location|['"`])\s*['"`]?/(?:privacy|terms|refunds)\b""")
# The landing page's footer and the connector's setup page link them, but
# only inside this block, which renders once they are published
# (tests/backend/test_landing.py and test_connect_page.py render it).
PUBLISHED_BLOCK_RE = re.compile(r"\{% if legal_published %\}.*?\{% endif %\}", re.S)


@pytest.fixture
def config(monkeypatch):
    """Set app config keys for one test; monkeypatch restores them."""
    app = flask_app_module.app

    def _set(**values):
        for key, value in values.items():
            monkeypatch.setitem(app.config, key, value)
    return _set


def _body(client, path):
    resp = client.get(path)
    assert resp.status_code == 200, path
    assert resp.mimetype == "text/html"
    return resp.get_data(as_text=True)


def _text(body):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))


def _retention(body, name):
    found = re.findall(r'<span data-retention="%s">([^<]*)</span>' % name, body)
    assert found, name
    return found


def _first_line(body):
    container = body[body.index('<div class="container">'):]
    return re.search(r"<(p|h1)\b[^>]*>(.*?)</\1>", container, re.S)


# --- served, and linked from nowhere else --------------------------------------

@pytest.mark.parametrize("path", PAGES)
def test_page_serves_with_shared_head_nav_and_footer(client, path):
    body = _body(client, path)
    head = body.split("</head>", 1)[0]
    assert head.count('rel="preload"') == 1
    assert body.count('<nav class="tool-nav"') == 1
    assert len(FOOTER_RE.findall(body)) == 1
    assert "</h1>" in body and TITLES[path] + "</h1>" in body


@pytest.mark.parametrize("path", PAGES)
def test_footer_does_not_link_the_legal_pages(client, path):
    footer = FOOTER_RE.findall(_body(client, path))[0]
    for target in PAGES:
        assert f'href="{target}' not in footer, (path, target)


def test_no_other_template_or_script_links_the_legal_pages():
    """Until they are published the pages are reachable only by their
    address: no page outside the three links to them, and no script builds
    such a link."""
    offenders = []
    for path in sorted((ROOT / "templates").glob("*.html")):
        if path.name in LEGAL_TEMPLATES:
            continue
        source = path.read_text(encoding="utf-8")
        if path.name in ("landing.html", "connect.html"):
            source = PUBLISHED_BLOCK_RE.sub("", source)
        if LINK_RE.search(source):
            offenders.append(path.name)
    for path in sorted((ROOT / "static").rglob("*.js")):
        if "vendor" in path.parts:
            continue
        if LINK_RE.search(path.read_text(encoding="utf-8")):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_the_link_scan_catches_a_footer_link():
    footer = (ROOT / "templates" / "_footer.html").read_text(encoding="utf-8")
    assert not LINK_RE.search(footer)
    assert LINK_RE.search(footer.replace("</footer>", ' · <a href="/privacy">Privacy</a></footer>'))


def test_pages_link_each_other(client):
    assert '<a href="/terms">terms</a>' in _body(client, "/privacy")
    terms = _body(client, "/terms")
    assert '<a href="/privacy">privacy page</a>' in terms
    assert '<a href="/refunds">refunds page</a>' in terms
    refunds = _body(client, "/refunds")
    assert '<a href="/terms">terms</a>' in refunds
    assert '<a href="/privacy">privacy page</a>' in refunds


def test_pages_need_no_account_and_cost_nothing(client, metered):
    for path in PAGES:
        resp = client.get(path)
        assert resp.status_code == 200
        assert "X-Docist-Usage-Limit" not in resp.headers


# --- draft: the first line, the title, noindex, and the sitemap rule -------------

@pytest.mark.parametrize("path", PAGES)
def test_draft_by_default(client, path):
    assert flask_app_module.app.config["LEGAL_DRAFT"] is True
    body = _body(client, path)
    assert _first_line(body).group(2) == "Draft, not yet in effect."
    assert f"<title>Docist &mdash; {TITLES[path]} (draft)</title>" in body
    head = body.split("</head>", 1)[0]
    assert head.count(NOINDEX) == 1
    assert "In effect from" not in body


@pytest.mark.parametrize("path", PAGES)
def test_published_shows_the_effective_date_and_drops_the_draft_marks(client, config, path):
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="1 January 2027")
    body = _body(client, path)
    assert "Draft, not yet in effect." not in body
    assert "(draft)" not in body
    assert "noindex" not in body
    assert f"<title>Docist &mdash; {TITLES[path]}</title>" in body
    assert _first_line(body).group(2) == (
        "In effect from <span data-effective-date>1 January 2027</span>.")


@pytest.mark.parametrize("path", PAGES)
def test_published_without_a_date_shows_a_placeholder(client, config, path):
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="")
    body = _body(client, path)
    assert ('<span class="legal-placeholder" data-placeholder="effective-date">%s</span>'
            % DATE_PLACEHOLDER) in body
    assert "Draft, not yet in effect." not in body


def test_placeholders_name_no_setting():
    assert PLACEHOLDER == "[contact address not set]"
    assert DATE_PLACEHOLDER == "[effective date not set]"


def test_effective_date_is_escaped(client, config):
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="<b>x</b>")
    body = _body(client, "/refunds")
    assert "<b>x</b>" not in body
    assert "&lt;b&gt;x&lt;/b&gt;" in body


def test_sitemap_may_list_them_only_once_published(client, config):
    app = flask_app_module.app
    with app.app_context():
        assert legal.legal_pages_published() is False
        config(LEGAL_DRAFT=False)
        assert legal.legal_pages_published() is True
    config(LEGAL_DRAFT=True)
    # Whatever serves a sitemap must leave the draft pages out of it.
    resp = client.get("/sitemap.xml")
    if resp.status_code == 200:
        sitemap = resp.get_data(as_text=True)
        for path in PAGES:
            assert path not in sitemap, path


def test_terms_subtitle_drops_draft_wording_when_published(client, config):
    assert "it is not yet an agreement." in _body(client, "/terms")
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="1 January 2027")
    body = _body(client, "/terms")
    assert "not yet an agreement" not in body
    assert "draft" not in body.lower()


# --- the contact address ------------------------------------------------------

@pytest.mark.parametrize("path", PAGES)
def test_unset_contact_shows_the_one_placeholder(client, config, path):
    config(CONTACT_EMAIL="")
    body = _body(client, path)
    assert ('<span class="legal-placeholder" data-placeholder="contact">'
            '[contact address not set]</span>') in body
    assert "DOCIST_CONTACT_EMAIL" not in body
    assert "mailto:" not in body


@pytest.mark.parametrize("path", PAGES)
def test_set_contact_is_a_mailto_link(client, config, path):
    config(CONTACT_EMAIL="support@docist.example")
    body = _body(client, path)
    assert ('<a href="mailto:support@docist.example" class="legal-contact">'
            'support@docist.example</a>') in body
    assert "legal-placeholder" not in body


def test_contact_is_escaped(client, config):
    config(CONTACT_EMAIL='a"><script>x</script>@x.io')
    body = _body(client, "/privacy")
    assert "<script>x</script>" not in body
    assert "&lt;script&gt;" in body


def test_privacy_explains_deleting_the_account(client, config):
    config(CONTACT_EMAIL="support@docist.example")
    body = _body(client, "/privacy")
    assert "There is no delete button yet" not in body
    assert 'id="delete"' in body and 'href="/account#delete"' in body
    assert "<strong>Delete my account</strong>" in body
    assert "cancelled first, immediately" in body
    assert ('For a privacy request this page doesn\'t cover, write to '
            '<a href="mailto:support@docist.example" class="legal-contact">'
            'support@docist.example</a>.') in body


def _start(env_extra):
    """Import the app in a fresh process; return (stderr, its legal config)."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("DOCIST_CONTACT", "DOCIST_LEGAL"))}
    env.update(DATABASE_URL="sqlite://", PYTHONPATH=str(ROOT), **env_extra)
    code = ("import app; c = app.app.config; "
            "print(repr((c['CONTACT_EMAIL'], c['LEGAL_DRAFT'], c['LEGAL_EFFECTIVE_DATE'])))")
    import tempfile
    with tempfile.TemporaryDirectory() as cwd:
        done = subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stderr, done.stdout.strip().splitlines()[-1]


def test_startup_reads_the_settings_and_warns_when_contact_is_unset():
    stderr, config = _start({})
    assert config == "('', True, '')"
    assert "DOCIST_CONTACT_EMAIL is not set" in stderr

    stderr, config = _start({"DOCIST_CONTACT_EMAIL": " support@docist.example ",
                             "DOCIST_LEGAL_DRAFT": "0",
                             "DOCIST_LEGAL_EFFECTIVE_DATE": " 1 January 2027 "})
    assert config == "('support@docist.example', False, '1 January 2027')"
    assert "DOCIST_CONTACT_EMAIL" not in stderr


@pytest.mark.parametrize("value, expected", [
    (None, True), ("", True), ("1", True), ("on", True),
    ("0", False), ("off", False), ("false", False), ("no", False),
])
def test_legal_draft_flag_defaults_on(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("DOCIST_LEGAL_DRAFT", raising=False)
    else:
        monkeypatch.setenv("DOCIST_LEGAL_DRAFT", value)
    assert flask_app_module._env_flag("DOCIST_LEGAL_DRAFT", default=True) is expected


@pytest.mark.parametrize("value, expected", [(None, False), ("", False), ("1", True), ("0", False)])
def test_other_flags_still_default_off(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("DOCIST_API_ANONYMOUS", raising=False)
    else:
        monkeypatch.setenv("DOCIST_API_ANONYMOUS", value)
    assert flask_app_module._env_flag("DOCIST_API_ANONYMOUS") is expected


# --- figures come from the config ---------------------------------------------

def test_privacy_retention_follows_config(client, config):
    config(OUTPUT_MAX_AGE=90 * 60, STAGING_TTL_MINUTES=45, STAGING_MAX_HOURS=6)
    body = _body(client, "/privacy")
    assert _retention(body, "results") == ["1 hour"]
    assert _retention(body, "staging-ttl") == ["45 minutes"]
    assert _retention(body, "staging-max") == ["6 hours"]
    assert _retention(body, "drafts") == ["6 hours"]

    config(OUTPUT_MAX_AGE=3 * 3600)
    assert _retention(_body(client, "/privacy"), "results") == ["3 hours"]


def test_privacy_defaults_match_app_defaults(client):
    app = flask_app_module.app
    body = _body(client, "/privacy")
    assert _retention(body, "results") == [flask_app_module.kept_for(app.config["OUTPUT_MAX_AGE"])]


def test_privacy_session_and_rate_window_follow_config(client, config):
    config(PERMANENT_SESSION_LIFETIME=timedelta(days=7), RATE_LIMIT_WINDOW=90,
           LIMIT_ANON=17)
    body = _body(client, "/privacy")
    assert "signed cookie in your browser that lasts 7 days" in body
    assert "between 90 seconds and an hour" in body
    assert "Guests get 17 operations a day." in body


def test_terms_limits_and_retention_follow_config(client, config):
    config(LIMIT_ANON=12, LIMIT_FREE=77, LIMIT_PAID=0, OUTPUT_MAX_AGE=30 * 60,
           MAX_CONTENT_LENGTH=20 * 1024 * 1024, MAX_CONTENT_LENGTH_PAID=60 * 1024 * 1024,
           RATE_LIMIT_REQUESTS=9, RATE_LIMIT_WINDOW=40)
    body = _body(client, "/terms")
    assert "Guests and unverified accounts: 12 operations a day." in body
    assert "Verified free accounts: 77 a day." in body
    assert "Other plans: no daily limit." in body
    assert _retention(body, "results") == ["30 minutes"]
    assert ("Uploads up to 20 MB per request (60 MB for PDFs and Word files on paid plans "
            "in Merge, Convert and the Packet Builder).") in body
    assert "At most 9 submissions per 40 seconds" in body

    config(LIMIT_PAID=500, MAX_CONTENT_LENGTH_PAID=20 * 1024 * 1024)
    body = _body(client, "/terms")
    assert "Other plans: 500 a day." in body
    assert "Uploads up to 20 MB per request." in body


@pytest.mark.parametrize("backend, phrase", [
    ("console", "account-deletion messages, including your address and any link, "
                "are written to the server"),
    ("smtp", "outgoing mail server set up by the operator"),
    ("resend", "sent through Resend"),
])
def test_privacy_names_the_configured_email_backend(client, monkeypatch, backend, phrase):
    monkeypatch.setenv("DOCIST_EMAIL_BACKEND", backend)
    assert phrase in _body(client, "/privacy")


@pytest.mark.parametrize("backend", ["console", "smtp", "resend"])
def test_privacy_says_the_deletion_is_logged_by_number(client, monkeypatch, backend):
    # Only the console backend logs the deletion email; a failed send on the
    # others logs no address (test_mailer.py, TestFailureLogs).
    monkeypatch.setenv("DOCIST_EMAIL_BACKEND", backend)
    text = _text(_body(client, "/privacy"))
    assert "The deletion is logged by account number only" in text
    carve_out = "so the deletion email there carries your address"
    assert (carve_out in text) == (backend == "console")


def test_privacy_says_what_the_browser_keeps_and_for_how_long(client):
    text = _text(_body(client, "/privacy"))
    assert ("your paper size, whether you turned the walkthrough off, whether the Packet Builder "
            "shows a list or a grid and its tile size, and Packet Builder drafts") in text
    assert "What your browser stores (Packet Builder drafts and view, paper size, walkthrough)." in text
    assert ("While the walkthrough runs, its place is kept in the tab's session storage, "
            "which goes when you close the tab.") in text
    assert "walkthrough progress" not in text


def test_privacy_says_an_unverified_account_is_counted_by_ip(client):
    assert ("Until you verify your email address, that count is kept against the hashed IP "
            "address, as for guests, not against your account.") in _text(_body(client, "/privacy"))


def test_privacy_says_fonts_and_scripts_come_from_docist(client):
    assert ("Fonts and scripts are served by Docist itself, so your browser does not "
            "contact any other site when a page loads.") in _body(client, "/privacy")


@pytest.mark.parametrize("path", ("/privacy", "/terms"))
def test_teacher_note(client, path):
    body = _body(client, path)
    assert "no FERPA agreement and no district data-privacy agreement" in body
    assert "Keep student records out of it" in body


# --- the terms' user-side clauses ----------------------------------------------

def test_terms_carry_the_usual_clauses_in_plain_english(client):
    text = _text(_body(client, "/terms"))
    assert "Docist is provided as is." in text
    assert "there is no promise that it will always be available" in text
    assert ("As far as the law allows, Docist and the person who runs it are not "
            "responsible for losses") in text
    assert "the most they owe you is what you paid for Docist in the 12 months" in text
    assert "Nothing in these terms takes away a right that the law gives you" in text
    assert "Only upload files you have the right to use." in text
    assert "keep your originals" in text


# --- the refund rule ----------------------------------------------------------

RULE = [
    "A full refund within 14 days of a charge, on request.",
    "Cancel anytime: access continues to the end of the period you have already paid for.",
    "No partial refunds after 14 days.",
]


def _rule(body, section):
    """The rule lines in one section, tags removed."""
    start = body.index('<section class="account-section" id="%s">' % section)
    chunk = body[start:body.index("</section>", start)]
    return [re.sub(r"<[^>]+>", "", item).strip()
            for item in re.findall(r"<li>(.*?)</li>", chunk, re.S)]


def test_refund_window_is_a_constant_not_a_setting():
    assert REFUND_DAYS == 14
    assert "REFUND_DAYS" not in flask_app_module.app.config
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                             text=True).stdout.split()
    if not tracked:
        pytest.skip("no git checkout")
    hits = [name for name in tracked
            if name.endswith((".py", ".md", ".html", ".txt", ".json", ".toml"))
            and name != "tests/backend/test_legal_pages.py"
            and "DOCIST_REFUND_DAYS" in (ROOT / name).read_text(encoding="utf-8", errors="replace")]
    assert hits == []


def test_rule_is_the_same_on_refunds_and_terms(client):
    assert _rule(_body(client, "/refunds"), "rule") == RULE
    terms = _body(client, "/terms")
    assert "<h2>Refunds and cancelling</h2>" in terms
    assert _rule(terms, "refunds") == RULE


def test_rule_is_worded_once():
    """The rule's words live only in _refund_rule.html; the pages include it."""
    for name in os.listdir(ROOT / "templates"):
        if name == "_refund_rule.html" or not name.endswith(".html"):
            continue
        source = (ROOT / "templates" / name).read_text(encoding="utf-8")
        assert "No partial refunds" not in source, name
        assert "A full refund within" not in source, name
    for name in ("refunds.html", "terms.html"):
        source = (ROOT / "templates" / name).read_text(encoding="utf-8")
        assert source.count('{% include "_refund_rule.html" %}') == 1, name


def test_refunds_says_how_money_returns_and_how_to_cancel(client, config):
    config(CONTACT_EMAIL="support@docist.example")
    body = _body(client, "/refunds")
    contact = ('<a href="mailto:support@docist.example" class="legal-contact">'
               'support@docist.example</a>')
    assert (f"Email {contact} from the address on your Docist account, "
            "and say which charge you want refunded.") in body
    assert ("Refunds go back to the original payment method, through Polar, the payment "
            "processor that took the payment and the merchant of record for it.") in body
    assert "Polar sets how long a refund takes to arrive." in body
    assert ('Go to your <a href="/account">Account</a> page, then choose '
            '<strong>Manage billing</strong>.') in body
    assert "There is a free plan, so you don't need to pay anything to try the tools." in body


def test_refunds_says_deleting_the_account_keeps_the_refund(client, config):
    config(CONTACT_EMAIL="support@docist.example")
    body = _body(client, "/refunds")
    sentence = re.search(r'<p id="refundAfterDelete">(.*?)</p>', body, re.S).group(1)
    assert _text(sentence).strip() == (
        "If you delete your account within 14 days of a charge, you can still ask for "
        "that refund: email support@docist.example from the address the account used, "
        "and say which charge.")


@pytest.mark.parametrize("path", PAGES)
def test_no_claims_beyond_the_rule(client, path):
    text = _text(_body(client, path)).lower()
    for phrase in ("chargeback", "sales final", "governing law", "business days",
                   "non-refundable", "$"):
        assert phrase not in text, (path, phrase)


# --- billing ------------------------------------------------------------------

def test_terms_describe_the_paid_plan_and_polar(client, config):
    config(LIMIT_PAID=0, MAX_CONTENT_LENGTH_PAID=90 * 1024 * 1024)
    text = _text(_body(client, "/terms"))
    assert "Docist has no billing" not in text
    assert "Docist has a free plan and one paid plan, billed monthly." in text
    assert "Polar (polar.sh), the merchant of record" in text
    assert "The paid plan gives no daily limit, uploads up to 90 MB" in text
    assert "You cancel from your account page (Manage billing)" in text
    assert ("If a payment fails, your paid plan stays on while Polar retries the card, and "
            "your account page tells you to update it. If every retry fails, the "
            "subscription ends and the account goes back to the free plan.") in text
    assert "never by email address" in text

    config(LIMIT_PAID=500, MAX_CONTENT_LENGTH_PAID=60 * 1024 * 1024)
    text = _text(_body(client, "/terms"))
    assert "The paid plan gives 500 operations a day, uploads up to 60 MB" in text


def test_privacy_says_what_polar_receives_and_what_docist_keeps(client):
    text = _text(_body(client, "/privacy"))
    assert ("When you start a checkout, Docist gives Polar your account number and your "
            "email address") in text
    assert "goes to Polar, not to Docist" in text
    assert "Docist keeps your subscription's Polar id, its status and its renewal or end date" in text
    assert "the ids of the payment notices Polar has sent" in text
    assert ("keeps only the subscription's Polar id, nothing about you, to try again every "
            "hour") in text


def test_privacy_says_every_email_says_how_to_stop_them(client):
    text = _text(_body(client, "/privacy"))
    assert ("every email it sends ends by saying how to stop all of it: delete your "
            "account") in text
