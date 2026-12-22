"""Print-prep imposition: N-up (2/4 pages per sheet) and saddle-stitch booklets.

Pure PDF-processing functions with no Flask dependency, built on pypdf. Every
source page is scaled *preserving its aspect ratio* and centered inside its
target slot; empty slots are left blank (nothing is merged onto them).

Page indices used internally are 0-based. Geometry uses PDF points (1/72").

Sheet sizes
-----------
The sheet is the chosen paper (``paper='letter'`` or ``'a4'``, a key of
:data:`converters.options.PAPER_SIZES`):

* Letter portrait  : 612 x 792       A4 portrait  : 595.276 x 841.89
* Letter landscape : 792 x 612       A4 landscape : 841.89 x 595.276

2-up   -> one *landscape* sheet, two slots side by side (half the sheet each).
4-up   -> one *portrait*  sheet, a 2x2 grid (a quarter each), filled in
          reading order: left-right, top-bottom.
booklet-> *landscape* 2-up sheets ordered as a saddle-stitch signature
          so that printing duplex (flip on short edge) and folding in half
          yields correct reading order.
"""
from pypdf import PdfReader, PdfWriter, Transformation

from converters.options import DEFAULT_PAPER, PAPER_SIZES

# Letter geometry (PDF points), kept for callers that name it.
LETTER_PORTRAIT = PAPER_SIZES['letter']
LETTER_LANDSCAPE = (LETTER_PORTRAIT[1], LETTER_PORTRAIT[0])


def sheet_size(paper=DEFAULT_PAPER, landscape=False):
    """``(width, height)`` of the sheet for ``paper``. Raises ``ValueError`` if unknown."""
    try:
        w, h = PAPER_SIZES[paper]
    except KeyError:
        raise ValueError("Paper must be letter or a4.") from None
    return (h, w) if landscape else (w, h)


def booklet_page_order(page_count):
    """Return the saddle-stitch sheet sequence for ``page_count`` source pages.

    ``page_count`` is the number of *real* source pages. It is padded up to the
    next multiple of 4 internally (a booklet always has a multiple of 4 pages so
    it folds cleanly). The result is a list of ``(left, right)`` tuples — one per
    2-up landscape sheet — using 0-based source-page indices. A slot that falls
    on a padding page is ``None`` (a blank).

    The order interleaves the outer and inner pairs the way a folded signature
    stacks. For an 8-page doc the 1-based pairs are::

        (8, 1), (2, 7), (6, 3), (4, 5)

    i.e. front(8,1) back(2,7) front(6,3) back(4,5). Printed duplex (flip on the
    short edge) and folded in half, the pages read 1..8 in order.

    The number of sheets returned is ``padded / 2``.
    """
    if page_count is None or page_count < 1:
        raise ValueError("A booklet needs at least one page.")

    padded = page_count + (-page_count % 4)  # round up to a multiple of 4

    def idx(one_based):
        """1-based page number -> 0-based index, or None if it is padding."""
        return one_based - 1 if one_based <= page_count else None

    pairs = []
    lo, hi = 1, padded
    flip = False
    while lo < hi:
        # Alternate which side the outer/inner page lands on so the folded
        # signature reads correctly: (hi, lo), (lo, hi), (hi, lo), ...
        left, right = (lo, hi) if flip else (hi, lo)
        pairs.append((idx(left), idx(right)))
        lo += 1
        hi -= 1
        flip = not flip
    return pairs


def _place(sheet_page, src_page, x, y, w, h):
    """Scale ``src_page`` to fit the ``(x, y, w, h)`` slot and merge it centered.

    The page is placed as a viewer shows it: its crop box (the visible area,
    which pypdf also clips the merged content to) is what is fitted, turned by
    the page's own ``/Rotate``. Aspect ratio is preserved. ``sheet_page`` is
    mutated in place (it must already belong to a ``PdfWriter``);
    ``src_page`` is left untouched -- the placement matrix is handed to
    :meth:`PageObject.merge_transformed_page` rather than baked into the
    source page. The box origin is normalized to (0, 0) first, so pages
    whose box is offset still land correctly.
    """
    box = src_page.cropbox
    llx, lly = float(box.left), float(box.bottom)
    box_w, box_h = float(box.width), float(box.height)
    if box_w <= 0 or box_h <= 0:
        return

    # /Rotate turns the page clockwise for display: rotate the content the
    # same way (pypdf's rotate is counter-clockwise) and move it back into
    # the first quadrant.
    rotation = (src_page.rotation or 0) % 360
    transform = Transformation().translate(-llx, -lly)
    if rotation == 90:
        transform = transform.rotate(-90).translate(0, box_w)
    elif rotation == 180:
        transform = transform.rotate(180).translate(box_w, box_h)
    elif rotation == 270:
        transform = transform.rotate(90).translate(box_h, 0)
    if rotation in (90, 270):
        src_w, src_h = box_h, box_w
    else:
        src_w, src_h = box_w, box_h

    scale = min(w / src_w, h / src_h)
    # Center the scaled page within the slot.
    tx = x + (w - src_w * scale) / 2.0
    ty = y + (h - src_h * scale) / 2.0

    transform = transform.scale(scale).translate(tx, ty)
    sheet_page.merge_transformed_page(src_page, transform)


def nup_pdf(input_path, output_path, n=2, paper=DEFAULT_PAPER):
    """Impose ``n`` source pages per sheet (N-up) and write ``output_path``.

    ``n`` must be 2 or 4.

    * ``n == 2``: *landscape* sheet of ``paper`` (792 x 612 for Letter); two
      source pages side by side, left then right.
    * ``n == 4``: *portrait* sheet of ``paper`` (612 x 792 for Letter); a 2x2
      grid filled left-right, top-bottom.

    Each source page is scaled to fit its slot preserving aspect ratio and
    centered. The final sheet's leftover slots stay blank. Returns
    ``output_path``.
    """
    if n not in (2, 4):
        raise ValueError("N-up supports only 2 or 4 pages per sheet.")
    landscape_sheet = sheet_size(paper, landscape=True)
    portrait_sheet = sheet_size(paper)

    reader = PdfReader(input_path)
    page_count = len(reader.pages)
    if page_count < 1:
        raise ValueError("The PDF has no pages to impose.")

    if n == 2:
        sheet_w, sheet_h = landscape_sheet
        # Two slots side by side.
        slots = [
            (0.0, 0.0, sheet_w / 2.0, sheet_h),
            (sheet_w / 2.0, 0.0, sheet_w / 2.0, sheet_h),
        ]
    else:  # n == 4
        sheet_w, sheet_h = portrait_sheet
        cw, ch = sheet_w / 2.0, sheet_h / 2.0
        # Reading order: top-left, top-right, bottom-left, bottom-right.
        # Row 0 is the TOP half (higher y) since PDF y grows upward.
        slots = [
            (0.0, ch, cw, ch),   # top-left
            (cw, ch, cw, ch),    # top-right
            (0.0, 0.0, cw, ch),  # bottom-left
            (cw, 0.0, cw, ch),   # bottom-right
        ]

    writer = PdfWriter()
    for start in range(0, page_count, n):
        # Add the blank sheet to the writer up front: pypdf only supports
        # merging onto pages that already belong to a writer.
        sheet = writer.add_blank_page(width=sheet_w, height=sheet_h)
        for slot_i in range(n):
            src_i = start + slot_i
            if src_i >= page_count:
                break  # leftover slots stay blank
            src_page = reader.pages[src_i]
            x, y, w, h = slots[slot_i]
            _place(sheet, src_page, x, y, w, h)

    with open(output_path, "wb") as fh:
        writer.write(fh)
    return output_path


def booklet_pdf(input_path, output_path, paper=DEFAULT_PAPER):
    """Impose ``input_path`` as a saddle-stitch booklet, writing ``output_path``.

    The input is padded to a multiple of 4 with blank pages, then emitted as
    2-up *landscape* sheets of ``paper`` in signature order (see
    :func:`booklet_page_order`). Print the result duplex, flip on the short
    edge, and fold in half to get a correctly ordered booklet. Returns
    ``output_path``.
    """
    sheet_w, sheet_h = sheet_size(paper, landscape=True)
    reader = PdfReader(input_path)
    page_count = len(reader.pages)
    if page_count < 1:
        raise ValueError("The PDF has no pages to impose.")

    left_slot = (0.0, 0.0, sheet_w / 2.0, sheet_h)
    right_slot = (sheet_w / 2.0, 0.0, sheet_w / 2.0, sheet_h)

    writer = PdfWriter()
    for left_idx, right_idx in booklet_page_order(page_count):
        sheet = writer.add_blank_page(width=sheet_w, height=sheet_h)
        if left_idx is not None:
            _place(sheet, reader.pages[left_idx], *left_slot)
        if right_idx is not None:
            _place(sheet, reader.pages[right_idx], *right_slot)

    with open(output_path, "wb") as fh:
        writer.write(fh)
    return output_path
