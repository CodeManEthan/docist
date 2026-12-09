"""The public landing page, served at / when DOCIST_LANDING is on.

``merge.index`` answers both / and /merge, and hands / to ``render()`` when
the flag is set, so the merge page keeps its endpoint name either way. The
blueprint here holds only the hero preview page, for debug and testing. Every figure the page shows is computed below from the app
config and the converter and transform registries, never written into the
template.
"""

from flask import Blueprint, abort, current_app, render_template

import transforms
from converters import supported_extensions
from utils import billing
from utils.seo import base_url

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

# The picture in the hero: DOCIST_LANDING_HERO picks one of these, read into
# app.config['LANDING_HERO'] (app.py). 'none' keeps the drawn before-and-after
# figure. An unset, empty or unknown value means HERO_DEFAULT. The files are
# under static/hero/ and are made by docs/sample-packet/capture.js; width and
# height are the files' own, so the page keeps the space before they load.
HERO_DEFAULT = 'still-1'
HERO_STILL_SIZE = (1280, 960)
HERO_CLIP_SIZE = (1024, 768)
HERO_STILLS = {
    'still-1': (
        'The Packet Builder with four files in order, meeting-agenda.docx, '
        'budget.xlsx, sign-in-sheet.pdf and flyer-scan.jpg, each with the '
        'pages it will take in the packet, beside the outline, the page '
        'number and bookmark options and the Build packet button'
    ),
    'still-2': (
        'The finished packet open in a PDF viewer: a bookmark for each of the '
        'four files in the side panel, and the meeting agenda with its page '
        'number in the bottom corner'
    ),
    'still-3': (
        'Four files of different kinds in the Packet Builder, a Word '
        'document, a spreadsheet, a PDF and a photo of a flyer, each shown '
        'with its first page and the page numbers it will have in the packet'
    ),
}
HERO_CLIP_TEXT = (
    'A short clip of the Packet Builder: four files are added, the meeting '
    'agenda is moved to the start, a contents page is turned on, the packet '
    'is built and downloaded, and the finished PDF opens with a bookmark for '
    'each file and numbered pages.'
)
HERO_OPTIONS = tuple(HERO_STILLS) + ('clip', 'none')

# The people behind the site: DOCIST_MAKER and DOCIST_CONTACT_EMAIL, read
# once at start into app.config (app.py), the same contact address the legal
# pages use. Unset, the page shows a visible placeholder in their place.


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


def hero_choice(value=None):
    """The hero option to show: ``value`` (by default the configured one)
    when it is one of HERO_OPTIONS, else HERO_DEFAULT."""
    if value is None:
        value = current_app.config.get('LANDING_HERO')
    value = (value or '').strip().lower()
    return value if value in HERO_OPTIONS else HERO_DEFAULT


def hero_media(choice):
    """What the template needs to draw ``choice``, or None for 'none'.
    Paths are under /static; ``share`` is the image for og:image and the
    Twitter card (a PNG or JPEG, which every link preview reads)."""
    if choice == 'none':
        return None
    if choice == 'clip':
        width, height = HERO_CLIP_SIZE
        return {
            'kind': 'clip', 'name': 'clip', 'width': width, 'height': height,
            'mp4': '/static/hero/hero-clip.mp4',
            'webm': '/static/hero/hero-clip.webm',
            'poster': '/static/hero/hero-clip-poster.jpg',
            'share': '/static/hero/hero-clip-poster.jpg',
            'text': HERO_CLIP_TEXT,
        }
    width, height = HERO_STILL_SIZE
    base = '/static/hero/hero-' + choice
    return {
        'kind': 'still', 'name': choice, 'width': width, 'height': height,
        'webp': base + '.webp', 'png': base + '.png', 'share': base + '.png',
        'text': HERO_STILLS[choice],
    }


def hero_files():
    """Every file under static/ the hero can reference, as /static paths."""
    paths = []
    for choice in HERO_OPTIONS:
        media = hero_media(choice)
        if media:
            paths += [media[key] for key in ('webp', 'png', 'mp4', 'webm', 'poster')
                      if key in media]
    return sorted(set(paths))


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
        'maker': (config.get('MAKER') or '').strip(),
        'contact': (config.get('CONTACT_EMAIL') or '').strip(),
        'origin': base_url(),
        'hero': hero_media(hero_choice()),
        # The paid card: the price /pricing shows (DOCIST_PRICE_MONTHLY), only
        # while billing is configured; "Coming soon" otherwise.
        'billing_enabled': billing.enabled(),
        'price_monthly': config.get('PRICE_MONTHLY', ''),
    }


def render():
    return render_template('landing.html', **facts())


# Only for choosing the hero: never served in production.
bp = Blueprint('landing', __name__)


@bp.route('/landing/hero-preview')
def hero_preview():
    """The landing hero once per option, labelled, to compare them in place.
    Served only when the app runs in debug or testing mode; a 404 otherwise."""
    if not (current_app.debug or current_app.testing):
        abort(404)
    page = facts()
    labels = [('1', 'still-1'), ('2', 'still-2'), ('3', 'still-3'), ('clip', 'clip')]
    page['options'] = [(label, choice, hero_media(choice)) for label, choice in labels]
    page['current'] = hero_choice()
    return render_template('landing_hero_preview.html', **page)
