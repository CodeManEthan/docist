"""Converter plugin: HTML (.html, .htm) to PDF.

Uses xhtml2pdf (pisa) to render simple, self-contained HTML documents.
JavaScript is ignored, and external resources (remote or local images, CSS,
fonts) are blocked by :mod:`converters.safe_links`; only inline ``data:``
URIs render. This plugin targets straightforward, self-contained documents.

Page size: a document that sets its own (``@page { size: ... }`` anywhere in a
``<style>`` block, ``@media`` included) keeps it. Otherwise Docist adds the
chosen paper to pisa's own default CSS, with the same margin Markdown and
Word get (pisa's own is none, which puts text at the edge of the paper). The
rule is added only when the document has no size, because pisa keeps the first page template it sees, so
a default rule beside a document ``@page`` would override the document.

pisa never wraps a ``<pre>`` line (it has no ``white-space: pre-wrap``), so a
long code line ran off the paper. :func:`wrap_pre` breaks those lines where
the page ends; on the chosen paper it assumes a 10 pt monospace font, the
largest a page's code usually has.
"""
import os
import re

from . import ConversionError, logged_error, upload_name
from .options import paper_css, paper_size
from .safe_links import link_callback

EXTENSIONS = ['.html', '.htm']


def _read_html(input_path):
    """Read an HTML file, trying utf-8 then falling back to latin-1."""
    with open(input_path, 'rb') as fh:
        raw = fh.read()
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('latin-1', errors='replace')


_STYLE_RE = re.compile(r'<style\b[^>]*>(.*?)</style\s*>', re.IGNORECASE | re.DOTALL)
_COMMENT_RE = re.compile(r'/\*.*?\*/', re.DOTALL)
# CSS ignores the SGML comment markers old HTML wraps a stylesheet in, and so
# does pisa. Word's "Save as HTML" writes them.
_CDO_CDC_RE = re.compile(r'<!--|-->')


def _statements(css):
    """Split CSS into ``(prelude, block)`` pairs at one nesting level.

    ``block`` is the text between a statement's matching braces, found by
    counting them, or ``None`` for a statement with no block (a declaration
    or an ``@import``). Quoted strings are skipped whole so a brace inside
    one doesn't count.
    """
    out = []
    i, n = 0, len(css)
    while i < n:
        start = i
        quote = None
        while i < n:
            ch = css[i]
            if quote:
                if ch == '\\':
                    i += 1
                elif ch == quote:
                    quote = None
            elif ch in '"\'':
                quote = ch
            elif ch in '{;}':
                break
            i += 1
        prelude = css[start:i]
        if i >= n or css[i] in ';}':
            if prelude.strip():
                out.append((prelude, None))
            i += 1
            continue
        # css[i] == '{': find its match.
        depth = 0
        body_start = i + 1
        quote = None
        while i < n:
            ch = css[i]
            if quote:
                if ch == '\\':
                    i += 1
                elif ch == quote:
                    quote = None
            elif ch in '"\'':
                quote = ch
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    break
            i += 1
        out.append((prelude, css[body_start:i]))
        i += 1
    return out


def _page_block_sets_size(block):
    """True when an ``@page`` block declares ``size`` itself.

    Nested blocks such as ``@frame`` are skipped; only the block's own
    declarations count, and only a property named exactly ``size``.
    """
    for prelude, nested in _statements(block):
        if nested is not None:
            continue
        name, sep, _value = prelude.partition(':')
        if sep and name.strip().lower() == 'size':
            return True
    return False


def css_sets_page_size(css):
    """True when ``css`` has an ``@page`` rule, at any depth, that sets ``size``."""
    for prelude, block in _statements(css):
        if block is None:
            continue
        head = prelude.strip().lower()
        if head.startswith('@page'):
            if _page_block_sets_size(block):
                return True
        elif head.startswith('@') and css_sets_page_size(block):
            # @media, @supports and the like can hold an @page.
            return True
    return False


def document_sets_page_size(source):
    """True when any ``<style>`` block of the HTML sets its own page size."""
    for match in _STYLE_RE.finditer(source):
        css = _CDO_CDC_RE.sub(' ', _COMMENT_RE.sub('', match.group(1)))
        if css_sets_page_size(css):
            return True
    return False


# Page margin and the code font the chosen paper's ``<pre>`` breaks assume.
_SIDE_MARGIN_PT = 0.9 * 72
_PRE_FONT_PT = 10.0
_PRE_RE = re.compile(r'(<pre\b[^>]*>)(.*?)(</pre\s*>)', re.IGNORECASE | re.DOTALL)
# A tag, an entity, a newline or one character: what a <pre> holds.
_PRE_TOKEN_RE = re.compile(r'<[^>]*>|&#?\w+;|\n|.', re.DOTALL)


def pre_columns(opts, font_pt, side_margin_pt, padding_pt=0.0):
    """How many monospace characters of ``font_pt`` fit across the chosen
    paper inside its side margins and the block's own padding."""
    width = paper_size(opts)[0] - 2 * side_margin_pt - padding_pt
    return max(20, int(width / (0.6 * font_pt)))


def wrap_pre(html, columns):
    """``html`` with every ``<pre>`` line longer than ``columns`` characters
    broken onto more lines. Tags inside the block don't count; an entity
    counts as the one character it stands for."""
    def wrap_block(match):
        out = []
        col = 0
        for token in _PRE_TOKEN_RE.findall(match.group(2)):
            if token == '\n':
                col = 0
            elif len(token) == 1 or not token.startswith('<'):
                if col >= columns:
                    out.append('\n')
                    col = 0
                col += 1
            out.append(token)
        return match.group(1) + ''.join(out) + match.group(3)
    return _PRE_RE.sub(wrap_block, html)


def _default_css(source, opts):
    """pisa's default CSS plus the paper rule, or ``None`` to leave pisa's own.

    ``None`` when the document sets its own size: pisa then uses its own
    default CSS and the document's ``@page``.
    """
    if document_sets_page_size(source):
        return None
    from xhtml2pdf import default
    return default.DEFAULT_CSS + '@page { size: %s; margin: 1in 0.9in; }' % paper_css(opts)


def convert(input_path, output_path, opts=None):
    """Render the HTML file at input_path to a PDF at output_path."""
    try:
        from xhtml2pdf import pisa
    except ImportError as exc:  # pragma: no cover
        raise ConversionError(
            'xhtml2pdf is not available; cannot convert HTML files.'
        ) from exc

    name = upload_name(input_path)
    try:
        source = _read_html(input_path)
    except OSError as exc:
        raise logged_error(
            ConversionError, f"Could not read '{name}'. Try uploading it again.", exc
        ) from exc

    default_css = _default_css(source, opts)
    if default_css is not None:
        # On the chosen paper the width is known; a page of its own size isn't.
        source = wrap_pre(source, pre_columns(opts, _PRE_FONT_PT, _SIDE_MARGIN_PT))

    try:
        with open(output_path, 'wb') as out:
            result = pisa.CreatePDF(
                src=source, dest=out, encoding='utf-8', link_callback=link_callback,
                default_css=default_css,
            )
    except Exception as exc:  # noqa: BLE001 - surface any pisa failure
        raise logged_error(
            ConversionError,
            f"Could not make a PDF from '{name}'. It may use markup the "
            "converter can't handle.", exc
        ) from exc

    # pisa reports trouble via result.err; treat a truthy error count OR an
    # empty/missing output file as a failure.
    produced_output = os.path.exists(output_path) and os.path.getsize(output_path) > 0
    if getattr(result, 'err', 0) or not produced_output:
        raise ConversionError(
            f"xhtml2pdf could not render '{name}' (the file may contain "
            "unsupported markup or no renderable content)."
        )
