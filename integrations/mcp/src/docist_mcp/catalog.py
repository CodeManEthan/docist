"""The Docist tools: names, descriptions, option schemas and API mapping.

One catalog serves every MCP server Docist has:

  * the local stdio server in this package, whose tools read files from the
    person's disk by path and write results beside them;
  * the remote endpoint inside the Docist app, whose tools take the ids of
    files kept in the person's Docist account.

A server builds its tools from this catalog and defines none of its own. Both
expose the same names, titles, annotations and option parameters with the
same JSON Schemas, and turn a call into the same ``/api/v1`` form. Only the
file parameter differs, because a remote server cannot read a local path:
each tool's file role (``one`` or ``many``) becomes ``path``/``paths``
locally and ``file_id``/``file_ids`` remotely, and in the ``items`` role (the
packet's sections of items) each file item takes a ``path`` locally and a
``file_id`` remotely.

Every ``/api/v1`` operation has a tool here or sits in ``EXCLUDED`` with its
reason; a test in the app's suite checks that against ``routes/api.py``.

This module uses the standard library only. The Docist app loads it by file
path (it does not install this package), so it must not import anything else
from the package.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Callable

LOCAL = 'local'
REMOTE = 'remote'

# File roles: how a tool takes its files.
ONE = 'one'      # a single file
MANY = 'many'    # an ordered list of files
ITEMS = 'items'  # a packet's sections, each a list of file and blank items
FILE_ROLES = (ONE, MANY, ITEMS)

# In the items role, the key a file item names its file by, per server.
ITEM_FILE_KEY = {LOCAL: 'path', REMOTE: 'file_id'}

# /api/v1 operations that get no tool, each with its reason.
EXCLUDED = {
    '/api/v1/protect': ("Protect needs the new password, which would pass through the "
                        "assistant's chat."),
    '/api/v1/unlock': ("Unlock needs the PDF's password, which would pass through the "
                       "assistant's chat."),
}

# What the server accepted when this was written. The tools check against the
# server's live formats; these lists are only for the descriptions.
MERGE_TYPES = ('.pdf, .md, .markdown, .docx, .html, .htm, .txt, .rtf, .csv, .xlsx, '
               '.png, .jpg, .jpeg, .gif, .bmp, .webp, .tif, .tiff, .heic, .heif, .svg')
CONVERT_PAIRS = (
    'images (.png .jpg .jpeg .gif .bmp .webp .tif .tiff .heic .heif) to each other, '
    'to .pdf, or to .txt by OCR; .pdf to .png, .jpg (a .zip when several pages) or .txt; '
    '.md/.markdown to .html .pdf .png .jpg .txt; .docx to .html .md .pdf .png .jpg .txt; '
    '.html/.htm to .md .pdf .png .jpg .txt; .rtf and .svg to .pdf .png .jpg .txt; '
    '.txt to .pdf .png .jpg; .csv to .xlsx .json .html .pdf .png .jpg .txt; '
    '.xlsx to .csv .json .pdf .png .jpg .txt; .json to .csv .yaml .yml; .yaml/.yml to .json'
)

PDF_ONLY = frozenset({'.pdf'})

INSTRUCTIONS = {
    LOCAL: (
        'Tools for Docist, a document toolkit. Each tool reads local files by absolute '
        'path, sends them to Docist (with the configured API key, if there is one), and '
        'writes the result next to the first input without overwriting anything. Every '
        "successful call uses one operation from the daily limit. If a tool reports the "
        'daily limit, tell the person the reset time it gives; do not retry.'
    ),
    REMOTE: (
        "Tools for Docist, a document toolkit, working in the signed-in person's Docist "
        'account. Tools take file ids, not paths: call docist_list_files to see the '
        "person's files and the link where they can upload more. Every result is kept "
        'for 24 hours as a new file whose id can be passed to another tool, and comes '
        'with a download link that only works for that person, signed in to Docist. '
        "Every successful tool call except docist_list_files uses one operation from "
        "the account's daily limit. If a tool reports the daily limit, tell the person "
        'the reset time it gives; do not retry.'
    ),
}

# Every operation tool makes a new file and never changes its inputs, and
# talks only to Docist.
WRITES_NEW_FILE = {'readOnlyHint': False, 'destructiveHint': False,
                   'openWorldHint': False}

# Where a result goes, per server, worded for each tool's description.
_WHERE = {
    LOCAL: 'The result is written next to the {first}, named {named}{unless}.',
    REMOTE: ('The result is saved to the person\'s Docist files as {named}{unless}, kept '
             'for 24 hours; the reply gives its file id and a download link.'),
}


class InputError(ValueError):
    """A call that cannot work as asked. The message says what to change."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    lead: str                 # what the tool does and when to use it
    first: str                # "first file" or "input", for the result sentence
    named: str                # the result's default name
    endpoint: str             # the /api/v1 endpoint it calls
    field: str                # the multipart field the files go in
    files: str                # the file role: ONE or MANY
    pdf_only: bool
    file_help: str            # extra words for the file parameter
    options: dict             # option name -> JSON Schema
    required: tuple = ()
    fixed: dict = field(default_factory=dict)   # form fields every call sends as is
    annotations: dict = field(default_factory=lambda: dict(WRITES_NEW_FILE))
    fallback: str = 'result.pdf'
    has_output_name: bool = False
    form: Callable[[dict], dict] = field(default=lambda args: {})
    action: Callable[[dict, list], str] = field(default=lambda args, names: 'Done')
    check: Callable[[dict, list, Callable[[], dict]], None] | None = None


# -- option schemas -------------------------------------------------------------
HEX_COLOR = '^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$'

def _enum(values, description, default=None, kind='string'):
    schema = {'type': kind, 'enum': list(values), 'description': description}
    if default is not None:
        schema['default'] = default
    return schema


def _bool(description, default):
    return {'type': 'boolean', 'description': description, 'default': default}


def _int(description, default, minimum, maximum=None):
    schema = {'type': 'integer', 'minimum': minimum, 'default': default,
              'description': description}
    if maximum is not None:
        schema['maximum'] = maximum
    return schema


def _font_size(default):
    return {'type': 'number', 'exclusiveMinimum': 0, 'default': default,
            'description': 'Font size in points.'}


def _color(default):
    return {'type': 'string', 'pattern': HEX_COLOR, 'default': default,
            'description': f'Text colour as #rgb or #rrggbb, e.g. "{default}".'}


PAPER = _enum(('letter', 'a4'), 'Paper size for pages Docist lays out.', 'letter')

RANGES_HELP = '1-based pages and inclusive ranges, comma-separated, e.g. "1-3,5,8-10".'


def _paper(args):
    return args.get('paper', 'letter')


# -- per-tool checks and mapping ------------------------------------------------
def _ext(name):
    return os.path.splitext(name)[1].lower()


def check_type(name, allowed, what):
    """InputError unless ``name``'s extension is one of ``allowed``."""
    ext = _ext(name)
    if ext not in allowed:
        shown = ', '.join(sorted(allowed))
        raise InputError(
            f"Unsupported file type for {what}: {os.path.basename(name)} "
            f"({ext or 'no extension'}). Accepted: {shown}.")


def _check_merge(args, names, formats):
    if args.get('interleave') and len(names) != 2:
        raise InputError('Interleave needs exactly two files: the fronts scan '
                         f'and the backs scan (got {len(names)}).')
    allowed = set(formats().get('merge_extensions') or [])
    for name in names:
        check_type(name, allowed, 'merge')


def _merge_form(args):
    interleave = bool(args.get('interleave'))
    data = {'page_numbers': args.get('page_numbers', True),
            'number_position': args.get('number_position', 'bottom-right'),
            'start_number': args.get('start_number', 1),
            'bookmarks': args.get('bookmarks', True),
            'blank_pages': args.get('blank_pages', False),
            'paper': _paper(args),
            'mode': 'interleave' if interleave else 'standard'}
    if interleave:
        data['reverse_second'] = args.get('reverse_second', True)
    return data


# -- the packet --------------------------------------------------------------------
PACKET_FIELD = 'packet'
ROTATIONS = (0, 90, 180, 270)
COVER_FIELDS = ('title', 'subtitle', 'date', 'note')


def _sections_schema(mode, help_text):
    """The items role's parameter: sections of file and blank items, where a
    file item names its file by ``path`` (local) or ``file_id`` (remote)."""
    key = ITEM_FILE_KEY[mode]
    where = ('Absolute path to a local file' if mode == LOCAL else
             'Id of a Docist file (from docist_list_files or an earlier result)')
    item = {
        'type': 'object', 'additionalProperties': False,
        'description': f'One file ({key}) or one blank page (blank: true).',
        'properties': {
            key: {'type': 'string', 'minLength': 1,
                  'description': f'{where}. Leave out for a blank page.'},
            'blank': _bool('True for one blank page instead of a file.', False),
            'label': {'type': 'string', 'description': (
                "The file's line in the contents and its bookmark (default: its file "
                'name).')},
            'pages': {'type': 'string', 'description': (
                'Only these pages of the file, in this order: 1-based pages and inclusive '
                'ranges, comma-separated, e.g. "3,1-2" (page 3, then 1 and 2). Leave out '
                'for every page.')},
            'rotate': _enum(ROTATIONS, "Turn this item's pages clockwise by this many "
                                       'degrees.', 0, kind='integer'),
        },
    }
    section = {
        'type': 'object', 'additionalProperties': False, 'required': ['items'],
        'description': 'One section: an optional heading, then its items in order.',
        'properties': {
            'title': {'type': 'string', 'default': '', 'description': (
                'Section heading, on its divider, in the contents and as a bookmark.')},
            'divider': _bool('Open the section with a divider page carrying its title.',
                             False),
            'items': {'type': 'array', 'minItems': 1, 'items': item,
                      'description': "The section's files and blank pages, in order."},
        },
    }
    return {'type': 'array', 'minItems': 1, 'items': section,
            'description': 'The sections, in order. ' + help_text}


def item_files(args, mode):
    """The file every file item of ``args['sections']`` names, in packet
    order; a file two items name is listed twice. Raises
    :class:`InputError` for an item that is both a file and a blank, or
    neither, and for a packet with no file."""
    key = ITEM_FILE_KEY[mode]
    files = []
    for section in args.get('sections') or ():
        for item in section.get('items') or ():
            has_file = item.get(key) is not None
            if has_file == bool(item.get('blank')):
                raise InputError(f'Each packet item is either a file ({key}) or a blank '
                                 'page (blank: true), not both or neither.')
            if has_file:
                files.append(item[key])
    if not files:
        raise InputError('A packet needs at least one file.')
    return files


def unique_names(names):
    """An upload name for each of ``names``, no two alike: a name met again
    gets a number before its extension (``scan.pdf``, ``scan-2.pdf``,
    ``scan-3.pdf``), in the order given."""
    used, unique = set(), []
    for name in names:
        stem, ext = os.path.splitext(name)
        candidate, n = name, 1
        while candidate in used:
            n += 1
            candidate = f'{stem}-{n}{ext}'
        used.add(candidate)
        unique.append(candidate)
    return unique


def label_renamed(args, originals, names):
    """``args`` with each unlabelled file item whose upload was renamed
    labelled with its file's own name.

    ``originals`` are the file items' own file names and ``names`` their
    upload names (:func:`unique_names`), one each per file item in packet
    order. A same-named file from another folder goes up as ``scan-2.pdf``;
    the packet labels an unlabelled item with its upload name, so without
    this its contents line and bookmark would read ``scan-2.pdf`` for the
    file the person knows as ``scan.pdf``. ``args`` is not changed.
    """
    pairs = iter(zip(originals, names))
    sections = []
    for section in args.get('sections') or ():
        items = []
        for item in section.get('items') or ():
            if not item.get('blank'):
                original, name = next(pairs)
                label = item.get('label')
                if original != name and not (isinstance(label, str) and label.strip()):
                    item = {**item, 'label': original}
            items.append(item)
        sections.append({**section, 'items': items})
    return {**args, 'sections': sections}


def _packet_form(args, names):
    """The ``packet`` field: the call's sections and options as the API's
    packet description. ``names`` are the upload names of the file items,
    one per file item in packet order. Each item's id is where it sits
    (``section 2 item 1``), which is how a refusal names it."""
    names = iter(names)
    sections = []
    for s_number, section in enumerate(args['sections'], 1):
        items = []
        for i_number, item in enumerate(section['items'], 1):
            # Refusals name items by id, so the id says where the item is.
            item_id = f'section {s_number} item {i_number}'
            if item.get('blank'):
                items.append({'id': item_id, 'kind': 'blank'})
                continue
            entry = {'id': item_id, 'file': next(names)}
            for key in ('label', 'pages'):
                if isinstance(item.get(key), str) and item[key].strip():
                    entry[key] = item[key].strip()
            if item.get('rotate'):
                entry['rotate'] = item['rotate']
            items.append(entry)
        sections.append({'title': section.get('title', ''),
                         'divider': section.get('divider', False), 'items': items})
    cover = {field: args[f'cover_{field}'] for field in COVER_FIELDS
             if isinstance(args.get(f'cover_{field}'), str) and args[f'cover_{field}'].strip()}
    options = {'paper': _paper(args), 'contents': args.get('contents', False),
               'page_numbers': args.get('page_numbers', True),
               'number_position': args.get('number_position', 'bottom-right'),
               'start_number': args.get('start_number', 1),
               'number_generated': args.get('number_generated', False),
               'bookmarks': args.get('bookmarks', True),
               'recto_starts': args.get('recto_starts', False)}
    return {PACKET_FIELD: json.dumps({'cover': cover or None, 'options': options,
                                      'sections': sections})}


def _check_packet(args, names, formats):
    allowed = set(formats().get('merge_extensions') or [])
    for name in dict.fromkeys(names):
        check_type(name, allowed, 'a packet')


def target_ext(raw):
    """``"pdf"`` / ``".PDF "`` -> ``".pdf"``; ``""`` stays empty."""
    ext = str(raw or '').strip().lower()
    if ext and not ext.startswith('.'):
        ext = '.' + ext
    return ext


def _check_convert(args, names, formats):
    info = formats()
    check_type(names[0], set(info.get('convert_sources') or []), 'convert')
    ext = _ext(names[0])
    target = target_ext(args.get('target'))
    targets = (info.get('convert_matrix') or {}).get(ext, [])
    if target not in targets:
        raise InputError(f"Docist can't convert {ext} to {target or '(no target)'}. "
                         f"Targets for {ext}: {', '.join(targets) or 'none'}.")


def _extract_text_form(args):
    data = {'ocr_fallback': args.get('ocr_fallback', False)}
    if data['ocr_fallback']:
        data['language'] = args.get('language', 'eng')
    return data


HEADER_FOOTER_SLOTS = ('header_left', 'header_center', 'header_right',
                       'footer_left', 'footer_center', 'footer_right')


def _check_header_footer(args, names, formats):
    if not any(str(args.get(slot) or '').strip() for slot in HEADER_FOOTER_SLOTS):
        raise InputError('Give text for at least one slot: header_left, header_center, '
                         'header_right, footer_left, footer_center or footer_right.')


def _header_footer_form(args):
    data = {slot: args.get(slot, '') for slot in HEADER_FOOTER_SLOTS}
    data.update(font_size=args.get('font_size', 9), color=args.get('color', '#444444'),
                margin=args.get('margin', 36))
    return data


def _noun(names):
    return 'file' if len(names) == 1 else 'files'


def _slot(where):
    return {'type': 'string', 'default': '', 'description': (
        f'Text for the {where} slot. {{page}} and {{pages}} are filled in per page, '
        'e.g. "Page {page} of {pages}".')}


TOOLS = (
    ToolSpec(
        name='docist_merge', title='Merge files into one PDF',
        lead=('Merge several files, in the order given, into one PDF (a "packet"). Each '
              f'file may be any of: {MERGE_TYPES}; non-PDF files are converted to PDF '
              'pages first. Adds one bookmark per file and, by default, page numbers. '
              'Use this for "combine/merge/put these into one PDF or packet".'),
        first='first file', named='<first>-merged.pdf', endpoint='/api/v1/merge',
        field='files[]', files=MANY, pdf_only=False,
        file_help=('in the order their pages should appear. For interleave, exactly two: '
                   'the fronts scan then the backs scan.'),
        has_output_name=True, fallback='merged.pdf',
        options={
            'page_numbers': _bool('Stamp page numbers on every page.', True),
            'number_position': _enum(('bottom-right', 'bottom-center', 'bottom-left'),
                                     'Where page numbers go.', 'bottom-right'),
            'start_number': _int('Number printed on the first page.', 1, 1),
            'bookmarks': _bool('Add one bookmark per source file.', True),
            'blank_pages': _bool('Insert a blank page after any file with an odd page count, '
                                 'so every file starts on a front side when printed '
                                 'double-sided.', False),
            'paper': PAPER,
            'interleave': _bool('Alternate the pages of exactly two files (fronts and backs '
                                'of a one-sided scan): A1, B1, A2, B2, ...', False),
            'reverse_second': _bool("With interleave, take the second file's pages in "
                                    'reverse order (how most scanners output the backs).',
                                    True),
        },
        form=_merge_form,
        action=lambda args, names: f'Merged {len(names)} {_noun(names)}',
        check=_check_merge,
    ),
    ToolSpec(
        name='docist_packet', title='Build a packet with a cover, dividers and contents',
        lead=('Build one PDF "packet" the way Docist\'s Packet Builder does: files grouped '
              'into sections, with an optional cover page (title, subtitle, date, note), a '
              'divider page opening any section, an optional contents page whose lines '
              'link to their pages, page numbers and bookmarks. Each item is a file (all '
              'its pages, or only some, in any order, optionally turned) or a blank page. '
              f'Files may be any of: {MERGE_TYPES}; one file may appear in several items. '
              'Use this instead of docist_merge when the person wants a cover, sections, '
              'dividers, a table of contents, or pages picked or reordered from inside '
              'files.'),
        first='first file', named='<cover title>.pdf', endpoint='/api/v1/packet',
        field='files[]', files=ITEMS, pdf_only=False,
        file_help='A packet with no headings is one section with no title.',
        has_output_name=True, fallback='packet.pdf',
        options={
            'cover_title': {'type': 'string', 'default': '', 'description': (
                'Title on a cover page. Give any cover_ field to get a cover.')},
            'cover_subtitle': {'type': 'string', 'default': '',
                               'description': 'Cover subtitle, e.g. a name.'},
            'cover_date': {'type': 'string', 'default': '',
                           'description': 'Cover date line, as text.'},
            'cover_note': {'type': 'string', 'default': '', 'description': (
                'A short line at the foot of the cover.')},
            'contents': _bool('Add a contents page after the cover listing each section and '
                              'file with its page number.', False),
            'page_numbers': _bool("Number the pages, from the first section's first page.",
                                  True),
            'number_position': _enum(('bottom-right', 'bottom-center', 'bottom-left'),
                                     'Where page numbers go.', 'bottom-right'),
            'start_number': _int('Number printed on the first numbered page.', 1, 1),
            'number_generated': _bool('Also print numbers on divider and padding pages.',
                                      False),
            'bookmarks': _bool('Add bookmarks: one per section, with its files under it.',
                               True),
            'recto_starts': _bool('Start every section on a right-hand page for '
                                  'double-sided printing, adding a blank page where needed.',
                                  False),
            'paper': PAPER,
        },
        action=lambda args, names: (f'Built a packet of {len(set(names))} '
                                    f'{_noun(set(names))}'),
        check=_check_packet,
    ),
    ToolSpec(
        name='docist_convert', title='Convert a file to another format',
        lead=('Convert one file to another format. Supported: ' + CONVERT_PAIRS + '. '
              'Formats with no direct route are converted through PDF automatically. '
              'Use this for "turn X into a PDF/PNG/Markdown/CSV..." with one file. A '
              'multi-page PDF to images comes back as a .zip of pages.'),
        first='input', named='<name>.<target>', endpoint='/api/v1/convert',
        field='file', files=ONE, pdf_only=False, file_help='',
        fallback='converted',
        options={
            'target': {'type': 'string', 'description': (
                'Target format as an extension, e.g. ".pdf", ".png", "md", ".xlsx".')},
            'paper': PAPER,
            'language': {'type': 'string', 'default': 'eng', 'description': (
                'OCR language(s) for image-to-text, as Tesseract codes joined with "+", '
                'e.g. "eng" or "eng+spa". Ignored for other conversions.')},
        },
        required=('target',),
        form=lambda args: {'target': target_ext(args.get('target')), 'paper': _paper(args),
                           'language': args.get('language', 'eng')},
        action=lambda args, names: (f'Converted {os.path.basename(names[0])} to '
                                    f'{target_ext(args.get("target"))}'),
        check=_check_convert,
    ),
    ToolSpec(
        name='docist_extract_pages', title='Extract pages from a PDF',
        lead=('Make a new PDF containing only some pages of a PDF, in document order. '
              'Accepts .pdf only (convert other files first). Use this for "pull out '
              'pages 2-5" or "just the first page".'),
        first='input', named='<name>_extracted.pdf', endpoint='/api/v1/pages/extract',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='extracted.pdf',
        options={'ranges': {'type': 'string', 'description': RANGES_HELP}},
        required=('ranges',),
        form=lambda args: {'ranges': args.get('ranges')},
        action=lambda args, names: f'Extracted pages {str(args.get("ranges", "")).strip()}',
    ),
    ToolSpec(
        name='docist_remove_pages', title='Remove pages from a PDF',
        lead=('Make a copy of a PDF without some of its pages; at least one page must '
              'remain. Accepts .pdf only. Use this for "delete page 3" or "drop the blank '
              'pages 4-5".'),
        first='input', named='<name>_trimmed.pdf', endpoint='/api/v1/pages/remove',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='trimmed.pdf',
        options={'ranges': {'type': 'string', 'description': (
            'The pages to remove: ' + RANGES_HELP)}},
        required=('ranges',),
        form=lambda args: {'ranges': args.get('ranges')},
        action=lambda args, names: f'Removed pages {str(args.get("ranges", "")).strip()}',
    ),
    ToolSpec(
        name='docist_rotate_pages', title='Rotate pages of a PDF',
        lead=('Turn pages of a PDF clockwise by 90, 180 or 270 degrees: every page, or '
              'only the pages in ranges. Accepts .pdf only. Use this for sideways or '
              'upside-down scans.'),
        first='input', named='<name>_rotated.pdf', endpoint='/api/v1/pages/rotate',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='rotated.pdf',
        options={
            'angle': _enum((90, 180, 270), 'Degrees clockwise.', kind='integer'),
            'ranges': {'type': 'string', 'default': '', 'description': (
                'The pages to turn, ' + RANGES_HELP + ' Leave empty to turn every page.')},
        },
        required=('angle',),
        form=lambda args: {'angle': args.get('angle'), 'ranges': args.get('ranges', '')},
        action=lambda args, names: f'Rotated {args.get("angle")} degrees',
    ),
    ToolSpec(
        name='docist_split', title='Split a PDF into parts',
        lead=('Split one PDF into several PDFs, returned together as one .zip. Either '
              'every N pages (mode "every_n", value "2") or by explicit ranges, one part '
              'per range (mode "ranges", value "1-3;4-6;7"). Accepts .pdf only.'),
        first='input', named='<name>_split.zip', endpoint='/api/v1/pages/split',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='split.zip',
        options={
            'mode': {'type': 'string', 'enum': ['every_n', 'ranges'], 'description': (
                '"every_n": equal parts of N pages. "ranges": one part per range.')},
            'value': {'type': 'string', 'description': (
                'For every_n, the pages per part, e.g. "2". For ranges, ";"-separated '
                'range specs, e.g. "1-2;3-5;6".')},
        },
        required=('mode', 'value'),
        form=lambda args: {'mode': args.get('mode'), 'value': args.get('value')},
        action=lambda args, names: 'Split the PDF',
    ),
    ToolSpec(
        name='docist_compress', title='Make a PDF smaller',
        lead=('Shrink a PDF by recompressing its embedded images as JPEG and scaling down '
              'any above a DPI cap. A file that would grow comes back unchanged. Accepts '
              '.pdf only. Use this for "make this PDF smaller to email".'),
        first='input', named='<name>_compressed.pdf', endpoint='/api/v1/pages/compress',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='compressed.pdf',
        options={
            'image_quality': _int('JPEG quality for images, 10 (smallest) to 95 (best).',
                                  60, 10, 95),
            'image_max_dpi': _int('Images above this resolution are scaled down to it.',
                                  150, 72, 300),
        },
        form=lambda args: {'image_quality': args.get('image_quality', 60),
                           'image_max_dpi': args.get('image_max_dpi', 150)},
        action=lambda args, names: 'Compressed the PDF',
    ),
    ToolSpec(
        name='docist_ocr', title='Make a scanned PDF searchable',
        lead=('Add an invisible OCR text layer to a scanned PDF so its text can be '
              'searched, selected and copied; pages that already have text are left '
              'alone unless force is set. Accepts .pdf only (for an image, convert it to '
              '.pdf first, or convert it to .txt to just read it).'),
        first='input', named='<name>_searchable.pdf', endpoint='/api/v1/pages/ocr',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='searchable.pdf',
        options={
            'language': {'type': 'string', 'default': 'eng', 'description': (
                'Tesseract language code(s) joined with "+", e.g. "eng", "deu", '
                '"eng+spa" (at most two by default).')},
            'deskew': _bool('Straighten crooked scans first.', False),
            'force': _bool('Re-OCR pages that already have text.', False),
        },
        form=lambda args: {'language': args.get('language', 'eng'),
                           'deskew': args.get('deskew', False),
                           'force': args.get('force', False)},
        action=lambda args, names: f'Made searchable ({args.get("language", "eng")})',
    ),
    ToolSpec(
        name='docist_extract_text', title='Extract the text of a PDF',
        lead=("Get a PDF's text as a UTF-8 .txt file, with a '--- Page N ---' line before "
              'each page. Accepts .pdf only. With ocr_fallback, pages that have no text '
              "layer (scans) are read by OCR. Use this to read or quote a PDF's contents."),
        first='input', named='<name>.txt', endpoint='/api/v1/export',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='text.txt',
        fixed={'operation': 'text'},
        options={
            'ocr_fallback': _bool('OCR pages that have no text layer (scanned pages).', False),
            'language': {'type': 'string', 'default': 'eng', 'description': (
                'OCR language(s) when ocr_fallback is on, e.g. "eng" or "eng+fra".')},
        },
        form=_extract_text_form,
        action=lambda args, names: 'Extracted text',
    ),
    ToolSpec(
        name='docist_export_images', title='Export PDF pages as images',
        lead=('Render every page of a PDF as a PNG or JPG image, returned together as one '
              '.zip (page_001.png, page_002.png, ...), at a chosen resolution. Accepts '
              '.pdf only. Use this for "give me each page as an image".'),
        first='input', named='<name>_images.zip', endpoint='/api/v1/export',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='images.zip',
        fixed={'operation': 'images'},
        options={
            'fmt': _enum(('png', 'jpg'), 'Image format.', 'png'),
            'dpi': _int('Resolution in dots per inch.', 150, 30, 600),
        },
        form=lambda args: {'fmt': args.get('fmt', 'png'), 'dpi': args.get('dpi', 150)},
        action=lambda args, names: f'Exported the pages as {args.get("fmt", "png")} images',
    ),
    ToolSpec(
        name='docist_booklet', title='Lay out a PDF as a booklet',
        lead=('Impose a PDF as a saddle-stitch booklet: two pages per sheet side, padded '
              'to a multiple of 4, ordered so that printing double-sided (flip on the '
              'short edge) and folding the stack in half reads in order. Accepts .pdf '
              'only.'),
        first='input', named='<name>_booklet.pdf', endpoint='/api/v1/print/booklet',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='booklet.pdf',
        options={'paper': PAPER},
        form=lambda args: {'paper': _paper(args)},
        action=lambda args, names: f'Made a {_paper(args)} booklet',
    ),
    ToolSpec(
        name='docist_n_up', title='Put several pages on each sheet',
        lead=('Lay out a PDF with 2 or 4 pages shrunk onto each sheet, for printing '
              'handouts on less paper. Accepts .pdf only.'),
        first='input', named='<name>_<n>up.pdf', endpoint='/api/v1/print/nup',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='nup.pdf',
        options={
            'n': _enum((2, 4), 'Pages per sheet.', kind='integer'),
            'paper': PAPER,
        },
        required=('n',),
        form=lambda args: {'n': args.get('n'), 'paper': _paper(args)},
        action=lambda args, names: f'Put {args.get("n")} pages on each {_paper(args)} sheet',
    ),
    ToolSpec(
        name='docist_watermark', title='Watermark a PDF',
        lead=('Stamp text (e.g. "DRAFT", "CONFIDENTIAL") on every page of a PDF: '
              'diagonally across the centre, or as a header or footer line. Accepts .pdf '
              'only.'),
        first='input', named='<name>-watermarked.pdf', endpoint='/api/v1/watermark',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='watermarked.pdf',
        options={
            'text': {'type': 'string', 'minLength': 1, 'description': 'The watermark text.'},
            'position': _enum(('center', 'header', 'footer'),
                              '"center" is large and rotated; "header" and "footer" are a '
                              'level line.', 'center'),
            'opacity': {'type': 'number', 'minimum': 0, 'maximum': 1, 'default': 0.15,
                        'description': '0 (invisible) to 1 (solid).'},
            'font_size': _font_size(48),
            'rotation': {'type': 'number', 'default': 45,
                         'description': 'Degrees counter-clockwise, used by "center" only.'},
        },
        required=('text',),
        form=lambda args: {'text': args.get('text'),
                           'position': args.get('position', 'center'),
                           'opacity': args.get('opacity', 0.15),
                           'font_size': args.get('font_size', 48),
                           'rotation': args.get('rotation', 45)},
        action=lambda args, names: f'Watermarked with "{args.get("text")}"',
    ),
    ToolSpec(
        name='docist_header_footer', title='Add header and footer text to a PDF',
        lead=('Stamp text into any of six margin slots on every page (left, centre and '
              'right of the header and of the footer), with {page} and {pages} filled in '
              'per page, e.g. "Page {page} of {pages}". At least one slot needs text. '
              'Accepts .pdf only.'),
        first='input', named='<name>-stamped.pdf', endpoint='/api/v1/stamp/header-footer',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='stamped.pdf',
        options={
            'header_left': _slot('top left'),
            'header_center': _slot('top centre'),
            'header_right': _slot('top right'),
            'footer_left': _slot('bottom left'),
            'footer_center': _slot('bottom centre'),
            'footer_right': _slot('bottom right'),
            'font_size': _font_size(9),
            'color': _color('#444444'),
            'margin': {'type': 'number', 'default': 36,
                       'description': 'Distance from the page edges, in points.'},
        },
        form=_header_footer_form,
        action=lambda args, names: 'Added header and footer text',
        check=_check_header_footer,
    ),
    ToolSpec(
        name='docist_bates_numbers', title='Bates-number the pages of a PDF',
        lead=('Stamp a unique, increasing label on every page: a prefix and a zero-padded '
              'counter, e.g. ACME000001, ACME000002, the way legal teams label documents. '
              'Accepts .pdf only.'),
        first='input', named='<name>-bates.pdf', endpoint='/api/v1/stamp/bates',
        field='file', files=ONE, pdf_only=True, file_help='', fallback='bates.pdf',
        options={
            'prefix': {'type': 'string', 'default': '',
                       'description': 'Text before the number, e.g. "ACME".'},
            'start': _int('The first page\'s number.', 1, 0),
            'digits': _int('The number is zero-padded to this many digits.', 6, 3, 10),
            'position': _enum(('bottom-right', 'bottom-left', 'top-right', 'top-left'),
                              'The page corner the label goes in.', 'bottom-right'),
            'font_size': _font_size(9),
            'color': _color('#000000'),
        },
        form=lambda args: {'prefix': args.get('prefix', ''), 'start': args.get('start', 1),
                           'digits': args.get('digits', 6),
                           'position': args.get('position', 'bottom-right'),
                           'font_size': args.get('font_size', 9),
                           'color': args.get('color', '#000000')},
        action=lambda args, names: 'Added Bates numbers',
    ),
)

BY_NAME = {spec.name: spec for spec in TOOLS}

OUTPUT_NAME = {'type': ['string', 'null'], 'default': None, 'description': (
    'Optional file name for the result, e.g. "application-packet.pdf". A plain name, '
    'not a path.')}

MAX_REMOTE_FILES = 20


def description(spec, mode):
    """The tool's description for the ``mode`` server.

    It states no size limit: the limit depends on the account and the
    endpoint, and the server's answer says when a file is too large.
    """
    unless = ' unless output_name is given' if spec.has_output_name else ''
    where = _WHERE[mode].format(first=spec.first, named=spec.named, unless=unless)
    return f'{spec.lead} {where}'


def file_parameter(spec, mode):
    """``(name, schema)`` of the tool's file parameter for the ``mode`` server."""
    if spec.files not in FILE_ROLES:
        raise ValueError(f'{spec.name}: unknown file role {spec.files!r}')
    if spec.files == ITEMS:
        return 'sections', _sections_schema(mode, spec.file_help)
    if mode == LOCAL:
        if spec.files == MANY:
            return 'paths', {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
                             'description': 'Absolute paths of the files to merge, '
                                            + spec.file_help}
        what = 'a local .pdf file' if spec.pdf_only else 'a local file'
        return 'path', {'type': 'string', 'description': f'Absolute path to {what}.'}
    if spec.files == MANY:
        return 'file_ids', {
            'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
            'maxItems': MAX_REMOTE_FILES,
            'description': ('Ids of Docist files to merge (from docist_list_files or an '
                            'earlier result), ' + spec.file_help)}
    what = 'a .pdf file' if spec.pdf_only else 'a file'
    return 'file_id', {'type': 'string', 'description': (
        f'Id of {what} in Docist (from docist_list_files or an earlier result).')}


def input_schema(spec, mode):
    """The tool's full ``inputSchema`` for the ``mode`` server."""
    file_name, file_schema = file_parameter(spec, mode)
    properties = {file_name: file_schema}
    if spec.has_output_name:
        properties['output_name'] = OUTPUT_NAME
    properties.update(spec.options)
    return {'type': 'object', 'properties': properties,
            'required': [file_name, *spec.required], 'additionalProperties': False}


def output_name(requested, server_name):
    """The caller's ``output_name`` with the server's extension, or the server's name."""
    if not requested or not str(requested).strip():
        return server_name
    requested = os.path.basename(str(requested).strip().replace('\\', '/'))
    server_ext = os.path.splitext(server_name)[1]
    stem, ext = os.path.splitext(requested)
    if server_ext and ext.lower() != server_ext.lower():
        requested = (stem if ext else requested) + server_ext
    return requested


def fallback_name(spec, args):
    """The result's name when the server sends none."""
    if spec.name == 'docist_convert':
        return 'converted' + target_ext(args.get('target'))
    return spec.fallback


def prepare(spec, args, names, formats):
    """Check a call and return ``(form data, action text)`` for the API.

    ``names`` are the input files' names (paths or display names: only the
    extension and base name are read); for an items tool, the upload name of
    each file item, in packet order (see :func:`item_files` and
    :func:`unique_names`), since its form names the uploads. ``formats`` returns the server's
    ``/api/v1/formats`` document and is called only when a check needs it.
    The tool's fixed fields are added to the form last, so no argument can
    change them. Raises :class:`InputError` for a call that cannot work.
    """
    if spec.pdf_only:
        for name in names:
            check_type(name, PDF_ONLY, spec.name.removeprefix('docist_').replace('_', ' '))
    if spec.check is not None:
        spec.check(args, names, formats)
    data = _packet_form(args, names) if spec.files == ITEMS else spec.form(args)
    return {**data, **spec.fixed}, spec.action(args, names)


# -- argument validation (the remote server has no pydantic) ------------------------
_TYPES = {'string': str, 'boolean': bool, 'array': list, 'object': dict,
          'null': type(None)}


def _type_ok(value, kind):
    if kind == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[kind])


def _check_value(name, value, schema):
    kinds = schema.get('type')
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if not any(_type_ok(value, kind) for kind in kinds):
        raise InputError(f'{name} must be {" or ".join(kinds)}.')
    if value is None:
        return
    if 'enum' in schema and value not in schema['enum']:
        raise InputError(f'{name} must be one of: {", ".join(map(str, schema["enum"]))}.')
    if 'minimum' in schema and value < schema['minimum']:
        raise InputError(f'{name} must be at least {schema["minimum"]}.')
    if 'maximum' in schema and value > schema['maximum']:
        raise InputError(f'{name} must be at most {schema["maximum"]}.')
    if 'exclusiveMinimum' in schema and value <= schema['exclusiveMinimum']:
        raise InputError(f'{name} must be more than {schema["exclusiveMinimum"]}.')
    if isinstance(value, str) and len(value) < schema.get('minLength', 0):
        raise InputError(f'{name} must not be empty.')
    if isinstance(value, str) and 'pattern' in schema and not re.search(schema['pattern'],
                                                                         value):
        raise InputError(f'{name} is not in the expected form: {schema["description"]}')
    if isinstance(value, list):
        if len(value) < schema.get('minItems', 0):
            raise InputError(f'{name} needs at least {schema["minItems"]} item(s).')
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            raise InputError(f'{name} takes at most {schema["maxItems"]} items.')
        for index, item in enumerate(value):
            label = f'{name}[{index}]' if isinstance(item, dict) else f'each of {name}'
            _check_value(label, item, schema.get('items', {}))
    if isinstance(value, dict):
        properties = schema.get('properties', {})
        if schema.get('additionalProperties') is False:
            unknown = sorted(set(value) - set(properties))
            if unknown:
                raise InputError(f'{name} has unknown key(s): {", ".join(unknown)}.')
        for key in schema.get('required', []):
            if key not in value:
                raise InputError(f'{name} needs {key}.')
        for key, item in value.items():
            if key in properties:
                _check_value(f'{name}.{key}', item, properties[key])


def validate_arguments(schema, args):
    """InputError unless ``args`` fits ``schema`` (the subset this catalog uses)."""
    if not isinstance(args, dict):
        raise InputError('arguments must be an object.')
    properties = schema['properties']
    unknown = sorted(set(args) - set(properties))
    if unknown:
        raise InputError(f'Unknown argument(s): {", ".join(unknown)}.')
    for name in schema.get('required', []):
        if name not in args:
            raise InputError(f'Missing required argument: {name}.')
    for name, value in args.items():
        _check_value(name, value, properties[name])
