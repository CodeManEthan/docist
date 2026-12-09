"""Landing pages for common conversions: /convert/heic-to-jpg and the like.

Each entry below names a conversion people search for, the source extensions
it covers, one target extension, and the page's words. The transforms
registry decides which entries become pages: an entry is served only for the
source extensions the registry can actually turn into its target, and an
entry with none left is not served at all (its URL answers 404 and it stays
out of the sitemap). Adding a page means adding an entry here; removing a
transform removes the pages that depended on it.

Words stay factual: what the conversion does in Docist and what to expect
from the output, nothing about speed, quality or other tools.
"""
from transforms import get_transform, uses_ocr
from transforms.ocr_text import IMAGE_FORMATS

# (slug, sources, target, name of the source, name of the target, explanation)
_ENTRIES = [
    ('heic-to-jpg', ('.heic', '.heif'), '.jpg', 'HEIC', 'JPG',
     'Turn an iPhone or iPad HEIC photo into a JPG. HEIC is the format those '
     'devices save photos in by default, and some programs and websites '
     'cannot open it; JPG is widely supported. Transparency, if any, is '
     'flattened onto white, since JPG has none.'),
    ('heic-to-png', ('.heic', '.heif'), '.png', 'HEIC', 'PNG',
     'Turn an iPhone or iPad HEIC photo into a PNG, a lossless format that '
     'image editors and browsers open without extra software.'),
    ('png-to-jpg', ('.png',), '.jpg', 'PNG', 'JPG',
     'Save a PNG image as a JPG. JPG has no transparency, so transparent '
     'areas of the PNG become white.'),
    ('jpg-to-png', ('.jpg', '.jpeg'), '.png', 'JPG', 'PNG',
     'Save a JPG or JPEG photo as a PNG image.'),
    ('webp-to-jpg', ('.webp',), '.jpg', 'WebP', 'JPG',
     'Save a WebP image, the format many websites serve, as a JPG. '
     'Transparent areas become white.'),
    ('webp-to-png', ('.webp',), '.png', 'WebP', 'PNG',
     'Convert a WebP image to PNG, keeping its transparency.'),
    ('jpg-to-pdf', ('.jpg', '.jpeg'), '.pdf', 'JPG', 'PDF',
     'Put a JPG image on a PDF page, centred on Letter or A4 paper. To '
     'combine several images into one PDF, use Merge instead.'),
    ('png-to-pdf', ('.png',), '.pdf', 'PNG', 'PDF',
     'Put a PNG image on a PDF page, centred on Letter or A4 paper. To '
     'combine several images into one PDF, use Merge instead.'),
    ('image-to-pdf', tuple(IMAGE_FORMATS), '.pdf', 'Image', 'PDF',
     'Turn a PNG, JPG, WebP, HEIC, TIFF, GIF or BMP image into a PDF, '
     'centred on Letter or A4 paper. A multi-frame TIFF or GIF becomes one '
     'page per frame.'),
    ('svg-to-png', ('.svg',), '.png', 'SVG', 'PNG',
     'Render an SVG vector drawing to a PNG image. The drawing is laid out '
     'on a PDF page first, so the PNG has the page size you choose.'),
    ('word-to-pdf', ('.docx',), '.pdf', 'Word', 'PDF',
     'Convert a Word document (.docx) to PDF on Letter or A4 pages. For '
     'guests and free accounts the structure (headings, lists, tables) is '
     'kept and Word theme fonts and colours are simplified; paid accounts '
     'get the full Word engine, which keeps the page layout, headers and '
     'footers. '
     'Older .doc files are not supported: save them as .docx first.'),
    ('word-to-markdown', ('.docx',), '.md', 'Word', 'Markdown',
     'Turn a Word document (.docx) into Markdown text, with headings, '
     'lists, links and emphasis written as Markdown.'),
    ('word-to-text', ('.docx',), '.txt', 'Word', 'Text',
     'Pull the plain text out of a Word document (.docx), with no '
     'formatting.'),
    ('markdown-to-pdf', ('.md', '.markdown'), '.pdf', 'Markdown', 'PDF',
     'Render a Markdown file to PDF, with headings, lists, tables, links '
     'and code blocks laid out on Letter or A4 pages.'),
    ('markdown-to-html', ('.md', '.markdown'), '.html', 'Markdown', 'HTML',
     'Turn a Markdown file into an HTML page, with tables and fenced code '
     'blocks.'),
    ('html-to-pdf', ('.html', '.htm'), '.pdf', 'HTML', 'PDF',
     'Render an HTML file to PDF. The page is laid out from the file alone: '
     'external stylesheets, images on other servers and JavaScript are '
     'ignored.'),
    ('html-to-markdown', ('.html', '.htm'), '.md', 'HTML', 'Markdown',
     'Turn an HTML file into Markdown, keeping headings, links, lists and '
     'emphasis.'),
    ('text-to-pdf', ('.txt',), '.pdf', 'Text', 'PDF',
     'Lay out a plain text file on PDF pages in a monospace font, with long '
     'lines wrapped.'),
    ('csv-to-json', ('.csv',), '.json', 'CSV', 'JSON',
     'Turn a CSV file into JSON: one object per row, keyed by the column '
     'names in the first row.'),
    ('json-to-csv', ('.json',), '.csv', 'JSON', 'CSV',
     'Turn a JSON list of objects into a CSV file, one row per object and '
     'one column per key. Values must be flat: nested objects or lists '
     'inside an object are refused.'),
    ('csv-to-excel', ('.csv',), '.xlsx', 'CSV', 'Excel',
     'Turn a CSV file into an Excel workbook (.xlsx) with one sheet.'),
    ('excel-to-csv', ('.xlsx',), '.csv', 'Excel', 'CSV',
     'Save the first sheet of an Excel workbook (.xlsx) as CSV. To keep '
     'every sheet, convert Excel to JSON instead.'),
    ('excel-to-json', ('.xlsx',), '.json', 'Excel', 'JSON',
     'Turn every sheet of an Excel workbook (.xlsx) into JSON: one list '
     'per sheet, one object per row, keyed by the column names in the first '
     'row.'),
    ('excel-to-pdf', ('.xlsx',), '.pdf', 'Excel', 'PDF',
     'Render an Excel workbook (.xlsx) to PDF as tables, one per sheet, '
     'turned landscape for wide sheets.'),
    ('json-to-yaml', ('.json',), '.yaml', 'JSON', 'YAML',
     'Rewrite a JSON file as YAML.'),
    ('yaml-to-json', ('.yaml', '.yml'), '.json', 'YAML', 'JSON',
     'Rewrite a YAML file as JSON.'),
    ('pdf-to-images', ('.pdf',), '.png', 'PDF', 'Images',
     'Turn each page of a PDF into a PNG image (JPG is in the list too). A '
     'one-page PDF gives one image; a longer one gives a .zip with an image '
     'per page. For a choice of resolution, use Export.'),
    ('pdf-to-jpg', ('.pdf',), '.jpg', 'PDF', 'JPG',
     'Turn each page of a PDF into a JPG image. A one-page PDF gives one '
     'image; a longer one gives a .zip with an image per page. For a choice '
     'of resolution, use Export.'),
    ('pdf-to-text', ('.pdf',), '.txt', 'PDF', 'Text',
     "Extract the text a PDF already holds into a .txt file. A scanned PDF "
     "has no text to extract: Export can read it with OCR."),
    ('image-to-text', tuple(IMAGE_FORMATS), '.txt', 'Image', 'Text',
     'Read the text in a photo, screenshot or scanned image into a .txt '
     'file with OCR (Tesseract), in one or two of the languages installed '
     'on this server. To make a scanned PDF searchable, use Page Tools.'),
]


def _first_sentence(text):
    head, dot, _rest = text.partition('. ')
    return head + '.' if dot else text


def _source_label(ext):
    return ext.lstrip('.').upper()


def _build(entry):
    slug, sources, target, src_name, dst_name, explanation = entry
    live = tuple(s for s in sources if get_transform(s, target) is not None)
    if not live:
        return None
    from_to = f'{src_name} to {dst_name}'
    return {
        'slug': slug,
        'name': from_to,
        'sources': live,
        'target': target,
        'heading': f'Convert {from_to}',
        'title': f'{from_to} converter',
        'description': f'Convert {from_to} with Docist. {_first_sentence(explanation)}',
        'explanation': explanation,
        'accept': ','.join(live),
        'source_labels': ', '.join(_source_label(s) for s in live),
        'target_label': _source_label(target),
        'ocr': any(uses_ocr(s, target) for s in live),
    }


def pair_pages():
    """Every served pair page, in list order (a fresh list of dicts)."""
    pages = []
    for entry in _ENTRIES:
        page = _build(entry)
        if page is not None:
            pages.append(page)
    return pages


def pair_page(slug):
    """The served page for ``slug``, or None."""
    for page in pair_pages():
        if page['slug'] == slug:
            return page
    return None
