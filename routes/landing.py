"""The public landing page, served at / when DOCIST_LANDING is on.

``merge.index`` answers both / and /merge, and hands / to :func:`render`
when the switch is on, so the merge page keeps its endpoint name either way
and the upload-limit, CSRF and metering code keyed on it is unchanged.

Every figure the page shows is computed below from the app config and the
converter and transform registries, never written into the template.
"""

from flask import current_app, render_template

import transforms
from converters import supported_extensions
from routes.legal import PLACEHOLDER as CONTACT_PLACEHOLDER
from routes.legal import legal_pages_published
from utils import billing
from utils.seo import site_origin

# Extensions that name the same format. Counting formats and conversion
# pairs folds each alias into the name on the right, so .jpg and .jpeg are
# one format and .jpg -> .jpeg is no conversion.
FORMAT_ALIASES = {
    '.jpeg': '.jpg',
    '.htm': '.html',
    '.markdown': '.md',
    '.tif': '.tiff',
    '.heif': '.heic',
    '.yml': '.yaml',
}

# The "Just one file?" grid: label, source, target. A tile shows only when
# the registry can do that conversion.
CONVERT_TILES = (
    ('Photo → PDF', '.jpg', '.pdf'),
    ('HEIC → JPG', '.heic', '.jpg'),
    ('Word → PDF', '.docx', '.pdf'),
    ('Markdown → PDF', '.md', '.pdf'),
    ('Spreadsheet → PDF', '.xlsx', '.pdf'),
    ('CSV → JSON', '.csv', '.json'),
    ('PDF → Images', '.pdf', '.png'),
    ('Scan → Text', '.png', '.txt'),
)


def enabled(app=None):
    """True when / is the landing page (DOCIST_LANDING, read in app.py)."""
    return bool((app or current_app).config.get('LANDING_PAGE'))


def _canonical(ext):
    return FORMAT_ALIASES.get(ext, ext)


def conversion_counts(matrix=None):
    """``(pairs, formats)``: the distinct conversions Convert Files offers
    and the formats they join, with extension aliases folded together."""
    if matrix is None:
        matrix = transforms.matrix()
    pairs = {(_canonical(src), _canonical(dst))
             for src, targets in matrix.items() for dst in targets}
    pairs = {(src, dst) for src, dst in pairs if src != dst}
    formats = {ext for pair in pairs for ext in pair}
    return len(pairs), len(formats)


def merge_format_count():
    """File types the merge and packet tools accept, PDF included."""
    return len({_canonical(ext) for ext in supported_extensions()} | {'.pdf'})


def convert_tiles():
    return [label for label, src, dst in CONVERT_TILES
            if transforms.get_transform(src, dst) is not None]


def api_endpoints():
    """``[(method, path)]`` for every /api/v1 route, from the URL map."""
    found = []
    for rule in current_app.url_map.iter_rules():
        if not rule.rule.startswith('/api/v1/'):
            continue
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            found.append((method, rule.rule))
    # GETs (discovery) last, as on the /api page.
    return sorted(found, key=lambda item: (item[0] == 'GET', item[1]))


def facts():
    """Everything the landing template prints that comes from config or
    code. Limits of 0 mean unlimited (utils/metering.py)."""
    config = current_app.config
    pairs, formats = conversion_counts()
    return {
        'anon_limit': config['LIMIT_ANON'],
        'free_limit': config['LIMIT_FREE'],
        'paid_limit': config['LIMIT_PAID'],
        'conversion_pairs': pairs,
        'conversion_formats': formats,
        'merge_formats': merge_format_count(),
        'convert_tiles': convert_tiles(),
        'api_endpoints': api_endpoints(),
        'api_anonymous': bool(config.get('API_ANONYMOUS')),
        'staging_ttl_minutes': config['STAGING_TTL_MINUTES'],
        'staging_max_hours': config['STAGING_MAX_HOURS'],
        # DOCIST_MAKER: the "made by" clause is left out when it is unset.
        'maker': (config.get('MAKER') or '').strip(),
        # DOCIST_CONTACT_EMAIL, shown by templates/_contact.html with the
        # legal pages' placeholder when it is unset.
        'contact_email': (config.get('CONTACT_EMAIL') or '').strip(),
        'contact_placeholder': CONTACT_PLACEHOLDER,
        'origin': site_origin(),
        # The paid card: the price /pricing shows (DOCIST_PRICE_MONTHLY), only
        # while billing is on; "Coming soon" and no price otherwise.
        'billing_enabled': billing.enabled(),
        'price_monthly': billing.price(),
        # The footer links the legal pages only once they are published.
        'legal_published': legal_pages_published(),
    }


def render():
    return render_template('landing.html', **facts())
