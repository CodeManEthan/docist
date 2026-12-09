"""The Packet Builder's API door: ``POST /api/v1/packet``.

The route lives in ``routes/api.py`` (the ``api`` blueprint, so it takes an
API key, is metered and rate-limited like every other ``/api/v1`` POST);
this module holds its work. It adds no packet logic of its own: every file
goes through ``packet_stage.stage_upload`` and the packet through
``packet_build.build_staged``, the same calls the browser's
``/packet/stage`` and ``/packet/build`` make, so the staging caps, the
per-build byte cap, the work lane and every refusal code are theirs.

One multipart request carries the files (``files[]``) and the packet
description (``packet``, a JSON form field). The description is the
browser's packet document with one change: a file item names an uploaded
file by the name it was sent with (``"file": "resume.docx"``) instead of
the SHA-256 the browser computes, and ids are optional. The request:

  1. checks the description and the uploads against each other, before
     any work: a malformed description is ``invalid`` (with ``items`` when
     known), an upload the description doesn't use or two uploads sent
     with one name is ``bad_request``;
  2. stages each upload under a holder made for this request, owned by the
     key's user (an anonymous call gets an owner of its own), so the
     caller's staging quota and dedup apply as in the browser;
  3. fills in each file item's hash and key, and ``src_pages`` where the
     item lists pages without one, then builds;
  4. releases this request's holder on every entry it staged, on every exit,
     so nothing it staged outlives it unless a browser tab of the same
     account holds that entry too.

The PDF comes back in the response body, like every ``/api/v1`` result:
nothing is written to ``OUTPUT_FOLDER``. Refusals are JSON ``{error,
code}``; a build refusal adds ``items`` (``[{id, code}]``) and a stage
refusal adds ``file``, the upload's name.
"""
import json
import os
import secrets
import tempfile

from flask import request

from converters import get_converter

from pdf_ops.packet import PacketError, _check_shape, normalize_options
from routes.packet_build import _friendly_name, build_staged
from routes.packet_stage import Refused, _shown_name, stage_upload, store
from utils import staging
from utils.identity import current_user, owner_tag
from utils.render_opts import RenderOptionsError, from_form
from utils.uploads import charge_uploads, merge_large_ok, merge_plan, upload_ext
from utils.validation import UploadValidationError

FILES_FIELD = 'files[]'
PACKET_FIELD = 'packet'
PAGES_HEADER = 'X-Docist-Pages'


def _invalid(error, items=()):
    return Refused(400, 'invalid', error, items=list(items))


def _bad_request(error):
    return Refused(400, 'bad_request', error)


def _ids(sections):
    """Every id the description already gives, so the ids made up for the
    rest never collide with one."""
    taken = set()
    for section in sections:
        if isinstance(section, dict):
            taken.add(section.get('id'))
            for item in section.get('items') or ():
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


def describe(raw, names):
    """The packet document for the description ``raw`` (the ``packet`` form
    field) and the uploads' ``names``, with each file item's hash still a
    placeholder. Returns ``(packet, file_items)``, where ``file_items`` is
    ``[(item, name, has_src_pages)]``. Raises :class:`Refused`."""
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
    sections = packet.get('sections')
    if isinstance(sections, list):
        taken = _ids(sections)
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
                # The hash and key come from the staged upload, never the caller.
                item.pop('hash', None)
                item.pop('key', None)
                name = item.get('file')
                known = isinstance(name, str) and name in names
                if not known:
                    unknown.append({'id': item['id'], 'code': 'invalid'})
                # A placeholder, so the shape check below judges the rest of
                # the item; the staged upload's hash replaces it.
                item['hash'] = 'upload'
                if known:
                    item.setdefault('label', name)
                has_src_pages = 'src_pages' in item
                if item.get('pages') is not None and not has_src_pages:
                    item['src_pages'] = 0        # its page count, once staged
                if known:
                    file_items.append((item, name, has_src_pages))

    try:
        _check_shape(packet)
        normalize_options(packet.get('options'))
    except PacketError as exc:
        raise _invalid(exc.message, exc.items)
    if unknown:
        raise _invalid('Some file items name no uploaded file. Name each one by the '
                       "filename it was uploaded with, e.g. {\"file\": \"report.pdf\"}.",
                       unknown)
    return packet, file_items


def _uploads():
    """``{name: upload}`` for the request's files, by the name each was sent
    with. Raises :class:`Refused` for two uploads with one name."""
    by_name = {}
    for upload in request.files.getlist(FILES_FIELD):
        if not upload or not upload.filename:
            continue
        name = _shown_name(upload.filename)
        if name in by_name:
            raise _bad_request(f'Two uploads are named {name}. Give each file its own name.')
        by_name[name] = upload
    return by_name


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
    unused = sorted(set(uploads) - {name for _item, name, _has in file_items})
    if unused:
        raise _bad_request('These uploads are not in the packet: ' + ', '.join(unused)
                           + '. Name each in a file item, or leave it out.')

    user = current_user()
    # Converted files are laid out on the packet's paper, as in the browser.
    paper = normalize_options(packet.get('options'))['paper']
    try:
        render_opts = from_form({'paper': paper}, user)
    except RenderOptionsError as exc:   # pragma: no cover - normalize_options checked it
        raise _invalid(str(exc))
    # Before any file is staged, as on /api/v1/merge: the request's files
    # that can't be bounded at the paid size share the free limit across the
    # request, and a type Docist can't make a PDF from refuses the request.
    try:
        charge_uploads((u, merge_large_ok(upload_ext(u), render_opts)) for u in uploads.values())
        merge_plan(list(uploads.values()), get_converter)
    except UploadValidationError as exc:
        raise Refused(400, 'rejected', str(exc))

    # A key's owner is its user, the same owner as their browser session, so
    # dedup reaches the entries their tabs staged. A keyless call has no
    # session to tie an owner to: it gets one of its own for this request.
    owner = owner_tag() if user is not None else secrets.token_hex(8)
    holder = secrets.token_urlsafe(16)
    st = store()
    staged = {}       # name -> entry meta
    try:
        for name, upload in uploads.items():
            try:
                staged[name], _shown = stage_upload(upload, holder, user, render_opts, owner)
            except Refused as exc:
                exc.extra['file'] = name
                raise

        for item, name, has_src_pages in file_items:
            meta = staged[name]
            item['hash'] = staging.key_hash(meta['key'])
            item['key'] = meta['key']
            if item.get('pages') is not None and not has_src_pages:
                item['src_pages'] = int(meta['pages'])
        stages = {staging.key_hash(m['key']): m['id'] for m in staged.values()}

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'packet.pdf')
            pages = build_staged(packet, stages, holder, out_path, tmpdir, owner)
            response = stream(out_path, _friendly_name(packet))
    finally:
        for meta in staged.values():
            st.release(meta['id'], owner, holder)
    response.headers[PAGES_HEADER] = str(pages)
    return response

