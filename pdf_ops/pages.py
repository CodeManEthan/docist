"""Single-PDF page operations: parse ranges, extract, remove, rotate, split.

Pure PDF-processing functions with no Flask dependency, built on pypdf.
Page indices returned/consumed by these helpers are 0-based; the *spec*
strings accepted by :func:`parse_page_ranges` are 1-based inclusive
(the way a human would describe pages).
"""
import math
import os

from pypdf import PdfReader, PdfWriter
from pypdf.errors import FileNotDecryptedError

from pdf_ops import limits

UNREADABLE_MESSAGE = 'Could not read the PDF file.'
PROTECTED_MESSAGE = ("This PDF is password-protected. Remove the password "
                     "first with Unlock on the Watermark & Security page.")


def _pages(count):
    """'1 page', '3 pages'."""
    return f"{count} page{'' if count == 1 else 's'}"


def readable_page_count(path):
    """The page count of the PDF at ``path``, which every tool reads first.

    Raises ``ValueError``: :data:`PROTECTED_MESSAGE` for a PDF that needs a
    password to open, :data:`UNREADABLE_MESSAGE` for one that can't be read.
    A PDF encrypted with an empty open password reads as any other.
    """
    try:
        return len(PdfReader(path).pages)
    except MemoryError:
        raise
    except FileNotDecryptedError:
        raise ValueError(PROTECTED_MESSAGE) from None
    except Exception:
        raise ValueError(UNREADABLE_MESSAGE) from None


def _writer_with(reader, indices):
    """A writer holding ``reader``'s pages at ``indices`` (0-based), in order.

    ``PdfWriter.append`` keeps what belongs to those pages: form fields and
    their values, and the bookmarks that point at them. ``add_page`` alone
    leaves a filled form's answers behind.
    """
    writer = PdfWriter()
    writer.append(reader, pages=list(indices))
    return writer


class TooManyPages(ValueError):
    """A page spec that names more than ``limit`` pages, repeats counted."""

    def __init__(self, limit):
        super().__init__(f"These pages name more than {limit:,} pages.")
        self.limit = limit


def _tokens(spec):
    """The comma-separated tokens of ``spec``, stripped, one at a time.

    Read with ``str.find`` so a long spec is never split into a list.
    """
    text = str(spec)
    start = 0
    while True:
        comma = text.find(",", start)
        stop = len(text) if comma < 0 else comma
        yield text[start:stop].strip()
        if comma < 0:
            return
        start = comma + 1


def _spec_ranges(spec, page_count=None, max_page=None):
    """The 1-based inclusive ``(start, end)`` each token of ``spec`` names,
    one at a time and never expanded.

    The syntax :func:`parse_page_ranges` takes. A page past ``page_count``
    or ``max_page`` (when given) is refused. Raises ``ValueError`` with a
    clear message.
    """
    if spec is None or not str(spec).strip():
        raise ValueError("No page range provided. Try something like '1-3,5,8-10'.")

    def number(text):
        # The length test first, so a page number of thousands of digits
        # is never converted.
        if max_page is not None and (len(text) > len(str(max_page)) or int(text) > max_page):
            raise ValueError(f"Page {text[:12]}{'...' if len(text) > 12 else ''} "
                             f"is past the highest page number allowed ({max_page:,}).")
        return int(text)

    def check(page):
        if page_count is not None and page > page_count:
            raise ValueError(
                f"Page {page} is out of range (the PDF has {_pages(page_count)})."
            )

    for token in _tokens(spec):
        if not token:
            raise ValueError(
                "Empty range segment (check for a stray or doubled comma)."
            )

        if "-" in token:
            parts = token.split("-")
            if len(parts) != 2 or parts[0].strip() == "" or parts[1].strip() == "":
                raise ValueError(f"Invalid page range: '{token}'.")
            start_s, end_s = parts[0].strip(), parts[1].strip()
            if not start_s.isdigit() or not end_s.isdigit():
                raise ValueError(f"Invalid page range: '{token}'.")
            start, end = number(start_s), number(end_s)
            if start < 1 or end < 1:
                raise ValueError("Page numbers start at 1.")
            if start > end:
                raise ValueError(
                    f"Range '{token}' is backwards; start must not exceed end."
                )
            check(end)
            yield start, end
        else:
            if not token.isdigit():
                raise ValueError(f"Invalid page number: '{token}'.")
            page = number(token)
            if page < 1:
                raise ValueError("Page numbers start at 1.")
            check(page)
            yield page, page


def page_spec_size(spec, max_page=None, stop_after=None):
    """How many pages ``spec`` names, repeats counted, worked out from its
    ranges without listing a page: ``"1-3,2"`` is 4.

    Checks the syntax, and that no page is past ``max_page`` when given.
    With ``stop_after`` it stops reading once the count passes it and
    returns that count, so the rest of a long spec is never read. Raises
    ``ValueError``.
    """
    total = 0
    for start, end in _spec_ranges(spec, max_page=max_page):
        total += end - start + 1
        if stop_after is not None and total > stop_after:
            break
    return total


def _spec_pages(spec, page_count=None, max_pages=None):
    """The 1-based pages ``spec`` names, in the order written, repeats kept.

    The syntax :func:`parse_page_ranges` takes. With ``page_count`` None,
    only the syntax is checked; otherwise a page past it is refused too.
    With ``max_pages``, a spec naming more pages than that raises
    :class:`TooManyPages` before the range that passes it is listed.
    Raises ``ValueError`` with a clear message.
    """
    pages = []
    for start, end in _spec_ranges(spec, page_count):
        if max_pages is not None and len(pages) + end - start + 1 > max_pages:
            raise TooManyPages(max_pages)
        pages.extend(range(start, end + 1))
    return pages


def parse_page_ranges(spec, page_count):
    """Parse a page-range spec into a sorted list of unique 0-based indices.

    ``spec`` is a comma-separated list of single pages and inclusive ranges,
    all 1-based, e.g. ``"1-3,5,8-10"``. Whitespace around tokens is ignored.

    Returns a sorted list of distinct 0-based page indices.

    Raises ``ValueError`` with a clear message when the spec is empty, has
    bad syntax, or references a page outside ``1..page_count``.
    """
    if page_count < 1:
        raise ValueError("The PDF has no pages to select.")

    indices = {page - 1 for page in _spec_pages(spec, page_count)}
    if not indices:
        raise ValueError("No pages selected.")

    return sorted(indices)


def page_sequence(spec, page_count, max_pages=None):
    """0-based indices for the pages ``spec`` names, in the order written,
    a page named twice given twice: ``"3,1-2"`` is ``[2, 0, 1]``.

    The same syntax and messages as :func:`parse_page_ranges`, which sorts
    and de-duplicates instead; a page past ``page_count`` is refused. With
    ``max_pages``, a spec naming more pages than that raises
    :class:`TooManyPages` before they are listed. To check a spec without
    a page count, use :func:`page_spec_size`, which lists nothing. Raises
    ``ValueError``.
    """
    return [page - 1 for page in _spec_pages(spec, page_count, max_pages)]


def extract_pages(input_path, output_path, indices):
    """Write a new PDF at ``output_path`` containing only ``indices`` (0-based).

    Pages are emitted in the order given by ``indices``.
    """
    reader = PdfReader(input_path)
    page_count = len(reader.pages)
    if not indices:
        raise ValueError("No pages selected to extract.")
    for idx in indices:
        if idx < 0 or idx >= page_count:
            raise ValueError(
                f"Page index {idx} is out of range (the PDF has {_pages(page_count)})."
            )
    writer = _writer_with(reader, indices)
    with open(output_path, "wb") as fh:
        writer.write(fh)
    return output_path


def remove_pages(input_path, output_path, indices):
    """Write a new PDF at ``output_path`` with ``indices`` (0-based) removed.

    Raises ``ValueError`` if the removal would leave no pages.
    """
    reader = PdfReader(input_path)
    page_count = len(reader.pages)
    remove = set(indices)
    for idx in remove:
        if idx < 0 or idx >= page_count:
            raise ValueError(
                f"Page index {idx} is out of range (the PDF has {_pages(page_count)})."
            )
    keep = [i for i in range(page_count) if i not in remove]
    if not keep:
        raise ValueError("Cannot remove every page — at least one page must remain.")
    writer = _writer_with(reader, keep)
    with open(output_path, "wb") as fh:
        writer.write(fh)
    return output_path


def rotate_pages(input_path, output_path, angle, indices=None):
    """Rotate pages by ``angle`` (90/180/270) and write to ``output_path``.

    ``indices`` (0-based) selects which pages to rotate; ``None`` rotates all
    pages. Rotation is clockwise and cumulative with any existing rotation.
    """
    if angle not in (90, 180, 270):
        raise ValueError("Rotation angle must be one of 90, 180 or 270 degrees.")
    reader = PdfReader(input_path)
    page_count = len(reader.pages)
    if indices is None:
        targets = set(range(page_count))
    else:
        targets = set(indices)
        for idx in targets:
            if idx < 0 or idx >= page_count:
                raise ValueError(
                    f"Page index {idx} is out of range (the PDF has {_pages(page_count)})."
                )
    # A clone keeps the whole document: form, bookmarks, links, metadata.
    writer = PdfWriter(clone_from=reader)
    for i in sorted(targets):
        writer.pages[i].rotate(angle)
    with open(output_path, "wb") as fh:
        writer.write(fh)
    return output_path


def split_pdf(input_path, output_dir, mode, value, opts=None):
    """Split a PDF into multiple files, returning the list of created paths.

    ``mode``:
      * ``"every_n"`` — ``value`` is a positive int; emit consecutive chunks
        of that many pages (the final chunk may be smaller).
      * ``"ranges"`` — ``value`` is a list of range specs (each 1-based, like
        ``"1-3"``); emit one output per spec.

    Output files are named ``<base>_part1.pdf``, ``<base>_part2.pdf``, ...
    inside ``output_dir``. Returns the created file paths in order.

    Limits: more than ``SPLIT_PARTS`` parts is
    refused before any range is parsed (in ``ranges`` mode, before the PDF is
    read too); each part's bytes count against ``RESULT_BYTES`` across the
    split (``opts.written`` when given). Both raise :class:`limits.LimitError`.
    Duplicate ranges stay allowed.
    """
    total = opts if opts is not None else limits.WriteTotal()
    if mode == "ranges" and isinstance(value, (list, tuple)) and len(value) > limits.SPLIT_PARTS:
        raise limits.LimitError(limits.split_message(), kind='split')

    reader = PdfReader(input_path)
    page_count = len(reader.pages)
    base = os.path.splitext(os.path.basename(input_path))[0]

    chunks = []  # each entry is a list of 0-based indices -> one output file
    if mode == "every_n":
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError("'Every N pages' needs a whole number.")
        if n < 1:
            raise ValueError("'Every N pages' must be at least 1.")
        if math.ceil(page_count / n) > limits.SPLIT_PARTS:
            raise limits.LimitError(limits.split_message(), kind='split')
        for start in range(0, page_count, n):
            chunks.append(list(range(start, min(start + n, page_count))))
    elif mode == "ranges":
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError("Provide at least one range to split by.")
        for spec in value:
            chunks.append(parse_page_ranges(spec, page_count))
    else:
        raise ValueError(f"Unknown split mode: '{mode}'.")

    if not chunks:
        raise ValueError("Nothing to split.")

    created = []
    for part_no, idxs in enumerate(chunks, start=1):
        writer = _writer_with(reader, idxs)
        out_path = os.path.join(output_dir, f"{base}_part{part_no}.pdf")
        with open(out_path, "wb") as fh:
            writer.write(fh)
        created.append(out_path)
        limits.charge_written(total, os.path.getsize(out_path))

    return created
