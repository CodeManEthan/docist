"""The connector's in-process identity under real gunicorn, behind a reverse
proxy: nothing a client or the edge sends can become a user.

The app runs as the Dockerfile runs it (gunicorn, two sync workers,
preloaded) on a free port, in a scratch folder with its own SQLite
database, behind the small proxy the SDK end-to-end test also uses (it
claims https and rewrites Host, and passes every other header on). A tool
call's /api/v1 request names its user with an object no WSGI server can
build from the wire; these tests send every spelling of the key a client
could, as headers and in the query string, and check that the request
stays anonymous, that the key never reached the environ (the app logs any
value it finds there), and that a real tool call still works in that
server, one per account across both workers.
"""
import fcntl
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROXY = ROOT / 'integrations' / 'mcp' / 'tests' / 'proxy.py'
ANON_LIMIT = 500
FREE_LIMIT = 1000
FORGED_HEADERS = ('docist.internal_call', 'Docist.Internal_Call', 'Docist-Internal-Call',
                  'docist_internal_call', 'X-Docist-Internal-Call', 'Internal-Call')

SEED = r'''
import io, json, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from werkzeug.datastructures import FileStorage
import app as app_module
from conftest import build_pdf
from connector_helpers import mint
import connector_helpers
from mcp_remote import files as store
from models import User, db, utcnow

app = app_module.app
connector_helpers.app = app
public = os.environ['DOCIST_BASE_URL']
with app.app_context():
    db.create_all()
    user = User(email='owner@example.test', verified_at=utcnow(), plan='free')
    user.set_password('correct horse battery staple')
    db.session.add(user)
    db.session.commit()
    user_id = user.id
token, _grant = mint(user_id, resource=public + '/mcp')
build_pdf('seed.pdf', pages=2, marker='Seeded')
with app.test_request_context(base_url=public):
    with open('seed.pdf', 'rb') as handle:
        row = store.save_upload(db.session.get(User, user_id), FileStorage(
            stream=io.BytesIO(handle.read()), filename='seed.pdf'))
    file_id = row.id
with open(sys.argv[3], 'w') as out:
    json.dump({'token': token, 'file_id': file_id, 'user_id': user_id}, out)
'''


def _free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _http(url, body=None, headers=None, method='POST'):
    """``(status, headers, body)``; the standard library only, as the
    app's own environment has no HTTP client."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def _multipart(pdf, boundary='docistboundary'):
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="angle"\r\n\r\n90\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="f.pdf"\r\nContent-Type: application/pdf\r\n\r\n').encode()
    return body + pdf + f'\r\n--{boundary}--\r\n'.encode(), (
        f'multipart/form-data; boundary={boundary}')


def _load_proxy():
    spec = importlib.util.spec_from_file_location('docist_test_proxy', PROXY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def served(tmp_path_factory):
    """``{'public', 'internal', 'token', 'file_id', 'user_id', 'work', 'log'}``
    for gunicorn behind the proxy; stopped at the end."""
    pytest.importorskip('gunicorn')
    work = tmp_path_factory.mktemp('gunicorn')
    app_port, proxy_port = _free_port(), _free_port()
    public = f'http://localhost:{proxy_port}'
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('DOCIST_') and key not in ('DATABASE_URL', 'FLASK_DEBUG')}
    env.update({
        'DATABASE_URL': f"sqlite:///{work / 'docist.db'}",
        'DOCIST_SECRET_KEY': 'gunicorn-identity-test-only',
        'DOCIST_MCP_REMOTE': '1',
        'DOCIST_BASE_URL': public,
        'DOCIST_TRUSTED_PROXIES': '1',
        'DOCIST_API_ANONYMOUS': '1',
        'DOCIST_LIMIT_ANON': str(ANON_LIMIT),
        'DOCIST_LIMIT_FREE': str(FREE_LIMIT),
        'DOCIST_RATE_LIMIT': '100000',
    })
    seeded = work / 'seed.json'
    subprocess.run([sys.executable, '-c', SEED, str(ROOT), str(ROOT / 'tests' / 'backend'),
                    str(seeded)], cwd=work, env=env, check=True, timeout=120)
    seed = json.loads(seeded.read_text())

    log_path = work / 'gunicorn.log'
    log = open(log_path, 'wb')
    proc = subprocess.Popen(
        [sys.executable, '-m', 'gunicorn', '--preload', '--workers', '2', '--timeout', '120',
         '--bind', f'127.0.0.1:{app_port}', '--pythonpath', str(ROOT), 'app:app'],
        cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
    proxy = _load_proxy().start('127.0.0.1', app_port, proxy_port)
    internal = f'http://127.0.0.1:{app_port}'
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                if _http(internal + '/healthz', method='GET')[0] == 200:
                    break
            except OSError:
                pass
            if proc.poll() is not None or time.monotonic() > deadline:
                log.flush()
                pytest.fail('gunicorn did not start:\n' + log_path.read_text()[-4000:])
            time.sleep(0.2)
        yield {**seed, 'public': public, 'internal': internal, 'work': work,
               'log': log_path, 'tool_calls': 0}
    finally:
        proxy.shutdown()
        proxy.server_close()
        proc.terminate()
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(10)
        log.close()


def _pdf(served):
    return (served['work'] / 'seed.pdf').read_bytes()


def _rotate(base, served, headers=None, query=''):
    """POST a rotate to /api/v1 with ``headers``: ``(status, headers)``."""
    body, content_type = _multipart(_pdf(served))
    status, answer, data = _http(f'{base}/api/v1/pages/rotate{query}', body,
                                 {**(headers or {}), 'Content-Type': content_type})
    assert status == 200, data[:500]
    return answer


def _tool(served, name, args):
    message = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
               'params': {'name': name, 'arguments': args}}
    status, _headers, data = _http(served['public'] + '/mcp', json.dumps(message).encode(), {
        'Authorization': f"Bearer {served['token']}", 'MCP-Protocol-Version': '2025-11-25',
        'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'})
    assert status == 200, data
    result = json.loads(data)['result']
    if not result['isError']:
        served['tool_calls'] += 1
    return result


@pytest.mark.parametrize('via', ['proxy', 'direct'])
@pytest.mark.parametrize('header', FORGED_HEADERS)
def test_a_forged_header_stays_anonymous(served, via, header):
    base = served['public'] if via == 'proxy' else served['internal']
    for value in (str(served['user_id']), 'InternalCall', '<InternalCall user 1>'):
        answer = _rotate(base, served, headers={header: value})
        assert answer['X-Docist-Usage-Limit'] == str(ANON_LIMIT)


@pytest.mark.parametrize('via', ['proxy', 'direct'])
def test_a_forged_query_stays_anonymous(served, via):
    base = served['public'] if via == 'proxy' else served['internal']
    answer = _rotate(base, served, query=f"?docist.internal_call={served['user_id']}"
                                         f"&HTTP_DOCIST.INTERNAL_CALL={served['user_id']}")
    assert answer['X-Docist-Usage-Limit'] == str(ANON_LIMIT)


def test_a_raw_header_line_stays_anonymous(served):
    """The key written on the wire exactly, lower case and dotted, past any
    client library's header handling."""
    payload, content_type = _multipart(_pdf(served))
    port = int(served['internal'].rsplit(':', 1)[1])
    head = (f'POST /api/v1/pages/rotate HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
            f"docist.internal_call: {served['user_id']}\r\n"
            f'Content-Type: {content_type}\r\n'
            f'Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n').encode()
    with socket.create_connection(('127.0.0.1', port), timeout=60) as sock:
        sock.sendall(head + payload)
        answer = b''
        while chunk := sock.recv(65536):
            answer += chunk
    status_line, _, rest = answer.partition(b'\r\n')
    assert b' 200 ' in status_line, answer[:500]
    assert f'X-Docist-Usage-Limit: {ANON_LIMIT}'.encode() in rest.split(b'\r\n\r\n')[0]


def test_no_forged_value_ever_reached_the_key(served):
    """Run after the forgeries: the app logs any value it finds under the
    key that is not a live internal call. None did."""
    for header in FORGED_HEADERS:
        _rotate(served['public'], served, headers={header: str(served['user_id'])})
    assert 'not a live internal call' not in served['log'].read_text()


def test_a_real_tool_call_runs_as_its_user(served):
    """The positive path in the same server: and none of the forged requests
    above was counted to the account."""
    result = _tool(served, 'docist_rotate_pages', {'file_id': served['file_id'],
                                                   'angle': 90})
    assert result['isError'] is False, result
    data = result['structuredContent']
    assert data['download_url'] == f"{served['public']}/files/{data['file_id']}"
    assert data['pages'] == 2
    # This module's tool calls, and nothing else, counted to the account.
    assert data['operations_left_today'] == FREE_LIMIT - served['tool_calls']


def test_one_call_per_account_across_workers(served):
    """The test process holds the account's lane, as a call in the other
    worker would: the call is told busy at once, and costs nothing."""
    path = Path(served['work']) / 'files' / '.lanes' / f"{served['user_id']}.call"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = time.monotonic()
        busy = _tool(served, 'docist_rotate_pages', {'file_id': served['file_id'],
                                                     'angle': 90})
        assert time.monotonic() - started < 10
        assert busy['isError'] is True and 'still running' in busy['content'][0]['text']
    finally:
        os.close(fd)
    done = _tool(served, 'docist_rotate_pages', {'file_id': served['file_id'], 'angle': 90})
    assert done['isError'] is False, done
    assert done['structuredContent']['operations_left_today'] == (
        FREE_LIMIT - served['tool_calls'])
