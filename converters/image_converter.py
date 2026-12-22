"""Image converter plugin: turns raster images into PDF pages on the chosen paper.

Handles common raster formats. Each image is normalised to RGB (transparency
is composited onto a white background) and turned the way its EXIF
orientation tag says (a phone photo is often stored on its side), then scaled to fit inside the printable
area of the page (Letter by default, with margins) without upscaling, and centred on a
white page. Multi-frame images (e.g. animated GIFs, multi-page TIFFs) produce
one PDF page per frame.
"""
import io

from PIL import Image, ImageOps, ImageSequence
from pypdf import PdfReader, PdfWriter

from converters import ConversionError, logged_error, upload_name
from converters.options import paper_size
from pdf_ops import limits

EXTENSIONS = ['.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.tiff', '.tif']

# Page geometry in pixels at the working resolution below.
DPI = 150
MARGIN = int(0.5 * DPI)     # 75 px margin on every side


# EXIF tag 274: how a viewer turns the stored pixels to show the photo.
_ORIENTATION = 0x0112


def upright(frame):
    """``frame`` turned the way its EXIF orientation tag says it is shown, or
    ``frame`` itself when it has no such tag (or one that can't be read).

    A phone saves a photo taken upright as landscape pixels plus a tag; every
    viewer applies the tag, so a converter that ignores it gives the visitor
    the photo on its side. The turned copy carries no orientation tag.
    """
    try:
        if frame.getexif().get(_ORIENTATION, 1) in (0, 1):
            return frame
        return ImageOps.exif_transpose(frame)
    except Exception:  # noqa: BLE001 - damaged EXIF: keep the pixels as stored
        return frame


# 16-bit grey (and 32-bit integer) modes, which Pillow's own conversion to
# RGB or L clips at 255: every value above it comes out white.
_DEEP_GREY = {'I;16', 'I;16L', 'I;16B', 'I;16N', 'I'}


def eight_bit(frame):
    """``frame`` as 8-bit grey when it is 16-bit grey, scaled rather than
    clipped, or ``frame`` itself. A 16-bit scan was otherwise a white page."""
    if frame.mode not in _DEEP_GREY:
        return frame
    return frame.convert('I').point(lambda v: v * (1 / 256)).convert('L')


def page_pixels(opts=None):
    """Page ``(width, height)`` in pixels at DPI: 1275 x 1650 for Letter."""
    w_pt, h_pt = paper_size(opts)
    return round(w_pt * DPI / 72), round(h_pt * DPI / 72)


def _has_alpha(frame):
    return frame.mode in ('RGBA', 'LA') or (frame.mode == 'P' and 'transparency' in frame.info)


def _compose_page(frame, page_w, page_h):
    """Fit a single frame onto a centred, white page of ``page_w`` x ``page_h`` px (RGB).

    To bound memory, a frame with transparency is pasted onto the white page
    with its alpha band as the mask, after scaling, instead of building an
    RGBA copy, a white RGBA background and their composite at full size. At
    36 megapixels that is about 309 MiB in the job instead of about 695.
    """
    if _has_alpha(frame):
        img = frame if frame.mode == 'RGBA' else frame.convert('RGBA')
    else:
        img = frame if frame.mode == 'RGB' else frame.convert('RGB')

    # Scale down to fit the printable area; never upscale small images.
    scale = min((page_w - 2 * MARGIN) / img.width,
                (page_h - 2 * MARGIN) / img.height, 1.0)
    if scale < 1.0:
        new_size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
        img = img.resize(new_size, Image.LANCZOS)

    page = Image.new('RGB', (page_w, page_h), (255, 255, 255))
    offset = ((page_w - img.width) // 2, (page_h - img.height) // 2)
    if img.mode == 'RGBA':
        page.paste(img.convert('RGB'), offset, mask=img.getchannel('A'))
    else:
        page.paste(img, offset)
    return page


def _page_pdf(page):
    """One composed page as a one-page PDF (Pillow writes RGB as a JPEG stream)."""
    buf = io.BytesIO()
    page.save(buf, 'PDF', resolution=float(DPI))
    buf.seek(0)
    return buf


def convert(input_path, output_path, opts=None):
    """Convert the image at input_path into a PDF written to output_path.

    One frame at a time, to bound memory: each frame is checked against
    ``FRAME_PIXELS`` after its seek and before it is decoded, composed, saved
    as a one-page PDF and appended to the writer, then dropped. The writer
    holds compressed pages only.
    """
    name = upload_name(input_path)
    try:
        image = Image.open(input_path)
    except Image.DecompressionBombError as exc:
        # Over Pillow's own limit (about 179 MP), before check_frame runs:
        # the same sentence as any image over FRAME_PIXELS.
        raise limits.LimitError(limits.image_message(), kind='frame') from exc
    except Exception as exc:
        raise logged_error(
            ConversionError,
            f"Could not open '{name}' as an image. It may be damaged, or not "
            "the kind of image its name says.", exc) from exc

    writer = PdfWriter()
    count = 0
    try:
        page_w, page_h = page_pixels(opts)
        for frame in ImageSequence.Iterator(image):
            limits.check_frame(frame.width, frame.height)
            page = _compose_page(eight_bit(upright(frame)), page_w, page_h)
            buf = _page_pdf(page)
            del page
            writer.append(PdfReader(buf))
            count += 1
    except limits.LimitError:
        raise
    except Image.DecompressionBombError as exc:
        raise limits.LimitError(limits.image_message(), kind='frame') from exc
    except Exception as exc:
        raise logged_error(
            ConversionError,
            f"Could not read the picture in '{name}'. It may be damaged; try "
            "saving it again from an image editor.", exc) from exc

    if not count:
        raise ConversionError(f"'{name}' contained no frames to convert.")

    try:
        with open(output_path, 'wb') as fh:
            writer.write(fh)
    except Exception as exc:
        raise logged_error(
            ConversionError,
            f"Could not write the PDF for '{name}'. Try again, or try another file.",
            exc) from exc
