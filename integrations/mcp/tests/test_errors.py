"""Errors a person can act on, and the API key never appearing in any of them."""
import re
import socket
import threading

import httpx
import pytest

from docist_mcp.client import Settings
from docist_mcp.server import build_server
from helpers import call, error_text

from conftest import SERVER_UPLOAD_MB


def report_args(samples):
    return {'path': str(samples['sample-report.pdf']), 'ranges': '1'}


# -- keys ---------------------------------------------------------------------
def test_missing_key(make_server, samples, docist):
    message = error_text(call(make_server(key=''), 'docist_extract_pages', report_args(samples)))
    assert 'needs an API key' in message
    assert 'DOCIST_API_KEY' in message
    assert docist['url'] + '/account' in message


def test_no_key_sends_no_authorization_header(samples):
    """Keyless calls work wherever the server allows them, at its guest limit."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, content=b'%PDF-1.4 result',
                              headers={'Content-Disposition':
                                       'attachment; filename=sample-report_extracted.pdf',
                                       'X-Docist-Usage-Remaining': '29'})
    server = build_server(Settings(server_url='http://docist.test', api_key=''),
                          transport=httpx.MockTransport(handler))
    result = call(server, 'docist_extract_pages', report_args(samples))
    assert not result.is_error
    assert 'authorization' not in seen[0].headers
    assert '29 Docist operations left today' in result.structured_content['summary']


@pytest.mark.parametrize('key', ['revoked', 'dk_this-key-was-never-issued'])
def test_wrong_or_revoked_key(make_server, samples, docist, key):
    raw = docist['keys'].get(key, key)
    message = error_text(call(make_server(key=key), 'docist_extract_pages', report_args(samples)))
    assert 'did not accept the API key' in message
    assert '/account' in message
    assert raw not in message


# -- daily limit ---------------------------------------------------------------------
def test_daily_limit_surfaces_the_api_message_and_reset_time(make_server, samples, docist):
    message = error_text(call(make_server(key='limited'), 'docist_extract_pages',
                              report_args(samples)))
    assert 'Daily limit reached.' in message
    # The API's own sentence...
    assert "You've used today's 1000 operations. The limit resets at midnight UTC." in message
    # ...and the reset time from Retry-After.
    assert re.search(r'Operations reset at \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC \(in ', message)
    assert '00:00 UTC' in message      # Retry-After counts down to midnight UTC
    assert docist['keys']['limited'] not in message


def test_rate_limit_is_not_called_the_daily_limit(samples):
    def handler(request):
        return httpx.Response(429, headers={'Retry-After': '12'},
                              json={'error': 'Too many requests — please wait a moment and try again.'})
    server = build_server(Settings(server_url='http://docist.test', api_key='k-123'),
                          transport=httpx.MockTransport(handler))
    message = error_text(call(server, 'docist_extract_pages', report_args(samples)))
    assert 'rate-limiting' in message and 'Wait 12 seconds' in message


# -- size ---------------------------------------------------------------------
def big_pdf(tmp_path, mb):
    path = tmp_path / 'big.pdf'
    with open(path, 'wb') as handle:
        handle.write(b'%PDF-1.4\n')
        handle.write(b'0' * int(mb * 1024 * 1024))
    return path


def test_no_client_side_limit_the_server_decides(samples, tmp_path):
    """A file of any size is sent; the server's 413 and its own limit are what
    the person sees."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(413, json={'error': 'This upload is over the 90 MB limit.',
                                         'code': 'upload_too_large', 'limit_mb': 90})
    server = build_server(Settings(server_url='http://docist.test', api_key='k'),
                          transport=httpx.MockTransport(handler))
    message = error_text(call(server, 'docist_booklet', {'path': str(big_pdf(tmp_path, 1.5))}))
    assert len(seen) == 1
    assert 'File too large: This upload is over the 90 MB limit.' in message
    assert 'less than 90 MB' in message


def test_too_large_from_the_server(make_server, tmp_path):
    """Over the live server's limit: its 413 is surfaced, with its number."""
    path = big_pdf(tmp_path, SERVER_UPLOAD_MB + 0.5)
    message = error_text(call(make_server(), 'docist_booklet', {'path': str(path)}))
    assert 'File too large: This upload is over' in message
    assert f'over the {SERVER_UPLOAD_MB} MB limit' in message


# -- types ---------------------------------------------------------------------
def test_unsupported_type_for_merge(make_server, samples, tmp_path):
    odd = tmp_path / 'tool.exe'
    odd.write_bytes(b'MZ')
    message = error_text(call(make_server(), 'docist_merge',
                              {'paths': [str(samples['sample-report.pdf']), str(odd)]}))
    assert 'Unsupported file type for merge: tool.exe (.exe)' in message
    assert '.docx' in message


def test_renamed_file_is_refused_by_the_server(make_server, tmp_path):
    fake = tmp_path / 'fake.pdf'
    fake.write_text('not a pdf at all')
    message = error_text(call(make_server(), 'docist_booklet', {'path': str(fake)}))
    assert 'does not look like a .pdf file' in message


# -- paths ---------------------------------------------------------------------
def test_missing_path(make_server, tmp_path):
    message = error_text(call(make_server(), 'docist_booklet',
                              {'path': str(tmp_path / 'nope.pdf')}))
    assert message.endswith(f"File not found: {tmp_path / 'nope.pdf'}")


def test_directory_path(make_server, tmp_path):
    folder = tmp_path / 'folder.pdf'
    folder.mkdir()
    message = error_text(call(make_server(), 'docist_merge', {'paths': [str(folder)]}))
    assert 'is a directory' in message


def test_empty_path_list_is_a_schema_error(make_server):
    result = call(make_server(), 'docist_merge', {'paths': []})
    assert result.is_error


def test_output_name_cannot_escape_the_folder(make_server, samples, tmp_path):
    result = call(make_server(), 'docist_merge',
                  {'paths': [str(samples['sample-report.pdf'])],
                   'output_name': '../../escaped.pdf'})
    assert not result.is_error
    out = result.structured_content['output_path']
    assert out == str(samples['sample-report.pdf'].parent / 'escaped.pdf')


# -- network ---------------------------------------------------------------------
def test_server_unreachable(samples):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    server = build_server(Settings(server_url=f'http://127.0.0.1:{port}', api_key='k-secret'))
    message = error_text(call(server, 'docist_extract_pages', report_args(samples)))
    assert f"Can't reach Docist at http://127.0.0.1:{port}" in message
    assert 'DOCIST_SERVER_URL' in message
    assert 'k-secret' not in message


def test_timeout(samples):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(5)
    port = listener.getsockname()[1]
    held = []
    stop = threading.Event()

    def accept():
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
                held.append(conn)       # accept, never answer
            except OSError:
                pass
    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        server = build_server(Settings(server_url=f'http://127.0.0.1:{port}', api_key='k',
                                       timeout=0.5))
        message = error_text(call(server, 'docist_extract_pages', report_args(samples)))
    finally:
        stop.set()
        thread.join()
        for conn in held:
            conn.close()
        listener.close()
    assert 'did not answer within 0.5 seconds' in message
    assert 'DOCIST_TIMEOUT' in message


def test_server_error(samples):
    server = build_server(Settings(server_url='http://docist.test', api_key='k'),
                          transport=httpx.MockTransport(lambda r: httpx.Response(
                              500, json={'error': 'Something went wrong on our side.'})))
    message = error_text(call(server, 'docist_extract_pages', report_args(samples)))
    assert 'Something went wrong on our side.' in message and 'HTTP 500' in message


# -- the key ---------------------------------------------------------------------
def test_key_echoed_by_a_server_is_hidden(samples):
    secret = 'dk_super-secret-value'

    def handler(request):
        assert request.headers['authorization'] == f'Bearer {secret}'
        return httpx.Response(400, json={'error': f'bad thing with {secret} in it'})
    server = build_server(Settings(server_url='http://docist.test', api_key=secret),
                          transport=httpx.MockTransport(handler))
    message = error_text(call(server, 'docist_extract_pages', report_args(samples)))
    assert secret not in message
    assert '[hidden]' in message


def test_settings_from_env():
    s = Settings.from_env({'DOCIST_SERVER_URL': 'https://example.test/ ',
                           'DOCIST_API_KEY': ' dk_x ', 'DOCIST_TIMEOUT': 'abc'})
    assert s.server_url == 'https://example.test'
    assert s.api_key == 'dk_x'
    assert s.timeout == 180
    assert Settings.from_env({}).server_url == 'https://docist.app'
    assert 'dk_x' not in repr(s)


def test_settings_ignore_the_servers_own_variables():
    """DOCIST_BASE_URL and DOCIST_MAX_UPLOAD_MB are the app's settings, with
    other meanings; a shell that has them set must not steer the client."""
    s = Settings.from_env({'DOCIST_BASE_URL': 'https://wrong.test',
                           'DOCIST_MAX_UPLOAD_MB': '1'})
    assert s.server_url == 'https://docist.app'
    assert not any('upload' in name or 'limit' in name for name in vars(s))


@pytest.mark.parametrize('status,expect', [
    (404, 'has no Docist API (HTTP 404)'),
    (301, 'redirects (301 to https://docist.test/api/v1/pages/extract)'),
])
def test_wrong_server_url(samples, status, expect):
    def handler(request):
        headers = {'Location': 'https://docist.test/api/v1/pages/extract'} if status == 301 else {}
        return httpx.Response(status, headers=headers, text='<html>nope</html>')
    server = build_server(Settings(server_url='http://docist.test', api_key='k'),
                          transport=httpx.MockTransport(handler))
    message = error_text(call(server, 'docist_extract_pages', report_args(samples)))
    assert expect in message and 'DOCIST_SERVER_URL' in message
