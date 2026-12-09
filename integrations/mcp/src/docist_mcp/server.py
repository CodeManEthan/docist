"""Docist MCP server: Docist's REST API as tools, over stdio.

Each tool takes local file paths, uploads them to Docist with the person's own
API key, and writes the result next to the first input file (never over an
existing file), returning the output path and a one-line summary.

Configuration comes from the environment:

    DOCIST_BASE_URL       the Docist server (default: the public site)
    DOCIST_API_KEY        an API key from the server's /account page
    DOCIST_TIMEOUT        seconds to wait for one call (default 180)
    DOCIST_MAX_UPLOAD_MB  refuse uploads bigger than this before sending
                          (default 50, the server's limit for every plan but
                          paid; a paid account may set 90 for merge/convert)
"""
from __future__ import annotations

import functools
import io
import json
import logging
import os
import zipfile
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .client import DocistClient, DocistError, Settings
from .files import check_type, resolve_inputs, write_beside

log = logging.getLogger('docist_mcp')

PDF_ONLY = frozenset({'.pdf'})

# What the server accepted when this was written. The tools check against the
# server's live /api/v1/formats; these lists are only for the descriptions.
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

INSTRUCTIONS = (
    'Tools for Docist, a document toolkit. Each tool reads local files by absolute '
    'path, sends them to Docist with the configured API key, and writes the result '
    "next to the first input without overwriting anything. Every successful call "
    "uses one operation from the account's daily limit. If a tool reports the daily "
    'limit, tell the person the reset time it gives; do not retry.'
)


class ToolResult(BaseModel):
    output_path: str = Field(description='Absolute path of the file Docist wrote.')
    summary: str = Field(description='One line saying what was done.')


Path = Annotated[str, Field(description='Absolute path to a local file.')]
PdfPath = Annotated[str, Field(description='Absolute path to a local .pdf file.')]
Paper = Annotated[Literal['letter', 'a4'],
                  Field(description='Paper size for pages Docist lays out.')]


class PacketItem(BaseModel):
    path: str | None = Field(default=None, description=(
        'Absolute path to a local file. Leave out for a blank page.'))
    blank: bool = Field(default=False, description='True for one blank page instead of a file.')
    label: str | None = Field(default=None, description=(
        "The file's line in the contents and its bookmark (default: its file name)."))
    pages: str | None = Field(default=None, description=(
        'Only these pages of the file, in this order: 1-based pages and inclusive '
        'ranges, comma-separated, e.g. "1-3,5" or "4,1". Leave out for every page.'))
    rotate: Literal[0, 90, 180, 270] = Field(default=0, description=(
        "Turn this item's pages clockwise by this many degrees."))


class PacketSection(BaseModel):
    title: str = Field(default='', description='Section heading (contents, bookmark, divider).')
    divider: bool = Field(default=False, description=(
        'Open the section with a divider page carrying its title.'))
    items: list[PacketItem] = Field(min_length=1, description='The section\'s files and blank pages, in order.')


def _upload_names(paths: list[str]) -> dict[str, str]:
    """A distinct upload name for each path: its own name, or
    ``name-2.ext`` and so on when two files in different folders share it."""
    names, used = {}, set()
    for path in paths:
        base = os.path.basename(path)
        stem, ext = os.path.splitext(base)
        name, n = base, 1
        while name in used:
            n += 1
            name = f'{stem}-{n}{ext}'
        used.add(name)
        names[path] = name
    return names


def _page_refs(spec: str | None, rotate: int):
    """The packet's page refs for a 1-based ``spec`` like "1-3,5", or None
    for every page (turned when ``rotate`` is set: then the server's page
    count isn't known here, so every page needs ``spec``)."""
    if spec is None or not spec.strip():
        if rotate:
            raise DocistError('To turn pages, also say which pages, e.g. pages "1-4".')
        return None
    refs = []
    for part in spec.replace(' ', '').split(','):
        if not part:
            continue
        first, sep, last = part.partition('-')
        try:
            start = int(first)
            end = int(last) if sep else start
        except ValueError:
            raise DocistError(f'Bad page list "{spec}": use 1-based pages and ranges '
                              'like "1-3,5".') from None
        if start < 1 or end < 1:
            raise DocistError(f'Bad page list "{spec}": pages start at 1.')
        step = 1 if end >= start else -1
        refs.extend({'src': n - 1, 'rot': rotate} for n in range(start, end + step, step))
    if not refs:
        raise DocistError(f'Bad page list "{spec}": name at least one page.')
    return refs


def _human_size(size: int) -> str:
    for unit in ('bytes', 'KB', 'MB'):
        if size < 1024 or unit == 'MB':
            return f'{size} {unit}' if unit == 'bytes' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} MB'  # pragma: no cover


def _output_name(requested: str | None, server_name: str) -> str:
    """The caller's ``output_name`` with the server's extension, or the server's name."""
    if not requested or not requested.strip():
        return server_name
    requested = os.path.basename(requested.strip().replace('\\', '/'))
    server_ext = os.path.splitext(server_name)[1]
    stem, ext = os.path.splitext(requested)
    if server_ext and ext.lower() != server_ext.lower():
        requested = (stem if ext else requested) + server_ext
    return requested


def build_server(settings: Settings | None = None, transport=None) -> MCPServer:
    settings = settings or Settings.from_env()
    client = DocistClient(settings, transport=transport)
    formats_cache: dict = {}

    def formats() -> dict:
        if not formats_cache:
            formats_cache.update(client.formats())
        return formats_cache

    def run(action: str, endpoint: str, inputs: list[str], data: dict,
            field: str = 'file', fallback: str = 'result.pdf',
            output_name: str | None = None, uploads: list[tuple] | None = None) -> ToolResult:
        files = uploads if uploads is not None else [(field, path) for path in inputs]
        result = client.post(endpoint, files, data)
        name = _output_name(output_name, result.filename or fallback)
        out = write_beside(inputs[0], name, fallback, result.content)
        detail = _human_size(len(result.content))
        if result.pages is not None:
            detail = f"{result.pages} page{'' if result.pages == 1 else 's'}, {detail}"
        if out.endswith('.zip'):
            try:
                with zipfile.ZipFile(io.BytesIO(result.content)) as zf:
                    detail = f'{len(zf.namelist())} files, {detail}'
            except zipfile.BadZipFile:
                pass
        summary = f'{action}: wrote {os.path.basename(out)} ({detail}).'
        if result.remaining is not None:
            summary += f' {result.remaining} Docist operations left today.'
        if result.notes:
            summary += ' Note: ' + ' '.join(result.notes)
        return ToolResult(output_path=out, summary=summary)

    def guarded(fn):
        """Turn DocistError into a ToolError the model can read; hide the key."""
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except DocistError as exc:
                raise ToolError(client.scrub(str(exc))) from None
        return wrapper

    server = MCPServer(name='docist', title='Docist', version='0.1.0',
                       instructions=INSTRUCTIONS)
    limit = settings.max_upload_bytes
    writes = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                             idempotentHint=False, openWorldHint=True)

    def tool(name, title, description):
        def register(fn):
            server.add_tool(guarded(fn), name=name, title=title,
                            description=description, annotations=writes)
            return fn
        return register

    # -- merge -------------------------------------------------------------------
    @tool('docist_merge', 'Merge files into one PDF',
          'Merge several files, in the order given, into one PDF (a "packet"). Each '
          f'file may be any of: {MERGE_TYPES}; non-PDF files are converted to PDF '
          'pages first. Adds one bookmark per file and, by default, page numbers. '
          'Use this for "combine/merge/put these into one PDF or packet". The result '
          'is written next to the first file, named <first>-merged.pdf unless '
          'output_name is given. Up to 50 MB in all per call.')
    def docist_merge(
        paths: Annotated[list[str], Field(min_length=1, description=(
            'Absolute paths of the files to merge, in the order their pages should '
            'appear. For interleave, exactly two: the fronts scan then the backs scan.'))],
        output_name: Annotated[str | None, Field(description=(
            'Optional file name for the result, e.g. "application-packet.pdf". '
            'A plain name, not a path; it is written beside the first file.'))] = None,
        page_numbers: Annotated[bool, Field(description='Stamp page numbers on every page.')] = True,
        number_position: Annotated[Literal['bottom-right', 'bottom-center', 'bottom-left'],
                                   Field(description='Where page numbers go.')] = 'bottom-right',
        start_number: Annotated[int, Field(ge=1, description='Number printed on the first page.')] = 1,
        bookmarks: Annotated[bool, Field(description='Add one bookmark per source file.')] = True,
        blank_pages: Annotated[bool, Field(description=(
            'Insert a blank page after any file with an odd page count, so every '
            'file starts on a front side when printed double-sided.'))] = False,
        paper: Paper = 'letter',
        interleave: Annotated[bool, Field(description=(
            'Alternate the pages of exactly two files (fronts and backs of a '
            'one-sided scan): A1, B1, A2, B2, ...'))] = False,
        reverse_second: Annotated[bool, Field(description=(
            'With interleave, take the second file\'s pages in reverse order '
            '(how most scanners output the backs).'))] = True,
    ) -> ToolResult:
        inputs = resolve_inputs(paths, max_bytes=limit)
        if interleave and len(inputs) != 2:
            raise DocistError('Interleave needs exactly two files: the fronts scan '
                              f'and the backs scan (got {len(inputs)}).')
        allowed = set(formats().get('merge_extensions') or [])
        for path in inputs:
            check_type(path, allowed, 'merge')
        data = {'page_numbers': page_numbers, 'number_position': number_position,
                'start_number': start_number, 'bookmarks': bookmarks,
                'blank_pages': blank_pages, 'paper': paper,
                'mode': 'interleave' if interleave else 'standard'}
        if interleave:
            data['reverse_second'] = reverse_second
        noun = 'file' if len(inputs) == 1 else 'files'
        return run(f'Merged {len(inputs)} {noun}', '/api/v1/merge', inputs, data,
                   field='files[]', fallback='merged.pdf', output_name=output_name)

    # -- packet -------------------------------------------------------------------
    @tool('docist_packet', 'Build a packet with a cover, dividers and contents',
          'Build one PDF "packet" the way Docist\'s Packet Builder does: files grouped '
          'into sections, with an optional cover page (title, subtitle, date, note), a '
          'divider page opening any section, an optional contents page whose lines link '
          'to their pages, page numbers and bookmarks. Each item is a file (all its pages, '
          'or only some, optionally turned) or a blank page. Files may be any of: '
          f'{MERGE_TYPES}; one file may appear in several items. Use this instead of '
          'docist_merge when the person wants a cover, sections, dividers, a table of '
          'contents, or pages picked or reordered from inside files. The result is '
          'written next to the first file, named after the cover title unless '
          'output_name is given. Up to 50 MB of files in all per call.')
    def docist_packet(
        sections: Annotated[list[PacketSection], Field(min_length=1, description=(
            'The sections, in order. A packet with no headings is one section with '
            'no title.'))],
        cover_title: Annotated[str | None, Field(description=(
            'Title on a cover page. Give any cover_ field to get a cover.'))] = None,
        cover_subtitle: Annotated[str | None, Field(description='Cover subtitle, e.g. a name.')] = None,
        cover_date: Annotated[str | None, Field(description='Cover date line, as text.')] = None,
        cover_note: Annotated[str | None, Field(description='A short line at the foot of the cover.')] = None,
        contents: Annotated[bool, Field(description=(
            'Add a contents page after the cover listing each section and file with '
            'its page number.'))] = False,
        output_name: Annotated[str | None, Field(description=(
            'Optional file name for the result, e.g. "application-packet.pdf". '
            'A plain name, not a path; it is written beside the first file.'))] = None,
        page_numbers: Annotated[bool, Field(description=(
            'Number the pages, from the first section\'s first page.'))] = True,
        number_position: Annotated[Literal['bottom-right', 'bottom-center', 'bottom-left'],
                                   Field(description='Where page numbers go.')] = 'bottom-right',
        start_number: Annotated[int, Field(ge=1, description='Number printed on the first numbered page.')] = 1,
        bookmarks: Annotated[bool, Field(description='Add bookmarks: one per section, with its files under it.')] = True,
        recto_starts: Annotated[bool, Field(description=(
            'Start every section on a right-hand page for double-sided printing, '
            'adding a blank page where needed.'))] = False,
        paper: Paper = 'letter',
    ) -> ToolResult:
        # One upload per distinct file, under a name no other upload has.
        paths = []
        for section in sections:
            for item in section.items:
                if (item.path is None) == (not item.blank):
                    raise DocistError('Each packet item is either a file (path) or a blank '
                                      'page (blank: true), not both or neither.')
                if item.path is not None:
                    paths.append(item.path)
        if not paths:
            raise DocistError('A packet needs at least one file.')
        raw_paths = list(dict.fromkeys(paths))
        resolved = resolve_inputs(raw_paths, max_bytes=None)
        inputs = list(dict.fromkeys(resolved))     # two spellings of one file: one upload
        resolve_inputs(inputs, max_bytes=limit)
        allowed = set(formats().get('merge_extensions') or [])
        for path in inputs:
            check_type(path, allowed, 'a packet')
        names = _upload_names(inputs)
        by_raw = {raw: names[path] for raw, path in zip(raw_paths, resolved)}

        packet_sections = []
        for s_index, section in enumerate(sections, 1):
            items = []
            for i_index, item in enumerate(section.items, 1):
                if item.blank:
                    items.append({'id': f'section {s_index} item {i_index} (blank)',
                                  'kind': 'blank'})
                    continue
                name = by_raw[item.path]
                entry = {'id': f'section {s_index} item {i_index} ({name})', 'file': name,
                         'label': (item.label or '').strip() or os.path.basename(item.path)}
                refs = _page_refs(item.pages, item.rotate)
                if refs is not None:
                    entry['pages'] = refs
                items.append(entry)
            packet_sections.append({'title': section.title or '', 'divider': section.divider,
                                    'items': items})
        cover = {k: v for k, v in (('title', cover_title), ('subtitle', cover_subtitle),
                                   ('date', cover_date), ('note', cover_note)) if v}
        description = {
            'cover': cover or None,
            'options': {'paper': paper, 'contents': contents, 'page_numbers': page_numbers,
                        'number_position': number_position, 'start_number': start_number,
                        'bookmarks': bookmarks, 'recto_starts': recto_starts},
            'sections': packet_sections,
        }
        noun = 'file' if len(inputs) == 1 else 'files'
        return run(f'Built a packet of {len(inputs)} {noun}', '/api/v1/packet', inputs,
                   {'packet': json.dumps(description)},
                   uploads=[('files[]', path, names[path]) for path in inputs],
                   fallback='packet.pdf', output_name=output_name)

    # -- convert -------------------------------------------------------------------
    @tool('docist_convert', 'Convert a file to another format',
          'Convert one file to another format. Supported: ' + CONVERT_PAIRS + '. '
          'Formats with no direct route are converted through PDF automatically. '
          'Use this for "turn X into a PDF/PNG/Markdown/CSV..." with one file. The '
          'result is written next to the input (a multi-page PDF to images comes '
          'back as a .zip of pages). Max 50 MB.')
    def docist_convert(
        path: Path,
        target: Annotated[str, Field(description=(
            'Target format as an extension, e.g. ".pdf", ".png", "md", ".xlsx".'))],
        paper: Paper = 'letter',
        language: Annotated[str, Field(description=(
            'OCR language(s) for image-to-text, as Tesseract codes joined with "+", '
            'e.g. "eng" or "eng+spa". Ignored for other conversions.'))] = 'eng',
    ) -> ToolResult:
        inputs = resolve_inputs([path], max_bytes=limit)
        ext = os.path.splitext(inputs[0])[1].lower()
        target_ext = target.strip().lower()
        if target_ext and not target_ext.startswith('.'):
            target_ext = '.' + target_ext
        info = formats()
        check_type(inputs[0], set(info.get('convert_sources') or []), 'convert')
        targets = (info.get('convert_matrix') or {}).get(ext, [])
        if target_ext not in targets:
            raise DocistError(f"Docist can't convert {ext} to {target_ext or '(no target)'}. "
                              f"Targets for {ext}: {', '.join(targets) or 'none'}.")
        return run(f'Converted {os.path.basename(inputs[0])} to {target_ext}',
                   '/api/v1/convert', inputs,
                   {'target': target_ext, 'paper': paper, 'language': language},
                   fallback='converted' + target_ext)

    # -- extract pages -------------------------------------------------------------------
    @tool('docist_extract_pages', 'Extract pages from a PDF',
          'Make a new PDF containing only some pages of a PDF, in document order. '
          'Accepts .pdf only (convert other files first). Use this for "pull out '
          'pages 2-5" or "just the first page". Written next to the input as '
          '<name>_extracted.pdf. Max 50 MB.')
    def docist_extract_pages(
        path: PdfPath,
        ranges: Annotated[str, Field(description=(
            '1-based pages and inclusive ranges, comma-separated, e.g. "1-3,5,8-10".'))],
    ) -> ToolResult:
        inputs = resolve_inputs([path], PDF_ONLY, 'extract pages', limit)
        return run(f'Extracted pages {ranges.strip()}', '/api/v1/pages/extract', inputs,
                   {'ranges': ranges}, fallback='extracted.pdf')

    # -- extract text -------------------------------------------------------------------
    @tool('docist_extract_text', 'Extract the text of a PDF',
          "Get a PDF's text as a UTF-8 .txt file, with a '--- Page N ---' line before "
          'each page. Accepts .pdf only. With ocr_fallback, pages that have no text '
          'layer (scans) are read by OCR. Use this to read or quote a PDF\'s contents. '
          'Written next to the input as <name>.txt. Max 50 MB.')
    def docist_extract_text(
        path: PdfPath,
        ocr_fallback: Annotated[bool, Field(description=(
            'OCR pages that have no text layer (scanned pages).'))] = False,
        language: Annotated[str, Field(description=(
            'OCR language(s) when ocr_fallback is on, e.g. "eng" or "eng+fra".'))] = 'eng',
    ) -> ToolResult:
        inputs = resolve_inputs([path], PDF_ONLY, 'extract text', limit)
        data = {'operation': 'text', 'ocr_fallback': ocr_fallback}
        if ocr_fallback:
            data['language'] = language
        return run('Extracted text', '/api/v1/export', inputs, data, fallback='text.txt')

    # -- split -------------------------------------------------------------------
    @tool('docist_split', 'Split a PDF into parts',
          'Split one PDF into several PDFs, returned together as one .zip. Either '
          'every N pages (mode "every_n", value "2") or by explicit ranges, one part '
          'per range (mode "ranges", value "1-3;4-6;7"). Accepts .pdf only. Written '
          'next to the input as <name>_split.zip. Max 50 MB.')
    def docist_split(
        path: PdfPath,
        mode: Annotated[Literal['every_n', 'ranges'], Field(description=(
            '"every_n": equal parts of N pages. "ranges": one part per range.'))],
        value: Annotated[str, Field(description=(
            'For every_n, the pages per part, e.g. "2". For ranges, ";"-separated '
            'range specs, e.g. "1-2;3-5;6".'))],
    ) -> ToolResult:
        inputs = resolve_inputs([path], PDF_ONLY, 'split', limit)
        return run('Split the PDF', '/api/v1/pages/split', inputs,
                   {'mode': mode, 'value': value}, fallback='split.zip')

    # -- OCR -------------------------------------------------------------------
    @tool('docist_ocr', 'Make a scanned PDF searchable',
          'Add an invisible OCR text layer to a scanned PDF so its text can be '
          'searched, selected and copied; pages that already have text are left '
          'alone unless force is set. Accepts .pdf only (for an image, convert it to '
          '.pdf first, or convert it to .txt to just read it). Written next to the '
          'input as <name>_searchable.pdf. Max 50 MB.')
    def docist_ocr(
        path: PdfPath,
        language: Annotated[str, Field(description=(
            'Tesseract language code(s) joined with "+", e.g. "eng", "deu", '
            '"eng+spa" (at most two by default).'))] = 'eng',
        deskew: Annotated[bool, Field(description='Straighten crooked scans first.')] = False,
        force: Annotated[bool, Field(description='Re-OCR pages that already have text.')] = False,
    ) -> ToolResult:
        inputs = resolve_inputs([path], PDF_ONLY, 'OCR', limit)
        return run(f'Made searchable ({language})', '/api/v1/pages/ocr', inputs,
                   {'language': language, 'deskew': deskew, 'force': force},
                   fallback='searchable.pdf')

    # -- booklet -------------------------------------------------------------------
    @tool('docist_booklet', 'Lay out a PDF as a booklet',
          'Impose a PDF as a saddle-stitch booklet: two pages per sheet side, padded '
          'to a multiple of 4, ordered so that printing double-sided (flip on the '
          'short edge) and folding the stack in half reads in order. Accepts .pdf '
          'only. Written next to the input as <name>_booklet.pdf. Max 50 MB.')
    def docist_booklet(path: PdfPath, paper: Paper = 'letter') -> ToolResult:
        inputs = resolve_inputs([path], PDF_ONLY, 'booklet', limit)
        return run(f'Made a {paper} booklet', '/api/v1/print/booklet', inputs,
                   {'paper': paper}, fallback='booklet.pdf')

    # -- watermark -------------------------------------------------------------------
    @tool('docist_watermark', 'Watermark a PDF',
          'Stamp text (e.g. "DRAFT", "CONFIDENTIAL") on every page of a PDF: '
          'diagonally across the centre, or as a header or footer line. Accepts .pdf '
          'only. Written next to the input as <name>-watermarked.pdf. Max 50 MB.')
    def docist_watermark(
        path: PdfPath,
        text: Annotated[str, Field(min_length=1, description='The watermark text.')],
        position: Annotated[Literal['center', 'header', 'footer'], Field(description=(
            '"center" is large and rotated; "header" and "footer" are a level line.'))] = 'center',
        opacity: Annotated[float, Field(ge=0, le=1, description='0 (invisible) to 1 (solid).')] = 0.15,
        font_size: Annotated[float, Field(gt=0, description='Font size in points.')] = 48,
        rotation: Annotated[float, Field(description=(
            'Degrees counter-clockwise, used by "center" only.'))] = 45,
    ) -> ToolResult:
        inputs = resolve_inputs([path], PDF_ONLY, 'watermark', limit)
        return run(f'Watermarked with "{text}"', '/api/v1/watermark', inputs,
                   {'text': text, 'position': position, 'opacity': opacity,
                    'font_size': font_size, 'rotation': rotation},
                   fallback='watermarked.pdf')

    return server


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    build_server().run('stdio')


if __name__ == '__main__':  # pragma: no cover
    main()
