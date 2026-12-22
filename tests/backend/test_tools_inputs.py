"""Uploads the four single-PDF tool pages (Page Tools, Print Prep, Export,
Watermark & Security) must take or refuse with a clear message.

Reuses conftest.py's ``client`` fixture and ``build_pdf`` helper.
"""
import io

import pytest
from pypdf import PdfReader, PdfWriter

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


@pytest.fixture
def encrypted_bytes(tmp_path):
    writer = PdfWriter()
    for page in PdfReader(str(build_pdf(tmp_path / 'plain.pdf', pages=2))).pages:
        writer.add_page(page)
    writer.encrypt('secret', algorithm='AES-256')
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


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


@pytest.mark.parametrize('url,form', TOOLS)
def test_password_protected_pdf_is_named_as_such(client, encrypted_bytes, url, form):
    resp = _post(client, url, form, 'locked.pdf', encrypted_bytes)
    assert resp.status_code == 400
    assert 'password-protected' in resp.get_json()['error']


@pytest.mark.parametrize('url,form', TOOLS + [
    ('/security/run', {'operation': 'unlock', 'password': 'x'}),
    ('/security/run', {'operation': 'protect', 'password': 'x'}),
])
def test_damaged_pdf_is_a_clear_400(client, url, form):
    damaged = b'%PDF-1.7\n1 0 obj << /Type /Catalog >>\ngarbage garbage\n%%EOF'
    resp = _post(client, url, form, 'broken.pdf', damaged)
    assert resp.status_code == 400
    assert resp.get_json()['error'] == 'Could not read the PDF file.'


@pytest.mark.parametrize('operation', [
    {'operation': 'protect', 'password': 'new'},
    {'operation': 'headerfooter', 'header_left': 'x'},
    {'operation': 'bates'},
])
def test_security_stamps_refuse_a_protected_pdf_clearly(client, encrypted_bytes, operation):
    resp = _post(client, '/security/run', operation, 'locked.pdf', encrypted_bytes)
    assert resp.status_code == 400
    assert 'password-protected' in resp.get_json()['error']
