"""/privacy, /terms and /refunds: served, in the footer, and filled from the
app config.

Every retention time, limit and the contact address on these pages comes from
the config at render time, so these tests change the config and read the
page, rather than matching the defaults.
"""
import re
from datetime import timedelta

import pytest

import app as flask_app_module
from routes.legal import DATE_PLACEHOLDER, PLACEHOLDER

PAGES = ("/privacy", "/terms", "/refunds")
# The pages that open with the draft line or the effective date.
DATED = ("/terms", "/refunds")
FOOTER_RE = re.compile(r'<footer class="site-footer">(.*?)</footer>', re.S)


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


def _retention(body, name):
    found = re.findall(r'<span data-retention="%s">([^<]*)</span>' % name, body)
    assert found, name
    return found


# --- served, linked ----------------------------------------------------------

@pytest.mark.parametrize("path", PAGES)
def test_page_serves_with_nav_and_footer(client, path):
    body = _body(client, path)
    assert body.count('<nav class="tool-nav"') == 1
    assert len(FOOTER_RE.findall(body)) == 1


def test_footer_links_every_legal_page_on_every_page(client):
    for path in ("/", "/convert", "/login", "/account", "/privacy", "/terms", "/refunds"):
        resp = client.get(path, follow_redirects=True)
        footer = FOOTER_RE.findall(resp.get_data(as_text=True))[0]
        assert ('<a href="/privacy">Privacy</a> · <a href="/terms">Terms</a> · '
                '<a href="/refunds">Refunds</a>') in footer, path


def test_pages_link_each_other(client):
    assert '<a href="/terms">terms</a>' in _body(client, "/privacy")
    assert '<a href="/privacy">privacy page</a>' in _body(client, "/terms")
    assert '<a href="/refunds">refunds page</a>' in _body(client, "/terms")
    refunds = _body(client, "/refunds")
    assert '<a href="/terms">terms</a>' in refunds
    assert '<a href="/privacy">privacy page</a>' in refunds


def test_pages_need_no_account_and_cost_nothing(client, metered):
    for path in PAGES:
        resp = client.get(path)
        assert resp.status_code == 200
        assert "X-Docist-Usage-Limit" not in resp.headers


# --- the contact address ------------------------------------------------------

@pytest.mark.parametrize("path", PAGES)
def test_unset_contact_shows_a_visible_placeholder(client, config, path):
    config(CONTACT_EMAIL="")
    body = _body(client, path)
    assert ('<span class="legal-placeholder" data-placeholder="contact">%s</span>'
            % PLACEHOLDER) in body
    assert "DOCIST_CONTACT_EMAIL" in PLACEHOLDER
    assert "mailto:" not in body


@pytest.mark.parametrize("path", PAGES)
def test_set_contact_is_a_mailto_link(client, config, path):
    config(CONTACT_EMAIL="privacy@docist.example")
    body = _body(client, path)
    assert ('<a href="mailto:privacy@docist.example" class="legal-contact">'
            'privacy@docist.example</a>') in body
    assert "legal-placeholder" not in body


def test_refunds_asks_by_email_from_the_account_address(client, config):
    config(CONTACT_EMAIL="billing@docist.example")
    body = _body(client, "/refunds")
    assert ('Email <a href="mailto:billing@docist.example" class="legal-contact">'
            'billing@docist.example</a> from the address on your Docist account, '
            'and say which charge you want refunded.') in body


def test_contact_is_escaped(client, config):
    config(CONTACT_EMAIL='a"><script>x</script>@x.io')
    body = _body(client, "/privacy")
    assert "<script>x</script>" not in body
    assert "&lt;script&gt;" in body


def test_contact_env_var_is_read_at_start():
    # app.py reads DOCIST_CONTACT_EMAIL into CONTACT_EMAIL once, stripped; the
    # pages then only read the config.
    import inspect
    source = inspect.getsource(flask_app_module)
    assert ("app.config['CONTACT_EMAIL'] = "
            "os.environ.get('DOCIST_CONTACT_EMAIL', '').strip()") in source


# --- retention and limits come from the config --------------------------------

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
    # Without overrides the page states the app's own defaults.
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
    assert "Uploads up to 20 MB per request (60 MB for PDFs" in body
    assert "At most 9 submissions per 40 seconds" in body

    config(LIMIT_PAID=500, MAX_CONTENT_LENGTH_PAID=20 * 1024 * 1024)
    body = _body(client, "/terms")
    assert "Other plans: 500 a day." in body
    assert "Uploads up to 20 MB per request." in body


@pytest.mark.parametrize("backend, phrase", [
    ("console", "including your address and the link, are written to the server"),
    ("smtp", "outgoing mail server set up by the operator"),
    ("resend", "sent through Resend"),
])
def test_privacy_names_the_configured_email_backend(client, monkeypatch, backend, phrase):
    monkeypatch.setenv("DOCIST_EMAIL_BACKEND", backend)
    body = _body(client, "/privacy")
    assert phrase in body


# --- the required notices ------------------------------------------------------

def test_terms_is_marked_draft_at_the_top(client):
    body = _body(client, "/terms")
    container = body[body.index('<div class="container">'):]
    first = re.search(r"<(p|h1)\b[^>]*>(.*?)</\1>", container, re.S)
    assert first.group(2) == "Draft, not yet in effect."
    assert "<title>Docist &mdash; Terms (draft)</title>" in body


@pytest.mark.parametrize("path", ("/privacy", "/terms"))
def test_teacher_note_on_both_pages(client, path):
    body = _body(client, path)
    assert "no FERPA agreement and no district data-privacy agreement" in body
    assert "Keep student records out of it" in body


# --- the refund rule ----------------------------------------------------------

def _rule(body, section):
    """The three rule lines in one section, tags removed."""
    start = body.index('<section class="account-section" id="%s">' % section)
    chunk = body[start:body.index("</section>", start)]
    return [re.sub(r"<[^>]+>", "", item).strip()
            for item in re.findall(r"<li>(.*?)</li>", chunk, re.S)]


RULE_14 = [
    "A full refund within 14 days of a charge, on request.",
    "Cancel anytime. Access continues to the end of the period you have already paid for.",
    "No partial refunds after 14 days.",
]


def test_refunds_states_the_three_rules_by_default(client):
    assert flask_app_module.app.config["REFUND_DAYS"] == 14
    assert _rule(_body(client, "/refunds"), "rule") == RULE_14


def test_terms_states_the_same_rule_and_links_refunds(client):
    body = _body(client, "/terms")
    assert "<h2>Refunds and cancelling</h2>" in body
    assert _rule(body, "refunds") == RULE_14


def test_refund_days_follow_config(client, config):
    config(REFUND_DAYS=30)
    for path, section in (("/refunds", "rule"), ("/terms", "refunds")):
        rule = _rule(_body(client, path), section)
        assert rule[0] == "A full refund within 30 days of a charge, on request.", path
        assert rule[2] == "No partial refunds after 30 days.", path
        assert "14 days" not in _body(client, path), path

    config(REFUND_DAYS=1)
    assert _rule(_body(client, "/refunds"), "rule")[0] == (
        "A full refund within 1 day of a charge, on request.")


def test_refund_days_env_var_is_read_at_start():
    import inspect
    source = inspect.getsource(flask_app_module)
    assert "app.config['REFUND_DAYS'] = _env_int('DOCIST_REFUND_DAYS', 14)" in source


def test_refunds_says_how_money_returns_and_how_to_cancel(client):
    body = _body(client, "/refunds")
    assert "Refunds go back to the original payment method" in body
    assert "through Polar, the payment processor" in body
    assert "The payment processor sets how long a refund takes to arrive." in body
    assert ('Go to your <a href="/account">Account</a> page, then choose '
            '<strong>Manage billing</strong>.') in body
    assert "There is a free plan, so you don't need to pay anything to try the tools." in body


@pytest.mark.parametrize("path", DATED)
def test_no_claims_beyond_the_rule(client, path):
    text = re.sub(r"<[^>]+>", " ", _body(client, path)).lower()
    for phrase in ("chargeback", "sales final", "governing law", "business days",
                   "non-refundable", "$"):
        assert phrase not in text, (path, phrase)


# --- draft line and effective date ---------------------------------------------

def _first_line(body):
    container = body[body.index('<div class="container">'):]
    return re.search(r"<(p|h1)\b[^>]*>(.*?)</\1>", container, re.S)


@pytest.mark.parametrize("path", DATED)
def test_draft_line_on_by_default(client, path):
    assert flask_app_module.app.config["LEGAL_DRAFT"] is True
    body = _body(client, path)
    assert _first_line(body).group(2) == "Draft, not yet in effect."
    assert "(draft)</title>" in body
    assert "In effect from" not in body


@pytest.mark.parametrize("path", DATED)
def test_draft_off_shows_the_effective_date(client, config, path):
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="1 January 2027")
    body = _body(client, path)
    assert "Draft, not yet in effect." not in body
    assert "(draft)" not in body
    assert _first_line(body).group(2) == (
        "In effect from <span data-effective-date>1 January 2027</span>.")


@pytest.mark.parametrize("path", DATED)
def test_draft_off_without_a_date_shows_a_placeholder(client, config, path):
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="")
    body = _body(client, path)
    assert ('<span class="legal-placeholder" data-placeholder="effective-date">%s</span>'
            % DATE_PLACEHOLDER) in body
    assert "DOCIST_LEGAL_EFFECTIVE_DATE" in DATE_PLACEHOLDER
    assert "Draft, not yet in effect." not in body


def test_effective_date_is_escaped(client, config):
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="<b>x</b>")
    body = _body(client, "/refunds")
    assert "<b>x</b>" not in body
    assert "&lt;b&gt;x&lt;/b&gt;" in body


def test_terms_subtitle_drops_draft_wording_when_published(client, config):
    assert "it is not yet an agreement." in _body(client, "/terms")
    config(LEGAL_DRAFT=False, LEGAL_EFFECTIVE_DATE="1 January 2027")
    body = _body(client, "/terms")
    assert "not yet an agreement" not in body
    assert "draft" not in body.lower()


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
    import inspect
    assert ("app.config['LEGAL_DRAFT'] = _env_flag('DOCIST_LEGAL_DRAFT', default=True)"
            in inspect.getsource(flask_app_module))


def test_privacy_is_one_story_about_deletion_and_cleanup(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, "DATA_RETENTION_DAYS", 90)
    body = _body(client, "/privacy")
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))
    # Account deletion is on the Account page, not an email request.
    assert "no delete button" not in text.lower()
    assert 'href="/account#delete"' in body
    # The cleanup is stated, and never claims to delete an account.
    assert "deleted 90 days later" in text
    assert "The cleanup never deletes an account." in text
    # What survives a deletion agrees with the cleanup.
    delete = text[text.index("Deleting your account"):text.index("Email")]
    assert "are deleted 90 days after their day, like every guest count" in delete
    # Billing appears where it applies.
    assert "your subscription's id at Polar" in text
    assert "Docist sends Polar only your account's id" in text


def test_privacy_with_cleanup_off_still_agrees(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, "DATA_RETENTION_DAYS", 0)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", _body(client, "/privacy")))
    assert "days later" not in text
    assert "are kept, since this server has turned the cleanup off" in text
