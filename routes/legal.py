"""The privacy page (/privacy), the terms page (/terms) and the refunds page
(/refunds).

Both describe what this instance actually does, so every figure that an env
var can change is read from the app config when the page is rendered: how
long results, staged files and old account records are kept, the daily limits, the upload cap, the
session lifetime and which email backend sends mail. docs/DATA.md is the full
inventory these pages summarize.

The contact address comes from DOCIST_CONTACT_EMAIL (app.py). When it is
unset, the pages show a visible placeholder instead of an address, so an
instance never publishes a made-up one.

The refund window (DOCIST_REFUND_DAYS) is read the same way, so /refunds and
the refunds paragraph on /terms always state the same rule. /terms and
/refunds open with "Draft, not yet in effect." while DOCIST_LEGAL_DRAFT is on
(the default); with it off they show DOCIST_LEGAL_EFFECTIVE_DATE instead, or a
visible placeholder when that is unset.
"""
from flask import Blueprint, current_app, render_template

from models import TOKEN_TTL
from utils import mailer
from utils.seo import indexable

bp = Blueprint('legal', __name__)

PLACEHOLDER = '[contact address not set: DOCIST_CONTACT_EMAIL]'
DATE_PLACEHOLDER = '[effective date not set: DOCIST_LEGAL_EFFECTIVE_DATE]'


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
        'refund_days': int(config['REFUND_DAYS']),
        'legal_draft': bool(config['LEGAL_DRAFT']),
        'effective_date': (config.get('LEGAL_EFFECTIVE_DATE') or '').strip(),
        'effective_placeholder': DATE_PLACEHOLDER,
    }


@bp.route('/privacy')
@indexable
def privacy():
    return render_template('privacy.html', **_facts())


@bp.route('/terms')
@indexable
def terms():
    return render_template('terms.html', **_facts())


@bp.route('/refunds')
@indexable
def refunds():
    return render_template('refunds.html', **_facts())
