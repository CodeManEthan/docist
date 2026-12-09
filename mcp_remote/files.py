"""The /files store: files a person puts on Docist for their assistant, and
the results its tools make from them.

A remote connector can't read the person's disk, so the files it works on
live here, under the person's account. Each file is one ``connector_files``
row (models.ConnectorFile) and one file in ``FILES_FOLDER`` (``files/``)
named by the row's id, 128 random bits. The row is what the caps count, so
they hold across gunicorn workers, and what account deletion finds the files
by.

Rules:

- **Owner only.** :func:`find` answers a file id only for the account that
  owns it and only while the file is live; any other id, another account's
  included, gets the same None, so ids can't be probed.
- **Kept as long as results.** A file expires ``OUTPUT_MAX_AGE`` after it
  arrives, the time the website keeps its results (24 hours by default).
- **Caps.** ``FILES_ACCOUNT_FILES`` files and ``FILES_ACCOUNT_BYTES`` per
  account, ``FILES_STORE_BYTES`` for the whole store (config keys, defaults
  below, as the staging store's are). An upload that would pass a cap is
  refused. A tool call is refused before it runs only when a cap is already
  reached (:func:`cap_refusal`); a call that runs always keeps its result,
  even past a cap, and the caps then refuse the next upload or call.
- **The owner lock.** A file's row is written under the owner's row lock
  (``billing.lock_user``), the lock account deletion holds to its commit.
  So a file is either in the deletion's list or written after the account
  is gone, and then refused: its writer deletes the file at once and raises
  :class:`OwnerGone`. The lock also makes the account's caps exact; the
  store-wide cap is read under it too, so two accounts uploading at the same
  moment can pass it by one file at most.
- **Order on disk.** A file is written before its row and deleted after it,
  so a live row names a file that exists. A file no row names is a writer
  that died or a deletion whose after-commit step failed; :func:`sweep`
  removes it once it is ``ORPHAN_AGE`` old, longer than any call's render
  budget, so a file whose row is about to be written is never taken.

Uploads read their limit through ``utils.uploads.limit_bytes`` as Merge
does (a stored file may go to Merge or Convert); each tool call is then
held to its own endpoint's limit by the API itself.
"""
import os
import re
import secrets
import time
import unicodedata
from datetime import timedelta

from flask import current_app
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from models import ConnectorFile, db, utcnow
from utils import billing
from utils.uploads import limit_bytes, limit_mb
from utils.validation import UploadValidationError, validate_upload

MIB = 1024 * 1024
ACCOUNT_FILES = 50
ACCOUNT_BYTES = 500 * MIB
STORE_BYTES = 4 * 1024 * MIB
ORPHAN_AGE = 15 * 60          # seconds; well over the 90 s render budget
NAME_MAX = 200                # characters of a stored file's shown name
UPLOAD_LIMIT_ENDPOINT = 'api.api_merge'   # an upload's size limit is Merge's

ID_RE = re.compile(r'[0-9a-f]{32}')
_CHUNK = 500


class FileError(ValueError):
    """A file that can't be stored; the message says why, for the person."""


class CapReached(FileError):
    """A cap of the store is reached. ``cap`` names it: ``'files'``,
    ``'bytes'`` or ``'store'``."""

    def __init__(self, message, cap):
        super().__init__(message)
        self.cap = cap


class OwnerGone(FileError):
    """The account the file was for no longer exists; nothing was kept."""


class StoreUnreadable(OSError):
    """``files/`` could not be listed, so the janitor can't tell which files
    exist; it deletes nothing that run."""


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
def folder(config=None):
    return (config or current_app.config)['FILES_FOLDER']


def max_age_seconds(config=None):
    """How long a file is kept: as long as the website keeps its results."""
    return int((config or current_app.config)['OUTPUT_MAX_AGE'])


def caps(config=None):
    """``{'files': n, 'bytes': n, 'store': n}``: the account and store caps."""
    config = config or current_app.config
    return {'files': int(config.get('FILES_ACCOUNT_FILES', ACCOUNT_FILES)),
            'bytes': int(config.get('FILES_ACCOUNT_BYTES', ACCOUNT_BYTES)),
            'store': int(config.get('FILES_STORE_BYTES', STORE_BYTES))}


def upload_limit(user):
    """The most bytes one uploaded file may have, for ``user``: the tier's
    Merge limit."""
    return limit_bytes(user, UPLOAD_LIMIT_ENDPOINT)


def accepted_extensions():
    """What may be uploaded: every extension some Docist tool takes."""
    from converters import supported_extensions
    from transforms import supported_sources
    return sorted({'.pdf', *supported_extensions(), *supported_sources()})


def path_for(file_id, config=None):
    """The file on disk for a well-formed ``file_id``."""
    if not ID_RE.fullmatch(file_id or ''):
        raise ValueError('not a file id')
    return os.path.join(folder(config), file_id)


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------
def live_files(user_id, now=None):
    """``user_id``'s live files whose file is on disk, newest first."""
    now = now or utcnow()
    rows = db.session.execute(
        select(ConnectorFile)
        .where(ConnectorFile.user_id == user_id, ConnectorFile.expires_at > now)
        .order_by(ConnectorFile.created_at.desc(), ConnectorFile.id)
    ).scalars().all()
    return [row for row in rows if os.path.isfile(path_for(row.id))]


def find(user_id, file_id, now=None):
    """The live file ``file_id`` of ``user_id``, or None: for an unknown,
    malformed, expired or another account's id alike."""
    file_id = str(file_id or '').strip().lower()
    if user_id is None or not ID_RE.fullmatch(file_id):
        return None
    row = db.session.execute(
        select(ConnectorFile).where(ConnectorFile.id == file_id,
                                    ConnectorFile.user_id == user_id,
                                    ConnectorFile.expires_at > (now or utcnow()))
    ).scalar_one_or_none()
    if row is None or not os.path.isfile(path_for(row.id)):
        return None
    return row


def usage(user_id, now=None):
    """``(files, bytes, store_bytes)``: the account's live files and bytes,
    and the live bytes of the whole store."""
    now = now or utcnow()
    files, used = db.session.execute(
        select(func.count(), func.coalesce(func.sum(ConnectorFile.bytes), 0))
        .where(ConnectorFile.user_id == user_id, ConnectorFile.expires_at > now)
    ).one()
    store = db.session.execute(
        select(func.coalesce(func.sum(ConnectorFile.bytes), 0))
        .where(ConnectorFile.expires_at > now)
    ).scalar_one()
    return int(files), int(used), int(store)


def cap_refusal(user_id, adding=None, now=None):
    """Why ``user_id`` can't add to the store now, or None.

    With ``adding`` None (a tool call, checked before it runs): refused only
    when a cap is already reached. With ``adding`` a size in bytes (an
    upload): refused when that file would take the account or the store past
    a cap. Returns a :class:`CapReached`, not raised.
    """
    limit = caps()
    files, used, store = usage(user_id, now)
    if adding is None:
        over_files = files >= limit['files']
        over_bytes = used >= limit['bytes']
        over_store = store >= limit['store']
    else:
        over_files = files + 1 > limit['files']
        over_bytes = used + adding > limit['bytes']
        over_store = store + adding > limit['store']
    if over_files:
        return CapReached(
            f"Your Files page holds {limit['files']} files, the most it can. Delete some "
            'there, or wait for them to expire, then try again.', 'files')
    if over_bytes:
        return CapReached(
            f"Your Files page can hold {limit_mb(limit['bytes'])} MB in all, and that's used. "
            'Delete some files there, or wait for them to expire, then try again.', 'bytes')
    if over_store:
        return CapReached(
            "Docist's file store is full right now. Try again later.", 'store')
    return None


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------
def clean_name(raw, ext=''):
    """The name a file is shown and downloaded under: the last path part of
    ``raw``, without control characters, at most NAME_MAX characters, and
    ending in ``ext`` (``'file' + ext`` when nothing is left)."""
    base = str(raw or '').replace('\\', '/').rsplit('/', 1)[-1]
    base = ''.join(ch for ch in base if unicodedata.category(ch)[0] != 'C')
    base = ' '.join(base.split()).strip(' .')
    stem, found = os.path.splitext(base)
    if ext and found.lower() != ext.lower():
        stem, found = base, ext
    stem = stem[:NAME_MAX - len(found)].rstrip(' .') or 'file'
    return stem + found


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _store(user_id, name, kind, write, size_check=None):
    """Write a new file for ``user_id`` with ``write(path)``, then its row,
    under the owner's lock. ``size_check(size)``, when given, may raise
    FileError; uploads pass one with the caps. Returns the committed row."""
    file_id = secrets.token_hex(16)
    path = path_for(file_id)
    try:
        write(path)
        size = os.path.getsize(path)
    except BaseException:
        _remove(path)
        raise
    try:
        if billing.lock_user(user_id) is None:
            raise OwnerGone('This account no longer exists.')
        if size_check is not None:
            size_check(size)
        now = utcnow()
        row = ConnectorFile(id=file_id, user_id=user_id, name=name, bytes=size, kind=kind,
                            created_at=now,
                            expires_at=now + timedelta(seconds=max_age_seconds()))
        db.session.add(row)
        db.session.commit()
    except IntegrityError as exc:   # Postgres: the owner went before the lock was taken
        db.session.rollback()
        _remove(path)
        raise OwnerGone('This account no longer exists.') from exc
    except BaseException:
        db.session.rollback()
        _remove(path)
        raise
    return row


def save_upload(user, upload):
    """Keep one uploaded file (a werkzeug FileStorage) for ``user``.

    Its extension must be one a tool takes and its content must match it,
    sniffed as the API sniffs its uploads; it may be up to the tier's Merge
    limit; and it must fit the caps. Raises :class:`FileError`.
    """
    original = upload.filename or ''
    shown = os.path.basename(original.replace('\\', '/')) or 'That file'
    ext = os.path.splitext(original)[1].lower()
    if ext not in accepted_extensions():
        raise FileError(f'{shown}: Docist has no tool for '
                        f"{ext or 'files without an extension'}.")
    limit = upload_limit(user)
    stream = upload.stream
    here = stream.tell()
    stream.seek(0, os.SEEK_END)
    declared = stream.tell()
    stream.seek(here)
    if declared > limit:
        raise FileError(f'{shown}: files can be up to {limit_mb(limit)} MB each.')
    refusal = cap_refusal(user.id, adding=declared)
    if refusal is not None:   # a cheap check first: nothing is written
        raise refusal

    def write(path):
        upload.save(path)
        try:
            validate_upload(path, ext)
        except UploadValidationError as exc:
            raise FileError(f'{shown}: {exc}') from None

    def size_check(size):
        if size > limit:
            raise FileError(f'{shown}: files can be up to {limit_mb(limit)} MB each.')
        refusal = cap_refusal(user.id, adding=size)
        if refusal is not None:
            raise refusal

    return _store(user.id, clean_name(original, ext), 'upload', write, size_check)


def add_result(user_id, name, write):
    """Keep a tool call's result for ``user_id``: ``write(path)`` writes it.
    No cap is checked here: the call was checked before it ran
    (:func:`cap_refusal`). Raises :class:`OwnerGone`, with the file already
    deleted, when the account was deleted while the call ran."""
    ext = os.path.splitext(str(name or ''))[1]
    return _store(user_id, clean_name(name, ext), 'result', write)


def delete_file(user_id, file_id, now=None):
    """Delete ``user_id``'s live file ``file_id``: its row, then the file.
    Returns the deleted row's name, or None when there is no such file of
    theirs."""
    row = find(user_id, file_id, now)
    if row is None:
        return None
    found, name = row.id, row.name
    deleted = db.session.execute(
        delete(ConnectorFile)
        .where(ConnectorFile.id == found, ConnectorFile.user_id == user_id)
        .execution_options(synchronize_session=False)).rowcount
    db.session.commit()
    if not deleted:
        return None
    _remove(path_for(found))
    return name


# --------------------------------------------------------------------------
# Account deletion and cleanup
# --------------------------------------------------------------------------
def user_file_paths(user_id, lock=False):
    """Every file of ``user_id`` on disk, live or expired, by its row. With
    ``lock``, the rows are locked in id order (``FOR UPDATE``) to the end of
    the session's transaction, the order :func:`sweep` locks rows in."""
    query = (select(ConnectorFile.id).where(ConnectorFile.user_id == user_id)
             .order_by(ConnectorFile.id))
    if lock:
        query = query.with_for_update()
    ids = db.session.execute(query).scalars().all()
    return [path_for(file_id) for file_id in ids]


def remove_paths(paths):
    """Remove files by path, best effort; returns how many were removed."""
    removed = 0
    for path in paths:
        try:
            os.remove(path)
            removed += 1
        except OSError:
            continue
    return removed


def _chunks(items):
    items = list(items)
    for start in range(0, len(items), _CHUNK):
        yield items[start:start + _CHUNK]


def _listing(store):
    """``(names, mtimes)`` of ``store``: every name the listing gave, and the
    mtime of each regular file among them. Raises :class:`StoreUnreadable`
    when the folder can't be listed, missing folder included: a failed
    listing says nothing about which files exist."""
    try:
        names = set(os.listdir(store))
    except OSError as exc:
        raise StoreUnreadable(exc.errno, f'cannot list {store}: {exc}') from exc
    mtimes = {}
    for name in names:
        path = os.path.join(store, name)
        try:
            if os.path.isfile(path):
                mtimes[name] = os.path.getmtime(path)
        except OSError:
            continue
    return names, mtimes


def _lock_ids(conn, *where):
    """Lock the rows matching ``where`` in id order and return their ids,
    passing over rows another transaction holds (``FOR UPDATE SKIP LOCKED``
    on Postgres; SQLite has one writer and no row locks).

    So the janitor never waits for a row lock: rows an account deletion
    holds are its to delete, and the deletion, which locks the account's
    rows in id order too, waits at most for this transaction. Neither waits
    for the other in turn, so they can't deadlock."""
    return conn.execute(select(ConnectorFile.id).where(*where).order_by(ConnectorFile.id)
                        .with_for_update(skip_locked=True)).scalars().all()


def sweep(config, now=None):
    """Delete expired files, rows whose file is lost (a redeploy empties
    ``files/``), and files no row names that are over ORPHAN_AGE old.

    ``files/`` is listed before anything is deleted. If it can't be listed,
    nothing is deleted and :class:`StoreUnreadable` is raised for the caller
    to log: a row is dropped as lost only when a listing that worked doesn't
    name its file.

    Rows go in a transaction of their own, on a connection of its own, and
    their files after it commits. A row another transaction has locked (an
    account deletion's) is left for that transaction (:func:`_lock_ids`).
    Safe to run in several workers at once.
    Returns ``{'expired': n, 'lost': n, 'orphans': n}``.
    """
    store = folder(config)
    now = now or utcnow()
    clock = time.time()
    counts = {'expired': 0, 'lost': 0, 'orphans': 0}

    # The listing first, then the rows: a file written after the listing
    # isn't judged, and its row is either read here or not yet written.
    names, mtimes = _listing(store)

    with db.engine.begin() as conn:
        expired = _lock_ids(conn, ConnectorFile.expires_at <= now)
        for chunk in _chunks(expired):
            counts['expired'] += conn.execute(
                delete(ConnectorFile).where(ConnectorFile.id.in_(chunk),
                                            ConnectorFile.expires_at <= now)).rowcount
    remove_paths(path_for(file_id, config) for file_id in expired)
    for file_id in expired:   # gone now: neither lost nor an orphan
        names.discard(file_id)
        mtimes.pop(file_id, None)

    settled = now - timedelta(seconds=ORPHAN_AGE)
    with db.engine.begin() as conn:
        rows = conn.execute(select(ConnectorFile.id, ConnectorFile.created_at)).all()
        lost = []
        for chunk in _chunks(sorted(file_id for file_id, created in rows
                                    if file_id not in names and created < settled)):
            lost += _lock_ids(conn, ConnectorFile.id.in_(chunk),
                              ConnectorFile.created_at < settled)
        for chunk in _chunks(lost):
            counts['lost'] += conn.execute(
                delete(ConnectorFile).where(ConnectorFile.id.in_(chunk),
                                            ConnectorFile.created_at < settled)).rowcount
    named = {file_id for file_id, _created in rows}
    for name, mtime in mtimes.items():
        if name in named or clock - mtime <= ORPHAN_AGE:
            continue
        try:
            os.remove(os.path.join(store, name))
            counts['orphans'] += 1
        except OSError:
            continue
    return counts
