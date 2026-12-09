"""Local file rules: read only the files the caller names, write only beside them.

Inputs are checked before anything is uploaded: each must exist, be a regular
file (not a directory), have an extension the tool accepts, and all of them
together must fit under the upload limit. The result is written into the
directory of the first input under the name the server chose, and an existing
file is never overwritten: ``report-merged.pdf`` becomes
``report-merged-2.pdf``, then ``-3`` and so on.
"""
from __future__ import annotations

import os
import re

from .client import DocistError

MIB = 1024 * 1024


def resolve_inputs(paths, allowed_exts=None, what='this tool', max_bytes=None):
    """Absolute paths for ``paths``, or DocistError naming the first problem."""
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        raise DocistError('No file given. Pass the full path of at least one file.')
    resolved = []
    total = 0
    for raw in paths:
        raw = str(raw or '').strip()
        if not raw:
            raise DocistError('An empty path was given. Pass full file paths.')
        path = os.path.abspath(os.path.expanduser(raw))
        if not os.path.exists(path):
            raise DocistError(f'File not found: {path}')
        if os.path.isdir(path):
            raise DocistError(f'{path} is a directory. Pass the files inside it one by one.')
        if not os.path.isfile(path):
            raise DocistError(f'{path} is not a regular file.')
        if not os.access(path, os.R_OK):
            raise DocistError(f"Can't read {path} (permission denied).")
        if allowed_exts is not None:
            check_type(path, allowed_exts, what)
        total += os.path.getsize(path)
        resolved.append(path)
    if max_bytes is not None and total > max_bytes:
        raise DocistError(
            f'File too large: {_mb(total)} MB in this call, over the '
            f'{_mb(max_bytes)} MB upload limit. Nothing was uploaded. Send fewer '
            'or smaller files, or compress the PDFs first.')
    return resolved


def check_type(path, allowed_exts, what):
    """DocistError unless ``path``'s extension is one of ``allowed_exts``."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in allowed_exts:
        shown = ', '.join(sorted(allowed_exts))
        raise DocistError(
            f"Unsupported file type for {what}: {os.path.basename(path)} "
            f"({ext or 'no extension'}). Accepted: {shown}.")


def _mb(size):
    value = size / MIB
    return f'{value:.1f}'.rstrip('0').rstrip('.')


_UNSAFE = re.compile(r'[^A-Za-z0-9._ ()+-]')


def safe_name(server_name, fallback):
    """A plain file name: no directories, no leading dots, nothing odd."""
    name = os.path.basename(str(server_name or '').replace('\\', '/'))
    name = _UNSAFE.sub('_', name).strip(' .')
    if not name or name in {'.', '..'}:
        name = fallback
    return name


def write_beside(first_input, server_name, fallback, content):
    """Write ``content`` next to ``first_input``; never overwrite. Returns the path."""
    directory = os.path.dirname(os.path.abspath(first_input))
    name = safe_name(server_name, fallback)
    stem, ext = os.path.splitext(name)
    for n in range(1, 1000):
        candidate = os.path.join(directory, name if n == 1 else f'{stem}-{n}{ext}')
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        except OSError as exc:
            raise DocistError(f"Can't write the result into {directory}: {exc.strerror}.") from None
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content)
        return candidate
    raise DocistError(f'Too many files named like {name} in {directory}; '
                      'move some away and try again.')
