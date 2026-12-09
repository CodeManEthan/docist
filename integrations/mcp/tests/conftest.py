"""Fixtures: a real Docist server on a local port, and a way to call the tools.

The server is the repository's own Flask app (``app.py``), started once per
test session in a child process with a throwaway SQLite database, a 1 MB
upload limit (so a "too large" upload is cheap to make) and the rate limiter
opened up. Its API keys come from ``live_server.py``.

Tools are called through the MCP SDK's in-process ``Client``, the same path a
real client's ``tools/call`` takes, so argument validation and error results
are the SDK's own. ``test_stdio.py`` drives the server over real stdio.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from docist_mcp.client import Settings
from docist_mcp.server import build_server

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SAMPLES = REPO / 'static' / 'samples'
SERVER_UPLOAD_MB = 1


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture(scope='session')
def docist(tmp_path_factory):
    """``{'url': ..., 'keys': {'good', 'limited', 'revoked'}}`` for a live server."""
    work = tmp_path_factory.mktemp('docist-server')
    keys_path = work / 'keys.json'
    port = free_port()
    env = dict(os.environ)
    env.update({
        'DATABASE_URL': f"sqlite:///{work / 'docist.db'}",
        'DOCIST_SECRET_KEY': 'mcp-tests-only',
        'DOCIST_RATE_LIMIT': '100000',
        'DOCIST_LIMIT_FREE': '1000',
        'DOCIST_MAX_UPLOAD_MB': str(SERVER_UPLOAD_MB),
        'DOCIST_API_ANONYMOUS': '0',
    })
    env.pop('FLASK_DEBUG', None)
    log = open(work / 'server.log', 'wb')
    proc = subprocess.Popen(
        [sys.executable, str(HERE / 'live_server.py'), str(REPO), str(port), str(keys_path)],
        cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
    url = f'http://127.0.0.1:{port}'
    deadline = time.monotonic() + 60
    try:
        while True:
            if proc.poll() is not None:
                raise RuntimeError('Docist exited early:\n'
                                   + (work / 'server.log').read_text(errors='replace'))
            if keys_path.exists():
                try:
                    if httpx.get(url + '/healthz', timeout=1).status_code < 500:
                        break
                except httpx.HTTPError:
                    pass
            if time.monotonic() > deadline:
                raise RuntimeError('Docist did not start:\n'
                                   + (work / 'server.log').read_text(errors='replace'))
            time.sleep(0.2)
        yield {'url': url, 'keys': json.loads(keys_path.read_text())}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


@pytest.fixture
def samples(tmp_path):
    """The repository's sample files, copied to a fresh directory per test."""
    out = {}
    for name in ('sample-report.pdf', 'sample-note.md', 'sample-chart.png'):
        shutil.copy(SAMPLES / name, tmp_path / name)
        out[name] = tmp_path / name
    return out


@pytest.fixture
def make_server(docist):
    """``make_server(key='good', **settings)`` builds a server for the live Docist."""
    def make(key='good', **overrides):
        settings = Settings(server_url=docist['url'],
                            api_key=docist['keys'].get(key, key) if key else '',
                            timeout=120)
        for field, value in overrides.items():
            setattr(settings, field, value)
        return build_server(settings)
    return make
