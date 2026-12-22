"""Uploads the four single-PDF tool pages (Page Tools, Print Prep, Export,
Watermark & Security) must take or refuse with a clear message.

Reuses conftest.py's ``client`` fixture and ``build_pdf`` helper.
"""
import io

import pytest
from conftest import build_pdf

# One cheap, valid request per page.
TOOLS = [
    ('/pages/run', {'operation': 'extract', 'ranges': '1'}),
    ('/print/run', {'operation': 'nup', 'n': '2'}),
    ('/export/run', {'operation': 'text'}),
    ('/security/run', {'operation': 'watermark', 'text': 'DRAFT'}),
]


def _post(client, url, form, name, content):
    data = dict(form)
    data['file'] = (io.BytesIO(content), name)
    return client.post(url, data=data, content_type='multipart/form-data')


@pytest.fixture
def pdf_bytes(tmp_path):
    return build_pdf(tmp_path / 'src.pdf', pages=2).read_bytes()


@pytest.mark.parametrize('url,form', TOOLS)
@pytest.mark.parametrize('name', ['отчёт.pdf', '😀.pdf', '報告.PDF'])
def test_pdf_named_without_latin_letters_is_taken(client, pdf_bytes, url, form, name):
    resp = _post(client, url, form, name, pdf_bytes)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['filename']


@pytest.mark.parametrize('url,form', TOOLS)
def test_very_long_file_name_is_taken(client, pdf_bytes, url, form):
    resp = _post(client, url, form, 'a' * 250 + '.pdf', pdf_bytes)
    assert resp.status_code == 200, resp.get_json()
    assert len(resp.get_json()['filename']) < 200
