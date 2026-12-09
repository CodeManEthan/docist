"""A person's files for the remote MCP tools: what they upload, what tools make.

A remote server can't read the person's disk, so the tools work on files kept
in Docist under the person's account. Both kinds live in the shared
OUTPUT_FOLDER, named exactly like every other result (utils/naming.py):

    <16 hex owner tag><32 random hex>_<file name>

The owner tag is the HMAC of the signed-in user (identity.owner_tag), so a
file made or uploaded for the remote tools is the same kind of owner-bound
result the browser tools make, and the output janitor deletes it after
DOCIST_OUTPUT_MAX_AGE_MINUTES (24 hours by default). A file's id is the first
48 hex characters of its stored name: unguessable, and refused unless its
owner tag is the asker's.
"""
import hmac
import os
import re
import time
from dataclasses import dataclass

from flask import current_app
from werkzeug.utils import secure_filename

from utils.identity import _hmac16
from utils.naming import display_name, result_name
from utils.validation import UploadValidationError, validate_upload

ID_RE = re.compile(r'[0-9a-f]{48}')
MAX_FILES = 50          # live files per person, uploads and results together


class FileError(ValueError):
    """A file id or upload that can't be used. The message says why."""


@dataclass
class FileInfo:
    id: str
    name: str
    stored: str
    size: int
    modified: float

    @property
    def expires_at(self):
        return self.modified + current_app.config['OUTPUT_MAX_AGE']


def owner(user):
    """The owner tag of ``user``'s results (identity.owner_tag for that user)."""
    return _hmac16(f'user:{user.id}')


def _folder():
    return current_app.config['OUTPUT_FOLDER']


def list_files(user):
    """``user``'s live files, newest first."""
    tag = owner(user)
    max_age = current_app.config['OUTPUT_MAX_AGE']
    now = time.time()
    found = []
    try:
        entries = os.listdir(_folder())
    except OSError:
        return []
    for stored in entries:
        if not stored.startswith(tag) or display_name(stored) is None:
            continue
        try:
            stat = os.stat(os.path.join(_folder(), stored))
        except OSError:
            continue
        if now - stat.st_mtime > max_age:
            continue
        found.append(FileInfo(stored[:48], display_name(stored), stored, stat.st_size,
                              stat.st_mtime))
    found.sort(key=lambda info: info.modified, reverse=True)
    return found


def find(user, file_id):
    """The FileInfo for ``file_id`` if it is ``user``'s, else FileError. A
    file of someone else's gets the same answer as a missing one."""
    file_id = str(file_id or '').strip().lower()
    missing = FileError(f'No file with id {file_id[:60]!r}. Files are kept for 24 hours; '
                        'call docist_list_files to see the current ones.')
    if not ID_RE.fullmatch(file_id):
        raise missing
    if not hmac.compare_digest(file_id[:16], owner(user)):
        raise missing
    for info in list_files(user):
        if info.id == file_id:
            return info
    raise missing


def path_of(info):
    return os.path.abspath(os.path.join(_folder(), info.stored))


def _check_room(user):
    if len(list_files(user)) >= MAX_FILES:
        raise FileError(f'You already have {MAX_FILES} files in Docist. Delete some on the '
                        'Files page, or wait for them to expire, then try again.')


def _store(user, name, write):
    """Write a new file for ``user`` named ``name`` (made safe) with
    ``write(path)``; returns its FileInfo."""
    safe = secure_filename(name or '') or 'file'
    stored = result_name(safe, owner=owner(user))
    final = os.path.join(_folder(), stored)
    tmp = os.path.join(_folder(), '.part-' + stored)
    try:
        write(tmp)
        os.replace(tmp, final)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    stat = os.stat(final)
    return FileInfo(stored[:48], safe, stored, stat.st_size, stat.st_mtime)


def accepted_extensions():
    """What may be uploaded: everything some tool can take."""
    from converters import supported_extensions
    from transforms import supported_sources
    return sorted({'.pdf', *supported_extensions(), *supported_sources()})


def save_upload(user, upload):
    """Keep one uploaded file (a FileStorage) for ``user``. Its extension
    must be one a tool accepts and its content must match it."""
    _check_room(user)
    original = upload.filename or ''
    ext = os.path.splitext(original)[1].lower()
    if ext not in accepted_extensions():
        raise FileError(f'{os.path.basename(original) or "That file"}: Docist has no tool for '
                        f'{ext or "files without an extension"}.')
    name = secure_filename(original)
    if not name.lower().endswith(ext):
        name = (name or 'file') + ext   # secure_filename drops non-ASCII names entirely

    def write(path):
        upload.save(path)
        try:
            validate_upload(path, ext)
        except UploadValidationError as exc:
            raise FileError(f'{os.path.basename(original)}: {exc}') from None

    return _store(user, name, write)


def save_result(user, name, chunks):
    """Keep a tool's result for ``user``: ``chunks`` is the response body."""
    def write(path):
        with open(path, 'wb') as handle:
            for chunk in chunks:
                handle.write(chunk)
    return _store(user, name, write)


def delete(user, file_id):
    info = find(user, file_id)
    try:
        os.unlink(path_of(info))
    except FileNotFoundError:
        pass
    return info
