"""A small client for Docist's REST API (/api/v1).

Each call sends one multipart POST and gets the finished file back in the
response body. Every failure becomes a :class:`DocistError` whose message a
person can act on. The API key is sent only in the Authorization header: it is
never put in a message, and :func:`scrub` removes it from any text that came
back from the server or from the HTTP library, in case one ever echoes it.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import Message

import httpx

DEFAULT_SERVER_URL = 'https://docist.app'
DEFAULT_TIMEOUT = 180.0


class DocistError(Exception):
    """A failure the person can do something about. The message says what."""


@dataclass
class Settings:
    """The client's settings, from ``DOCIST_SERVER_URL``, ``DOCIST_API_KEY`` and
    ``DOCIST_TIMEOUT``.

    There is no upload limit here: the limit depends on the account's plan and
    the endpoint, so the server's 413 decides. The client's names differ from
    the server's own settings on purpose (the app reads ``DOCIST_BASE_URL`` and
    ``DOCIST_MAX_UPLOAD_MB``, with other meanings), and it reads neither.
    """
    server_url: str = DEFAULT_SERVER_URL
    api_key: str = field(default='', repr=False)
    timeout: float = DEFAULT_TIMEOUT

    @classmethod
    def from_env(cls, env=None) -> 'Settings':
        env = os.environ if env is None else env
        server = (env.get('DOCIST_SERVER_URL') or '').strip().rstrip('/')
        return cls(
            server_url=server or DEFAULT_SERVER_URL,
            api_key=(env.get('DOCIST_API_KEY') or '').strip(),
            timeout=_positive_float(env.get('DOCIST_TIMEOUT'), DEFAULT_TIMEOUT),
        )


def _positive_float(raw, default):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


@dataclass
class ApiResult:
    content: bytes
    filename: str
    remaining: int | None = None
    limit: int | None = None
    notes: list[str] = field(default_factory=list)
    pages: int | None = None


class DocistClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self._transport = transport

    # -- helpers ---------------------------------------------------------------
    def scrub(self, text) -> str:
        text = str(text or '')
        key = self.settings.api_key
        if key and key in text:
            text = text.replace(key, '[hidden]')
        return text

    def _client(self) -> httpx.Client:
        headers = {'User-Agent': 'docist-mcp'}
        if self.settings.api_key:
            headers['Authorization'] = f'Bearer {self.settings.api_key}'
        return httpx.Client(base_url=self.settings.server_url, headers=headers,
                            timeout=self.settings.timeout, transport=self._transport,
                            follow_redirects=False)

    # -- discovery ---------------------------------------------------------------
    def formats(self) -> dict:
        """GET /api/v1/formats (needs no key, costs no operation)."""
        try:
            with self._client() as client:
                response = client.get('/api/v1/formats')
        except httpx.TimeoutException:
            raise DocistError(self._timeout_message()) from None
        except httpx.HTTPError as exc:
            raise DocistError(self._unreachable_message(exc)) from None
        if response.status_code != 200:
            raise self._error_for(response)
        try:
            return response.json()
        except ValueError:
            raise DocistError(
                f'{self.settings.server_url} answered, but not like a Docist server. '
                'Check DOCIST_SERVER_URL.') from None

    # -- operations ---------------------------------------------------------------
    def post(self, endpoint: str, files: list[tuple], data: dict) -> ApiResult:
        """POST ``files`` and ``data`` to ``endpoint``. Each file is ``(form
        field, local path)``, or ``(form field, local path, upload name)`` to
        send it under another name than its own."""
        form = {k: _form_value(v) for k, v in data.items() if v is not None}
        handles = []
        try:
            parts = []
            for field_name, path, *name in files:
                handle = open(path, 'rb')
                handles.append(handle)
                upload_name = name[0] if name else os.path.basename(path)
                parts.append((field_name, (upload_name, handle,
                                           'application/octet-stream')))
            with self._client() as client:
                response = client.post(endpoint, data=form, files=parts)
        except httpx.TimeoutException:
            raise DocistError(self._timeout_message()) from None
        except httpx.HTTPError as exc:
            raise DocistError(self._unreachable_message(exc)) from None
        finally:
            for handle in handles:
                handle.close()

        if response.status_code != 200:
            raise self._error_for(response)
        return ApiResult(
            content=response.content,
            filename=_disposition_filename(response.headers.get('content-disposition', '')),
            remaining=_int_or_none(response.headers.get('x-docist-usage-remaining')),
            limit=_int_or_none(response.headers.get('x-docist-usage-limit')),
            notes=_notes(response.headers),
            pages=_int_or_none(response.headers.get('x-docist-pages')),
        )

    # -- error messages ---------------------------------------------------------------
    def _timeout_message(self) -> str:
        return (f'Docist did not answer within {self.settings.timeout:g} seconds. '
                'Large or many-page files take longer: try again, send fewer or '
                'smaller files, or raise DOCIST_TIMEOUT.')

    def _unreachable_message(self, exc) -> str:
        reason = self.scrub(exc.__class__.__name__)
        return (f"Can't reach Docist at {self.settings.server_url} ({reason}). Check "
                'your internet connection, and that DOCIST_SERVER_URL is right.')

    def _error_for(self, response: httpx.Response) -> DocistError:
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        api_message = self.scrub(body.get('error') or '').strip()
        status = response.status_code
        account = f'{self.settings.server_url}/account'

        if status == 401:
            if not self.settings.api_key:
                return DocistError(
                    'Docist needs an API key. Create one on the Account page '
                    f'({account}) and set it as DOCIST_API_KEY in this MCP '
                    "server's environment, then restart it.")
            return DocistError(
                'Docist did not accept the API key in DOCIST_API_KEY (wrong or '
                f'revoked). Create a new key at {account}, update DOCIST_API_KEY '
                'and restart the MCP server.')

        if status == 429:
            retry = _int_or_none(response.headers.get('retry-after'))
            if body.get('code') == 'daily_limit':
                message = api_message or "You've used today's Docist operations."
                if retry is not None:
                    # Rounded to the nearest minute: midnight, not 23:59.
                    reset = datetime.now(timezone.utc) + timedelta(seconds=retry + 30)
                    message += (f' Operations reset at {reset:%Y-%m-%d %H:%M} UTC '
                                f'(in {_duration(retry)}).')
                return DocistError('Daily limit reached. ' + message)
            wait = f' Wait {retry} seconds and try again.' if retry is not None else ''
            return DocistError('Docist is rate-limiting requests from this address.'
                               + wait)

        if status == 413:
            limit = body.get('limit_mb')
            detail = api_message or 'The upload is too large for Docist.'
            hint = (f' Send less than {limit} MB in one call' if limit is not None
                    else ' Send smaller files')
            return DocistError(f'File too large: {detail}{hint}, for example by '
                               'merging in smaller batches or compressing the PDFs first.')

        if status == 400:
            return DocistError((api_message or 'Docist refused the request (400).')
                               + _refusal_detail(body))

        if status >= 500:
            return DocistError(
                (api_message or 'Docist had a server error.')
                + f' (HTTP {status}.) Try again later.')

        if 300 <= status < 400:
            where = response.headers.get('location', '')
            return DocistError(
                f'{self.settings.server_url} redirects ({status}'
                + (f' to {self.scrub(where)}' if where else '') + '). Set '
                'DOCIST_SERVER_URL to the address it redirects to (often https://).')

        if status in (404, 405):
            return DocistError(
                f'{self.settings.server_url} has no Docist API (HTTP {status}). Check '
                'DOCIST_SERVER_URL: it should be the site address, without /api.')

        return DocistError(api_message or f'Docist answered HTTP {status}.')


def _refusal_detail(body: dict) -> str:
    """What a packet refusal names besides its message: the upload it is
    about, or each item it refused with that item's code."""
    parts = []
    if isinstance(body.get('file'), str):
        parts.append(f"file: {body['file']}")
    items = body.get('items')
    if isinstance(items, list) and items:
        named = [f"{i.get('id')} ({i.get('code')})" for i in items if isinstance(i, dict)]
        parts.append('items: ' + ', '.join(named))
    code = body.get('code')
    if parts and isinstance(code, str):
        parts.insert(0, f'code: {code}')
    return f" [{'; '.join(parts)}]" if parts else ''


def _form_value(value) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


def _int_or_none(raw):
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _duration(seconds: int) -> str:
    hours, rest = divmod(max(0, seconds), 3600)
    minutes = rest // 60
    if hours:
        return f'{hours} h {minutes} min'
    return f'{max(1, minutes)} min'


def _disposition_filename(header: str) -> str:
    """The filename in a Content-Disposition header (RFC 6266 / 5987)."""
    if not header:
        return ''
    message = Message()
    message['content-disposition'] = header
    name = message.get_filename() or ''
    if not name:
        match = re.search(r'filename="?([^";]+)"?', header)
        name = match.group(1) if match else ''
    return name


def _notes(headers) -> list[str]:
    """Rendering notes the server sends (e.g. a Word file's simplified styling)."""
    raw = (headers.get('x-docist-notes') or '').strip()
    return [raw] if raw else []
