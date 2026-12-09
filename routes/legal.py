"""The privacy page (/privacy), the terms page (/terms) and the refunds page
(/refunds).

They describe what this instance actually does, so every figure a setting can
change is read from the app config when the page is rendered: how long results,
staged files and old account records are kept, the daily limits, the upload
caps, the rate limit, the session lifetime and which email backend sends mail.
The privacy page's Connected apps and Files for your assistant sections show
only while the remote connector is on (DOCIST_MCP_REMOTE), with the sign-in's
lifetimes from models.py and the /files store's time and caps from the app
config (mcp_remote/files.py).
docs/DATA.md is the full inventory these pages summarize.

The contact address comes from DOCIST_CONTACT_EMAIL (app.py). When it is
unset, the pages show a visible placeholder instead of an address, so an
instance never publishes a made-up one; app.py logs a warning at startup.

The refund window is REFUND_DAYS, a constant: it is the published refund
promise, so it changes only with the code, never with a setting.

While DOCIST_LEGAL_DRAFT is on (the default) all three pages open with
"Draft, not yet in effect.", carry a noindex robots tag and must stay out of
any sitemap (legal_pages_published() says when they may be listed). With it
off they show DOCIST_LEGAL_EFFECTIVE_DATE instead, or a visible placeholder
when that is unset.
"""
from flask import Blueprint, current_app, render_template

from mcp_remote import files as connector_files
from models import OAUTH_EXPIRED_KEPT, OAUTH_TTL, TOKEN_TTL
from utils import mailer

bp = Blueprint('legal', __name__)

# Full refund on request within this many days of a charge.
REFUND_DAYS = 14

# What a page shows where a setting has no value. Visitors see these, so
# they do not name the setting; app.py's startup warning does.
PLACEHOLDER = '[contact address not set]'
DATE_PLACEHOLDER = '[effective date not set]'


def legal_pages_published(app=None):
    """True once the legal pages are published (DOCIST_LEGAL_DRAFT off):
    only then may a sitemap list them."""
    config = (app or current_app).config
    return not config['LEGAL_DRAFT']


def _hours(delta):
    return int(delta.total_seconds() // 3600)


def _mib(nbytes):
    return int(nbytes) // (1024 * 1024)


def _facts():
    """Everything the pages state about this instance, from its config."""
    config = current_app.config
    contact = (config.get('CONTACT_EMAIL') or '').strip()
    return {
        'contact_email': contact,
        'contact_placeholder': PLACEHOLDER,
        'output_max_age_seconds': int(config['OUTPUT_MAX_AGE']),
        'staging_ttl_seconds': int(config['STAGING_TTL_MINUTES']) * 60,
        'staging_max_seconds': int(config['STAGING_MAX_HOURS']) * 3600,
        'session_days': config['PERMANENT_SESSION_LIFETIME'].days,
        'verify_hours': _hours(TOKEN_TTL['verify']),
        'reset_hours': _hours(TOKEN_TTL['reset']),
        'retention_days': int(config['DATA_RETENTION_DAYS']),
        'limit_anon': config['LIMIT_ANON'],
        'limit_free': config['LIMIT_FREE'],
        'limit_paid': config['LIMIT_PAID'],
        'max_upload_mb': _mib(config['MAX_CONTENT_LENGTH']),
        'max_upload_mb_paid': _mib(config['MAX_CONTENT_LENGTH_PAID']),
        'rate_limit': config['RATE_LIMIT_REQUESTS'],
        'rate_window': config['RATE_LIMIT_WINDOW'],
        'email_backend': mailer.backend(),
        'refund_days': REFUND_DAYS,
        'legal_draft': bool(config['LEGAL_DRAFT']),
        'effective_date': (config.get('LEGAL_EFFECTIVE_DATE') or '').strip(),
        'effective_placeholder': DATE_PLACEHOLDER,
        'connector_on': bool(config.get('MCP_REMOTE')),
        'oauth_code_seconds': int(OAUTH_TTL['code'].total_seconds()),
        'oauth_access_seconds': int(OAUTH_TTL['access'].total_seconds()),
        'oauth_idle_days': OAUTH_TTL['refresh'].days,
        'oauth_expired_days': OAUTH_EXPIRED_KEPT.days,
        'files_kept_seconds': connector_files.max_age_seconds(config),
        'files_cap_files': connector_files.caps(config)['files'],
        'files_cap_mb': _mib(connector_files.caps(config)['bytes']),
    }


@bp.route('/privacy')
def privacy():
    return render_template('privacy.html', **_facts())


@bp.route('/terms')
def terms():
    return render_template('terms.html', **_facts())


@bp.route('/refunds')
def refunds():
    return render_template('refunds.html', **_facts())
