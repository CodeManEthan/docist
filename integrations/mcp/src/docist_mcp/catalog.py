"""The Docist tools: names, descriptions, option schemas and API mapping.

One catalog serves both MCP servers:

  * the local stdio server in this package (``server.py``), whose tools read
    files from the person's disk by path and write results beside them;
  * the remote endpoint inside the Docist app (``mcp_remote/`` in the
    repository), whose tools take the ids of files kept in the person's
    Docist account and return results as owner-only download links.

Both expose the same tool names, titles and option parameters with the same
JSON Schemas, and turn a call into the same ``/api/v1`` form. Only the file
parameter differs, because a remote server cannot read a local path: it is
``paths``/``path`` locally and ``file_ids``/``file_id`` remotely.

This module uses the standard library only. The Docist app loads it by file
path (it does not install this package), so it must not import anything else
from the package.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable

LOCAL = 'local'
REMOTE = 'remote'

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
        'path, sends them to Docist with the configured API key, and writes the result '
        "next to the first input without overwriting anything. Every successful call "
        "uses one operation from the account's daily limit. If a tool reports the daily "
        'limit, tell the person the reset time it gives; do not retry.'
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
    many: bool                # several files (merge) or one
    pdf_only: bool
    file_help: str            # extra words for the file parameter
    options: dict             # option name -> JSON Schema
    required: tuple = ()
    fallback: str = 'result.pdf'
    has_output_name: bool = False
    form: Callable[[dict], dict] = field(default=lambda args: {})
    action: Callable[[dict, list], str] = field(default=lambda args, names: 'Done')
    check: Callable[[dict, list, Callable[[], dict]], None] | None = None


# -- option schemas -------------------------------------------------------------
def _enum(values, description, default=None):
    schema = {'type': 'string', 'enum': list(values), 'description': description}
    if default is not None:
        schema['default'] = default
    return schema


def _bool(description, default):
    return {'type': 'boolean', 'description': description, 'default': default}


PAPER = _enum(('letter', 'a4'), 'Paper size for pages Docist lays out.', 'letter')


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
    data = {'operation': 'text', 'ocr_fallback': args.get('ocr_fallback', False)}
    if data['ocr_fallback']:
        data['language'] = args.get('language', 'eng')
    return data


def _noun(names):
    return 'file' if len(names) == 1 else 'files'


TOOLS = (
    ToolSpec(
        name='docist_merge', title='Merge files into one PDF',
        lead=('Merge several files, in the order given, into one PDF (a "packet"). Each '
              f'file may be any of: {MERGE_TYPES}; non-PDF files are converted to PDF '
              'pages first. Adds one bookmark per file and, by default, page numbers. '
              'Use this for "combine/merge/put these into one PDF or packet".'),
        first='first file', named='<first>-merged.pdf', endpoint='/api/v1/merge',
        field='files[]', many=True, pdf_only=False,
        file_help=('in the order their pages should appear. For interleave, exactly two: '
                   'the fronts scan then the backs scan.'),
        has_output_name=True, fallback='merged.pdf',
        options={
            'page_numbers': _bool('Stamp page numbers on every page.', True),
            'number_position': _enum(('bottom-right', 'bottom-center', 'bottom-left'),
                                     'Where page numbers go.', 'bottom-right'),
            'start_number': {'type': 'integer', 'minimum': 1, 'default': 1,
                             'description': 'Number printed on the first page.'},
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
        name='docist_convert', title='Convert a file to another format',
        lead=('Convert one file to another format. Supported: ' + CONVERT_PAIRS + '. '
              'Formats with no direct route are converted through PDF automatically. '
              'Use this for "turn X into a PDF/PNG/Markdown/CSV..." with one file. A '
              'multi-page PDF to images comes back as a .zip of pages.'),
        first='input', named='<name>.<target>', endpoint='/api/v1/convert',
        field='file', many=False, pdf_only=False, file_help='',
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
        field='file', many=False, pdf_only=True, file_help='', fallback='extracted.pdf',
        options={'ranges': {'type': 'string', 'description': (
            '1-based pages and inclusive ranges, comma-separated, e.g. "1-3,5,8-10".')}},
        required=('ranges',),
        form=lambda args: {'ranges': args.get('ranges')},
        action=lambda args, names: f'Extracted pages {str(args.get("ranges", "")).strip()}',
    ),
    ToolSpec(
        name='docist_extract_text', title='Extract the text of a PDF',
        lead=("Get a PDF's text as a UTF-8 .txt file, with a '--- Page N ---' line before "
              'each page. Accepts .pdf only. With ocr_fallback, pages that have no text '
              "layer (scans) are read by OCR. Use this to read or quote a PDF's contents."),
        first='input', named='<name>.txt', endpoint='/api/v1/export',
        field='file', many=False, pdf_only=True, file_help='', fallback='text.txt',
        options={
            'ocr_fallback': _bool('OCR pages that have no text layer (scanned pages).', False),
            'language': {'type': 'string', 'default': 'eng', 'description': (
                'OCR language(s) when ocr_fallback is on, e.g. "eng" or "eng+fra".')},
        },
        form=_extract_text_form,
        action=lambda args, names: 'Extracted text',
    ),
    ToolSpec(
        name='docist_split', title='Split a PDF into parts',
        lead=('Split one PDF into several PDFs, returned together as one .zip. Either '
              'every N pages (mode "every_n", value "2") or by explicit ranges, one part '
              'per range (mode "ranges", value "1-3;4-6;7"). Accepts .pdf only.'),
        first='input', named='<name>_split.zip', endpoint='/api/v1/pages/split',
        field='file', many=False, pdf_only=True, file_help='', fallback='split.zip',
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
        name='docist_ocr', title='Make a scanned PDF searchable',
        lead=('Add an invisible OCR text layer to a scanned PDF so its text can be '
              'searched, selected and copied; pages that already have text are left '
              'alone unless force is set. Accepts .pdf only (for an image, convert it to '
              '.pdf first, or convert it to .txt to just read it).'),
        first='input', named='<name>_searchable.pdf', endpoint='/api/v1/pages/ocr',
        field='file', many=False, pdf_only=True, file_help='', fallback='searchable.pdf',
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
        name='docist_booklet', title='Lay out a PDF as a booklet',
        lead=('Impose a PDF as a saddle-stitch booklet: two pages per sheet side, padded '
              'to a multiple of 4, ordered so that printing double-sided (flip on the '
              'short edge) and folding the stack in half reads in order. Accepts .pdf '
              'only.'),
        first='input', named='<name>_booklet.pdf', endpoint='/api/v1/print/booklet',
        field='file', many=False, pdf_only=True, file_help='', fallback='booklet.pdf',
        options={'paper': PAPER},
        form=lambda args: {'paper': _paper(args)},
        action=lambda args, names: f'Made a {_paper(args)} booklet',
    ),
    ToolSpec(
        name='docist_watermark', title='Watermark a PDF',
        lead=('Stamp text (e.g. "DRAFT", "CONFIDENTIAL") on every page of a PDF: '
              'diagonally across the centre, or as a header or footer line. Accepts .pdf '
              'only.'),
        first='input', named='<name>-watermarked.pdf', endpoint='/api/v1/watermark',
        field='file', many=False, pdf_only=True, file_help='', fallback='watermarked.pdf',
        options={
            'text': {'type': 'string', 'minLength': 1, 'description': 'The watermark text.'},
            'position': _enum(('center', 'header', 'footer'),
                              '"center" is large and rotated; "header" and "footer" are a '
                              'level line.', 'center'),
            'opacity': {'type': 'number', 'minimum': 0, 'maximum': 1, 'default': 0.15,
                        'description': '0 (invisible) to 1 (solid).'},
            'font_size': {'type': 'number', 'exclusiveMinimum': 0, 'default': 48,
                          'description': 'Font size in points.'},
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
)

BY_NAME = {spec.name: spec for spec in TOOLS}

OUTPUT_NAME = {'type': ['string', 'null'], 'default': None, 'description': (
    'Optional file name for the result, e.g. "application-packet.pdf". A plain name, '
    'not a path.')}

MAX_REMOTE_FILES = 20


def description(spec, mode):
    """The tool's description for the ``mode`` server."""
    unless = ' unless output_name is given' if spec.has_output_name else ''
    where = _WHERE[mode].format(first=spec.first, named=spec.named, unless=unless)
    limit = 'Up to 50 MB in all per call.' if spec.many else 'Max 50 MB.'
    return f'{spec.lead} {where} {limit}'


def file_parameter(spec, mode):
    """``(name, schema)`` of the tool's file parameter for the ``mode`` server."""
    if mode == LOCAL:
        if spec.many:
            return 'paths', {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
                             'description': 'Absolute paths of the files to merge, '
                                            + spec.file_help}
        what = 'a local .pdf file' if spec.pdf_only else 'a local file'
        return 'path', {'type': 'string', 'description': f'Absolute path to {what}.'}
    if spec.many:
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
    extension and base name are read). ``formats`` returns the server's
    ``/api/v1/formats`` document and is called only when a check needs it.
    Raises :class:`InputError` for a call that cannot work.
    """
    if spec.pdf_only:
        for name in names:
            check_type(name, PDF_ONLY, spec.name.removeprefix('docist_').replace('_', ' '))
    if spec.check is not None:
        spec.check(args, names, formats)
    return spec.form(args), spec.action(args, names)


# -- argument validation (the remote server has no pydantic) ------------------------
_TYPES = {'string': str, 'boolean': bool, 'array': list, 'null': type(None)}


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
    if isinstance(value, list):
        if len(value) < schema.get('minItems', 0):
            raise InputError(f'{name} needs at least {schema["minItems"]} item(s).')
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            raise InputError(f'{name} takes at most {schema["maxItems"]} items.')
        for item in value:
            _check_value(f'each of {name}', item, schema.get('items', {}))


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
