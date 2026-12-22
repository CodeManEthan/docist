"""/api/v1 answers a PDF it can't open, and a malformed number, with a 400.

Every tool endpoint gets a damaged PDF (one that passes the magic-bytes sniff
but can't be parsed) and a password-protected one: the request is the
caller's to fix, so the answer is 400 JSON naming the problem, never the fixed
500 that means the server failed.
"""
import io

import pytest
from pypdf import PdfWriter

import app as flask_app_module

APP = flask_app_module.app
FIXED = "Docist couldn't finish this. Try again, or try another file."

DAMAGED = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"


def _encrypted():
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    writer.encrypt("docist-test", algorithm="AES-256")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.fixture
def anonymous(client):
    prev = APP.config["API_ANONYMOUS"]
    APP.config["API_ANONYMOUS"] = True
    try:
        yield client
    finally:
        APP.config["API_ANONYMOUS"] = prev


ONE_FILE = [
    ("/api/v1/watermark", {"text": "DRAFT"}),
    ("/api/v1/unlock", {"password": "docist-test"}),
]


@pytest.mark.parametrize("path,fields", ONE_FILE)
@pytest.mark.parametrize("kind", ["damaged", "encrypted"])
def test_an_unreadable_pdf_is_400(anonymous, path, fields, kind):
    if kind == "encrypted" and path.endswith("unlock"):
        pytest.skip("unlocking an encrypted PDF is the point of /unlock")
    content = DAMAGED if kind == "damaged" else _encrypted()
    data = {"file": (io.BytesIO(content), "input.pdf")}
    data.update(fields)
    response = anonymous.post(path, data=data, content_type="multipart/form-data")
    assert response.status_code == 400, response.data
    assert response.get_json()["error"] != FIXED


@pytest.mark.parametrize("kind", ["damaged", "encrypted"])
def test_merge_with_an_unreadable_pdf_is_400_naming_it(anonymous, builders, tmp_path, kind):
    good = builders.pdf(tmp_path / "good.pdf", pages=1).read_bytes()
    content = DAMAGED if kind == "damaged" else _encrypted()
    data = {"files[]": [(io.BytesIO(good), "good.pdf"),
                        (io.BytesIO(content), "broken.pdf")]}
    response = anonymous.post("/api/v1/merge", data=data,
                              content_type="multipart/form-data")
    assert response.status_code == 400, response.data
    assert "broken.pdf" in response.get_json()["error"]


@pytest.mark.parametrize("field", ["opacity", "font_size", "rotation"])
def test_watermark_non_numeric_field_is_400_in_plain_words(anonymous, builders, tmp_path, field):
    pdf = builders.pdf(tmp_path / "doc.pdf", pages=1).read_bytes()
    data = {"file": (io.BytesIO(pdf), "doc.pdf"), "text": "DRAFT", field: "abc"}
    response = anonymous.post("/api/v1/watermark", data=data,
                              content_type="multipart/form-data")
    assert response.status_code == 400, response.data
    error = response.get_json()["error"]
    assert "could not convert" not in error
    assert "number" in error
