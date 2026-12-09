"""utils.public_url: the one reader of DOCIST_BASE_URL and its origin check."""
import logging
import pathlib
import re

import pytest

import app as flask_app_module
from utils import mailer, public_url

ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("DOCIST_BASE_URL", "DOCIST_EMAIL_BACKEND",
                 "DOCIST_SMTP_HOST", "DOCIST_RESEND_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(public_url, "_warned", set())
    return monkeypatch


class TestNormalize:
    @pytest.mark.parametrize("value", [None, "", "   ", "/", " // "])
    def test_blank_is_none(self, value):
        assert public_url.normalize(value) is None

    @pytest.mark.parametrize("value, expected", [
        ("https://docist.app", "https://docist.app"),
        ("https://docist.app/", "https://docist.app"),
        ("https://docist.app///", "https://docist.app"),
        ("  https://docist.app/  ", "https://docist.app"),
        ("https://docist-production.up.railway.app", "https://docist-production.up.railway.app"),
        ("https://docist.example:8443", "https://docist.example:8443"),
        ("HTTPS://Docist.App", "HTTPS://Docist.App"),
        ("http://localhost:5010", "http://localhost:5010"),
        ("http://localhost", "http://localhost"),
        ("http://127.0.0.1:5010/", "http://127.0.0.1:5010"),
        ("http://[::1]:5010", "http://[::1]:5010"),
        ("https://localhost:5010", "https://localhost:5010"),
    ])
    def test_origins_pass_with_trailing_slash_removed(self, value, expected):
        assert public_url.normalize(value) == expected

    @pytest.mark.parametrize("value, reason", [
        ("http://docist.app", "http is allowed only for localhost"),
        ("http://dev.local:5010", "http is allowed only for localhost"),
        ("http://localhost.evil.example", "http is allowed only for localhost"),
        ("https://docist.app/app", "path"),
        ("https://docist.app/app/", "path"),
        ("https://docist.app/?x=1", "query"),
        ("https://docist.app?x=1", "query"),
        ("https://docist.app#top", "fragment"),
        ("https://user:pw@docist.app", "user info"),
        ("https://user@docist.app", "user info"),
        ("https://docist.app:99999", "port"),
        ("https://docist.app:http", "port"),
        ("docist.app", "not an http(s) address"),
        ("//docist.app", "not an http(s) address"),
        ("ftp://docist.app", "not an http(s) address"),
        ("javascript:alert(1)", "not an http(s) address"),
        ("https:///path", "not an http(s) address"),
        ("https://docist .app", "whitespace"),
        ("https://docist.app\n", None),  # trailing whitespace is stripped first
    ])
    def test_non_origins_are_refused_with_the_reason(self, value, reason):
        if reason is None:
            assert public_url.normalize(value) == "https://docist.app"
            return
        with pytest.raises(ValueError, match=re.escape(reason)):
            public_url.normalize(value)


class TestBaseUrl:
    def test_unset_is_none(self):
        assert public_url.base_url() is None

    def test_blank_is_none(self, clean_env):
        clean_env.setenv("DOCIST_BASE_URL", "  ")
        assert public_url.base_url() is None

    def test_set_returns_the_origin(self, clean_env):
        clean_env.setenv("DOCIST_BASE_URL", "https://docist.app/")
        assert public_url.base_url() == "https://docist.app"

    def test_read_at_call_time(self, clean_env):
        clean_env.setenv("DOCIST_BASE_URL", "https://one.example")
        assert public_url.base_url() == "https://one.example"
        clean_env.setenv("DOCIST_BASE_URL", "https://two.example")
        assert public_url.base_url() == "https://two.example"

    def test_invalid_is_none_and_warns_once(self, clean_env, caplog):
        clean_env.setenv("DOCIST_BASE_URL", "http://docist.app")
        with caplog.at_level(logging.WARNING, logger="utils.public_url"):
            assert public_url.base_url() is None
            assert public_url.base_url() is None
        warnings = [r for r in caplog.records if r.name == "utils.public_url"]
        assert len(warnings) == 1
        assert "DOCIST_BASE_URL is ignored" in warnings[0].getMessage()
        assert "http is allowed only for localhost" in warnings[0].getMessage()

    def test_never_reads_the_request_host(self):
        with flask_app_module.app.test_request_context("/", base_url="https://evil.example/"):
            assert public_url.base_url() is None


class TestMailerUsesIt:
    """Mail builds links from base_url(): the same links as before for every
    origin, and a refused value counts as unset."""

    @pytest.mark.parametrize("value", [
        "https://docist.example", "https://docist.example/", " https://docist.example// ",
    ])
    def test_same_links_for_origins(self, clean_env, value):
        clean_env.setenv("DOCIST_BASE_URL", value)
        with flask_app_module.app.test_request_context("/", base_url="http://evil.example/"):
            assert mailer.absolute_url("/reset/t") == "https://docist.example/reset/t"

    def test_console_falls_back_to_request_root_when_refused(self, clean_env):
        clean_env.setenv("DOCIST_BASE_URL", "https://docist.example/app")
        with flask_app_module.app.test_request_context("/", base_url="http://dev.local:5010/"):
            assert mailer.absolute_url("/verify/t") == "http://dev.local:5010/verify/t"

    @pytest.mark.parametrize("backend", ["smtp", "resend"])
    def test_real_backend_refuses_a_refused_value(self, clean_env, monkeypatch, backend):
        called = []
        monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: called.append(1))
        monkeypatch.setattr(mailer.urllib.request, "urlopen",
                            lambda *a, **k: called.append(1))
        clean_env.setenv("DOCIST_EMAIL_BACKEND", backend)
        clean_env.setenv("DOCIST_SMTP_HOST", "smtp.example")
        clean_env.setenv("DOCIST_RESEND_API_KEY", "re_x")
        clean_env.setenv("DOCIST_BASE_URL", "http://docist.example")
        assert mailer.send("a@x.io", "S", "B") is False
        assert called == []


def test_nothing_else_reads_the_setting():
    """Only utils/public_url.py reads DOCIST_BASE_URL from the environment."""
    readers = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in ("tests", ".venv", "venv") or ".git" in rel.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"""(environ|getenv)\b[^\n]*['"]DOCIST_BASE_URL['"]""", text):
            readers.append(str(rel))
    assert readers == [], readers
    assert "ENV = 'DOCIST_BASE_URL'" in (ROOT / "utils" / "public_url.py").read_text()
