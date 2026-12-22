"""Convert Files routes: any-format-to-any-format file conversion.

Backed by the ``transforms`` registry (transforms/__init__.py), which exposes
the available (source -> target) conversions as a matrix and hands back a
callable for each supported pair. Uploads are processed in an isolated
``tempfile.TemporaryDirectory`` so they never collide with the merge flow's
UPLOAD_FOLDER (which is wiped on every merge request). Results land in
OUTPUT_FOLDER and are served by the shared /download endpoint (routes/merge.py).

A transform may write a file whose name differs from the one requested -- e.g.
a multi-page ``pdf -> png`` conversion yields a single ``.zip`` bundle. The
registry callable returns the path it *actually* wrote; we honour that name (not
the requested one) when moving the result into OUTPUT_FOLDER and reporting back.
"""
import os
import shutil
import tempfile

from flask import Blueprint, abort, current_app, render_template, request, jsonify

from transforms import (
    TransformError,
    get_transform,
    matrix,
    renders_pages,
    supported_sources,
    targets_for,
    uses_ocr,
)
from pdf_ops.limits import LimitError
from pdf_ops.ocr import installed_languages
from pdf_ops.ocr_langs import language_choices
from utils.convert_pages import pair_page, pair_pages
from utils.identity import current_user
from utils.naming import display_name, result_name
from utils.render_opts import (
    RenderOptionsError,
    from_form,
    run_in_job,
    take_notes,
    with_notes,
)
from utils.uploads import charge_uploads, convert_large_ok, safe_stem, upload_ext
from utils.validation import UploadValidationError, validate_upload
from routes.errors import server_error

bp = Blueprint('convert', __name__)


def _norm_ext(raw):
    """Normalise a user-supplied extension to lowercase '.xyz' or '' if bad."""
    if not raw:
        return ''
    ext = raw.strip().lower()
    if not ext:
        return ''
    if not ext.startswith('.'):
        ext = '.' + ext
    # A valid extension is a dot followed by alphanumeric characters only.
    body = ext[1:]
    if not body or not body.isalnum():
        return ''
    return ext


def _render_convert(preset):
    return render_template('convert.html',
                           ocr_languages=language_choices(installed_languages()),
                           preset=preset, pair_pages=pair_pages())


@bp.route('/convert')
def convert_index():
    return _render_convert(None)


@bp.route('/convert/<slug>')
def convert_pair(slug):
    """A common conversion's own page (utils/convert_pages.py): the Convert
    tool with its own heading and words, and the target chosen for a file of
    the named kind. A slug with no served page is a 404, and so is a GET of
    /convert/run, whose POST is the tool's own."""
    page = pair_page(slug)
    if page is None:
        abort(404)
    return _render_convert(page)


@bp.route('/convert/matrix')
def convert_matrix():
    """The full conversion map: {source_ext: [target_ext, ...]}."""
    return jsonify({'matrix': matrix()})


@bp.route('/convert/targets')
def convert_targets():
    """Target extensions reachable from ?ext=.csv."""
    raw = request.args.get('ext')
    if raw is None:
        return jsonify({'error': 'Missing ext parameter.'}), 400
    ext = _norm_ext(raw)
    if not ext:
        return jsonify({'error': 'Malformed ext parameter.'}), 400
    targets = targets_for(ext)
    return jsonify({
        'targets': targets,
        # Targets that take the paper choice, and those that take OCR languages.
        'paper_targets': [t for t in targets if renders_pages(ext, t)],
        'ocr_targets': [t for t in targets if uses_ocr(ext, t)],
    })


@bp.route('/convert/run', methods=['POST'])
def run_convert():
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided.'}), 400

    upload = request.files['file']
    if not upload or upload.filename == '':
        return jsonify({'error': 'No file selected.'}), 400

    # The extension from the name sent: secure_filename turns 'отчёт.csv'
    # into 'csv'. The stem is cut short enough for the file system.
    src_ext = upload_ext(upload)
    filename = f"{safe_stem(upload.filename, src_ext) or 'document'}{src_ext}"

    sources = supported_sources()
    if src_ext not in sources:
        shown = ', '.join(sources[:12]) if sources else '(none available yet)'
        return jsonify({
            'error': f"Can't convert {src_ext or 'files without an extension'}. "
                     f"Supported inputs: {shown}."
        }), 400

    target = _norm_ext(request.form.get('target'))
    if not target:
        return jsonify({'error': 'Choose a target format.'}), 400

    allowed = targets_for(src_ext)
    if target not in allowed:
        shown = ', '.join(allowed) if allowed else '(none)'
        return jsonify({
            'error': f"Can't convert {src_ext} to {target}. "
                     f"Available targets: {shown}."
        }), 400

    transform = get_transform(src_ext, target)
    if transform is None:  # pragma: no cover - defensive; targets_for gates this
        return jsonify({'error': f"No converter for {src_ext} -> {target}."}), 400

    try:
        render_opts = from_form(request.form, current_user(),
                                paper=renders_pages(src_ext, target),
                                ocr=uses_ocr(src_ext, target))
    except RenderOptionsError as exc:
        return jsonify({'error': str(exc)}), 400
    try:
        charge_uploads([(upload, convert_large_ok(src_ext, target, render_opts))])
    except UploadValidationError as exc:
        return jsonify({'error': str(exc)}), 400

    stem = os.path.splitext(filename)[0] or 'document'
    requested_name = f"{stem}{target}"
    output_folder = current_app.config['OUTPUT_FOLDER']

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = os.path.join(tmpdir, filename or ('input' + src_ext))
            upload.save(input_path)
            try:
                validate_upload(input_path, src_ext)
            except UploadValidationError as exc:
                return jsonify({'error': str(exc)}), 400

            requested_output = os.path.join(tmpdir, requested_name)

            def work():
                # In the request's job: the result lands in tmpdir, outside
                # the job directory, and is moved to OUTPUT_FOLDER only after
                # the job returns ok.
                path = transform(input_path, requested_output, render_opts)
                return {'path': path, 'notes': list(render_opts.notes)}

            done = run_in_job(work, tmpdir)
            take_notes(render_opts, done['notes'])
            actual_path = done['path']

            actual_name = os.path.basename(actual_path)
            actual_ext = os.path.splitext(actual_name)[1].lower()

            final_name = result_name(actual_name)
            shutil.move(actual_path, os.path.join(output_folder, final_name))
    except LimitError as exc:
        return jsonify({'error': str(exc)}), 400
    except TransformError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception:
        return server_error('convert failed')

    if actual_ext != target:
        message = (
            f"Converted {src_ext} to {actual_ext} "
            f"(a single {target} wasn't possible, so you get {display_name(final_name)})."
        )
    else:
        message = f"Converted {src_ext} to {target}: {display_name(final_name)}."

    return jsonify({
        'success': True,
        'message': with_notes(message, render_opts),
        'filename': final_name,
        'download_url': '/download?filename=' + final_name,
    })
