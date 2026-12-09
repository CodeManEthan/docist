"""The Packet Builder's API door: ``POST /api/v1/packet``.

The route lives in ``routes/api.py`` (the ``api`` blueprint, so it takes an
API key and is metered and rate-limited like every other ``/api/v1`` POST);
this module holds its work. It builds a packet from the request's own
uploads, in the request's temporary directory, with the same
``packet_pipeline`` the website's build runs. It shares no state with the
website's Packet Builder: nothing is staged, nothing is written to
``OUTPUT_FOLDER``, and ``routes/packet_stage.py`` and
``routes/packet_build.py`` play no part.

One multipart request carries the files (``files[]``) and the packet
description (``packet``, a JSON form field). The description is the
website's packet document with these differences:

  * a file item names an upload by the name it was sent with
    (``{"file": "resume.docx"}``), and ``kind`` defaults to ``file`` when
    ``file`` is given; ``label`` defaults to that name;
  * section and item ids are optional and made up (``s1``, ``i1``, ...)
    around any given;
  * a file item chooses pages with ``pages``, a 1-based range string in the
    syntax ``/api/v1/pages/extract`` takes but kept in the order written
    (``"3,1-2"``), and turns them with ``rotate`` (0, 90, 180, 270). The
    server turns these into the pipeline's 0-based page refs.

The request:

  1. checks, before any file is saved: two uploads with one name, the file
     count, the description's shape and page syntax, that every file item
     names an upload and every upload is used, that the page choices name
     at most 2,000 pages together (counted from the ranges, never listed),
     the request-wide charge for
     files only the free limit bounds, and that Docist can make a PDF from
     each type;
  2. saves each upload in its own folder and checks its content against its
     extension;
  3. in one job, under the request's one render budget: converts each file
     that isn't a PDF on the packet's paper, opens each PDF, checks the
     packet's PDFs against the per-build cap, binds the page choices and
     runs ``packet_pipeline``.

Every refusal is JSON ``{error, code, items}``, with the website's packet
codes plus ``bad_request``; a refusal about one upload adds ``file``, its
name. The PDF comes back in the response body with its page count in
``X-Docist-Pages``.
"""
import json
import logging
import os
import tempfile

from flask import jsonify, request
from werkzeug.utils import secure_filename

from converters import get_converter
from pdf_ops import packet as packet_mod
from pdf_ops.limits import LimitError
from pdf_ops.packet import (VALID_ROTATIONS, PacketError, _check_shape, normalize_options,
                            packet_pipeline)
from pdf_ops.pages import TooManyPages, page_sequence, page_spec_size
from utils.identity import current_user
from utils.render_opts import RenderOptionsError, from_form, notes_header, run_in_job, take_notes
from utils.uploads import charge_uploads, limit_bytes, merge_large_ok, upload_ext
from utils.validation import UploadValidationError, validate_upload

log = logging.getLogger(__name__)

FILES_FIELD = 'files[]'
PACKET_FIELD = 'packet'
PAGES_HEADER = 'X-Docist-Pages'
MAX_FILES = 100
# The website Packet Builder's per-build cap is the tier's limit on its
# stage endpoint: 50 MB free, 90 MB paid.
BUILD_CAP_ENDPOINT = 'packet_stage.stage'
# The highest page number a page choice may name. Far past any PDF a
# packet takes; it keeps a page number from being an unbounded integer.
MAX_PAGE_NUMBER = 1_000_000


class Refused(Exception):
    """A refusal: ``{error, code, items}`` plus any ``extra`` fields."""

    def __init__(self, status, code, error, items=(), **extra):
        super().__init__(error)
        self.status = status
        self.code = code
        self.error = error
        self.items = list(items)
        self.extra = extra

    def response(self):
        body = {'error': self.error, 'code': self.code, 'items': self.items, **self.extra}
        response = jsonify(body)
        response.status_code = self.status
        return response


def _invalid(error, items=()):
    return Refused(400, 'invalid', error, items)


def _bad_request(error):
    return Refused(400, 'bad_request', error)


def build_cap(user):
    """The per-build cap in bytes, the website Packet Builder's."""
    return limit_bytes(user, BUILD_CAP_ENDPOINT)


def shown_name(raw):
    """An upload's name as the description names it: the last path part."""
    name = (raw or '').replace('\\', '/').split('/')[-1].strip()
    return name[:255] or 'file'


# ---------------------------------------------------------------------------
# The description
# ---------------------------------------------------------------------------
def _taken_ids(sections):
    """Every id the description already gives, so the ids made up for the
    rest never collide with one."""
    taken = set()
    for section in sections:
        if isinstance(section, dict):
            taken.add(section.get('id'))
            items = section.get('items')
            for item in items if isinstance(items, list) else ():
                if isinstance(item, dict):
                    taken.add(item.get('id'))
    return taken


def _id_maker(taken, prefix):
    count = 0

    def make():
        nonlocal count
        while True:
            count += 1
            value = f'{prefix}{count}'
            if value not in taken:
                taken.add(value)
                return value
    return make


def page_cap():
    """The most pages a packet may have: the pipeline's cap."""
    return packet_mod.MAX_OUTPUT_PAGES


def _too_many_pages(cap, items=()):
    return Refused(400, 'too_large', f'The page choices name more than {cap:,} pages. '
                                     f'A packet can have at most {cap:,}.',
                   items, limit_pages=cap)


def _page_choice(item):
    """Check a file item's ``pages`` and ``rotate``.

    Returns how many pages ``pages`` names (0 when it is None), or None when
    the choice is bad. ``pages`` is None or a 1-based range string; before
    the file's page count is known only its syntax and size are checked,
    and the count comes from its ranges, without listing a page. Counting
    stops once it passes the packet's page cap.
    """
    rotate = item.get('rotate', 0)
    if not isinstance(rotate, int) or isinstance(rotate, bool) or rotate not in VALID_ROTATIONS:
        return None
    spec = item.get('pages')
    if spec is None:
        return 0
    if not isinstance(spec, str):
        return None
    try:
        return page_spec_size(spec, max_page=MAX_PAGE_NUMBER, stop_after=page_cap())
    except ValueError:
        return None


def describe(raw, names):
    """The packet document for the description ``raw`` (the ``packet`` form
    field) and the uploads' ``names``.

    Returns ``(packet, file_items)``: ``packet`` is the description with ids
    filled in and each file item's ``hash`` a placeholder; ``file_items`` is
    ``[(item, name, pages, rotate)]`` for every file item. Raises
    :class:`Refused`.
    """
    if raw is None:
        raise _bad_request("Send the packet description as a 'packet' form field (JSON).")
    try:
        packet = json.loads(raw)
    except (ValueError, RecursionError):
        raise _invalid('The packet description is not valid JSON.')
    if not isinstance(packet, dict):
        raise _invalid('The packet description must be a JSON object.')

    file_items = []
    unknown = []
    bad_pages = []
    over = []           # items whose page choice alone names too many pages
    chosen = 0          # the pages the page choices name, together
    sections = packet.get('sections')
    if isinstance(sections, list):
        taken = _taken_ids(sections)
        section_id, item_id = _id_maker(taken, 's'), _id_maker(taken, 'i')
        for section in sections:
            if not isinstance(section, dict):
                continue
            if 'id' not in section:
                section['id'] = section_id()
            items = section.get('items')
            for item in items if isinstance(items, list) else ():
                if not isinstance(item, dict):
                    continue
                if 'id' not in item:
                    item['id'] = item_id()
                if 'kind' not in item and 'file' in item:
                    item['kind'] = 'file'
                if item.get('kind') != 'file':
                    continue
                # The pipeline's fields come from this request's files, never
                # the caller: page refs, their page count and the file's key.
                pages, rotate = item.pop('pages', None), item.pop('rotate', 0)
                for field in ('hash', 'key', 'src_pages'):
                    item.pop(field, None)
                # A placeholder, so the shape check below judges the rest of
                # the item; the upload's own token replaces it.
                item['hash'] = 'upload'
                size = _page_choice({'pages': pages, 'rotate': rotate})
                if size is None:
                    bad_pages.append({'id': item['id'], 'code': 'invalid'})
                elif size > page_cap():
                    over.append({'id': item['id'], 'code': 'too_large'})
                else:
                    chosen += size
                name = item.get('file')
                if not (isinstance(name, str) and name in names):
                    unknown.append({'id': item['id'], 'code': 'invalid'})
                    continue
                item.setdefault('label', name)
                file_items.append((item, name, pages, rotate))

    try:
        _check_shape(packet)
        normalize_options(packet.get('options'))
    except PacketError as exc:
        raise _invalid(exc.message, exc.items)
    if unknown:
        raise _invalid('Some file items name no uploaded file. Name each one by the '
                       'filename it was uploaded with, e.g. {"file": "report.pdf"}.',
                       unknown)
    if bad_pages:
        raise _invalid('Some file items have a bad page choice. "pages" is 1-based pages '
                       'and inclusive ranges in the order wanted, e.g. "3,1-2", and '
                       '"rotate" is 0, 90, 180 or 270.', bad_pages)
    if over or chosen > page_cap():
        raise _too_many_pages(page_cap(), over)
    return packet, file_items


def _uploads():
    """``{name: upload}`` for the request's files, by the name each was sent
    with. Raises :class:`Refused` for two uploads with one name or too many
    files."""
    by_name = {}
    for upload in request.files.getlist(FILES_FIELD):
        if not upload or not upload.filename:
            continue
        name = shown_name(upload.filename)
        if name in by_name:
            raise _bad_request(f'Two uploads are named {name}. Give each file its own name.')
        by_name[name] = upload
    if len(by_name) > MAX_FILES:
        raise Refused(400, 'too_large', f'This packet sends {len(by_name)} files. '
                                        f'A packet can use at most {MAX_FILES}.',
                      limit_files=MAX_FILES)
    return by_name


def _check_types(uploads):
    """Refuse the request, before anything is saved, if Docist can't make a
    PDF from one of its files."""
    unsupported = [name for name, upload in uploads.items()
                   if upload_ext(upload) != '.pdf' and get_converter(upload_ext(upload)) is None]
    if unsupported:
        extra = {'file': unsupported[0]} if len(unsupported) == 1 else {}
        raise Refused(400, 'rejected', f"Docist can't make a PDF from {', '.join(unsupported)}. "
                                       'Remove them and try again.', **extra)


def _mb(nbytes):
    value = nbytes / (1024 * 1024)
    return f'{value:.0f}' if value >= 10 else f'{value:.1f}'.rstrip('0').rstrip('.')


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------
def _cant_convert(name):
    return (f'Could not convert {name}. It may be damaged, or not the kind of file '
            'its name says.')


def _open_pdf(path):
    """The page count of the PDF at ``path``; a refusal code for one that
    can't be used."""
    from pypdf import PdfReader
    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(''):
            return None, 'encrypted'
        return len(reader.pages), None
    except MemoryError:
        raise
    except Exception:
        return None, 'unreadable'


_PDF_REFUSALS = {
    'encrypted': '{name} needs a password. Remove the password and send it again.',
    'unreadable': "{name} is damaged and can't be read as a PDF.",
}


def packet_work(packet, sources, file_items, render_opts, cap, out_path):
    """The request's work, run in its job.

    ``sources`` is ``[(name, path, ext)]`` per upload, saved and checked;
    ``file_items`` is :func:`describe`'s. Converts each file that isn't a
    PDF into a folder in the job, counts each PDF's pages, checks the
    packet's PDFs against ``cap`` bytes, gives every file item its upload's
    token and page refs, and builds the packet at ``out_path``.

    Returns ``{'pages': n, 'notes': [...]}`` or ``{'refusal': {...}}``: a
    refusal comes back as a value, since a :class:`PacketError` can't be
    rebuilt by the job's parent. A limit or MemoryError propagates.
    """
    from converters import ConversionError

    scratch = tempfile.mkdtemp(prefix='packet-')    # inside the job directory
    pdfs, counts = {}, {}
    total = 0
    for index, (name, path, ext) in enumerate(sources):
        pdf = path
        if ext != '.pdf':
            pdf = os.path.join(scratch, f'{index}.pdf')
            try:
                get_converter(ext)(path, pdf, render_opts)
            except (MemoryError, LimitError):
                raise
            except ConversionError as exc:
                text = str(exc) or _cant_convert(name)
                if name not in text:
                    text = f'Could not convert {name}: {text}'
                return {'refusal': {'code': 'rejected', 'error': text, 'file': name}}
            except Exception as exc:
                # A library's own text can hold a server path: it goes to the
                # log, the caller gets a fixed sentence.
                log.warning('api packet: converting %s failed (%s: %s)',
                            name, type(exc).__name__, exc)
                return {'refusal': {'code': 'rejected', 'error': _cant_convert(name),
                                    'file': name}}
        count, code = _open_pdf(pdf)
        if code is not None:
            return {'refusal': {'code': code, 'error': _PDF_REFUSALS[code].format(name=name),
                                'file': name}}
        size = os.path.getsize(pdf)
        total += size
        if total > cap:
            extra = {'file': name} if size > cap else {}
            return {'refusal': {'code': 'too_large', 'limit_bytes': cap, **extra,
                                'error': f'This packet uses more than {_mb(cap)} MB of files '
                                         f'as PDFs. A packet can use at most {_mb(cap)} MB.'}}
        pdfs[name], counts[name] = pdf, count

    tokens = {name: f'u{index}' for index, (name, _path, _ext) in enumerate(sources)}
    bad = []
    # Every file item's pages go in the packet, so once they pass the page
    # cap the packet is too large: stop there, before listing any more.
    cap, used = page_cap(), 0
    too_large = {'refusal': {'code': 'too_large', 'limit_pages': cap,
                             'error': f'This packet would have more than {cap:,} pages. '
                                      f'The limit is {cap:,}.'}}
    for item, name, pages, rotate in file_items:
        item['hash'] = tokens[name]
        if pages is None:
            used += counts[name]
            if used > cap:
                return too_large
            if not rotate:
                continue
            indices = range(counts[name])
        else:
            try:
                indices = page_sequence(pages, counts[name], max_pages=cap - used)
            except TooManyPages:
                return too_large
            except ValueError:
                bad.append({'id': item['id'], 'code': 'out_of_range'})
                continue
            used += len(indices)
        item['src_pages'] = counts[name]
        item['pages'] = [{'src': i, 'rot': rotate} for i in indices]
    if bad:
        return {'refusal': {'code': 'out_of_range', 'items': bad,
                            'error': "Some files' pages are past their last page."}}

    staged_paths = {tokens[name]: path for name, path in pdfs.items()}
    try:
        planned = packet_pipeline(packet, staged_paths, None, scratch, out_path)
    except PacketError as exc:
        return {'refusal': {'code': exc.code, 'error': exc.message, 'items': exc.items}}
    return {'pages': len(planned['pages']), 'notes': list(render_opts.notes)}


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------
def _friendly_name(packet):
    """``<cover title or packet title>.pdf``, else ``packet.pdf``."""
    for title in ((packet.get('cover') or {}).get('title'), packet.get('title')):
        if isinstance(title, str):
            safe = secure_filename(title)[:100]
            if safe:
                return f'{safe}.pdf'
    return 'packet.pdf'


def build_packet(stream):
    """Handle ``POST /api/v1/packet``: ``stream(path, name)`` makes the
    response from the finished PDF. Returns the response."""
    try:
        return _build(stream)
    except Refused as exc:
        return exc.response()


def _build(stream):
    uploads = _uploads()
    packet, file_items = describe(request.form.get(PACKET_FIELD), set(uploads))
    unused = sorted(set(uploads) - {name for _item, name, _pages, _rot in file_items})
    if unused:
        raise _bad_request('These uploads are not in the packet: ' + ', '.join(unused)
                           + '. Name each in a file item, or leave it out.')

    user = current_user()
    # Converted files are laid out on the packet's paper, as on the website.
    paper = normalize_options(packet.get('options'))['paper']
    try:
        render_opts = from_form({'paper': paper}, user)
    except RenderOptionsError as exc:   # pragma: no cover - normalize_options checked it
        raise _invalid(str(exc))
    # As on /api/v1/merge: the files that can't be bounded at the paid size
    # share the free limit across the request.
    try:
        charge_uploads((u, merge_large_ok(upload_ext(u), render_opts)) for u in uploads.values())
    except UploadValidationError as exc:
        raise Refused(400, 'rejected', str(exc))
    _check_types(uploads)

    with tempfile.TemporaryDirectory() as tmpdir:
        sources = []
        for index, (name, upload) in enumerate(uploads.items()):
            ext = upload_ext(upload)
            # Each upload in its own folder: secure_filename can collapse
            # distinct names to one.
            path = os.path.join(tmpdir, 'in', str(index),
                                secure_filename(name) or f'file{index}{ext}')
            if not path.lower().endswith(ext):
                path += ext
            os.makedirs(os.path.dirname(path))
            upload.save(path)
            try:
                validate_upload(path, ext)
            except UploadValidationError as exc:
                raise Refused(400, 'rejected', f'{name}: {exc}', file=name)
            sources.append((name, path, ext))

        out_path = os.path.join(tmpdir, 'packet.pdf')
        cap = build_cap(user)
        try:
            done = run_in_job(lambda: packet_work(packet, sources, file_items, render_opts,
                                                  cap, out_path), tmpdir)
        except LimitError as exc:
            raise Refused(400, 'limit', str(exc))
        except Exception:
            log.exception('api packet build failed')
            raise Refused(500, 'server_error', "Docist couldn't build this packet. Try again.")
        if 'refusal' in done:
            r = dict(done['refusal'])
            raise Refused(400, r.pop('code'), r.pop('error'), r.pop('items', ()), **r)
        take_notes(render_opts, done['notes'])
        response = stream(out_path, _friendly_name(packet))
    response.headers[PAGES_HEADER] = str(done['pages'])
    return notes_header(response, render_opts)
