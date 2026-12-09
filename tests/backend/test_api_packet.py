"""POST /api/v1/packet: the Packet Builder through the REST API.

One multipart request carries ``files[]`` and the packet description
(``packet``, JSON). The endpoint converts and builds from its own uploads in
the request's temporary directory with the website's ``packet_pipeline``.
These tests pin down what it adds: key auth, the daily limit at one operation
per build, the per-build cap and the file cap, the packet refusal codes, the
1-based page syntax, the file in the response body, and nothing left on disk.

The website's packet routes keep their own tests (test_packet_routes.py,
test_staging.py), unchanged.
"""
import io
import json
import os
import time
import tracemalloc

import pytest
from pypdf import PdfReader, PdfWriter

import app as flask_app_module
import packet_helpers as ph
from models import ApiKey, Usage, User, db
from pdf_ops import limits
from pdf_ops import packet as packet_mod
from routes import api_packet
from utils import uploads
from utils.metering import today

APP = flask_app_module.app
URL = "/api/v1/packet"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def key_for(user):
    with APP.app_context():
        raw, _ = ApiKey.issue(db.session.get(User, user.id), "test")
        db.session.commit()
    return raw


def auth(raw):
    return {"Authorization": f"Bearer {raw}"}


def post(client, files, description, headers=None, raw_packet=None):
    """POST ``files`` ({name: bytes}) and ``description`` (dumped to JSON
    unless ``raw_packet`` gives the field as is)."""
    data = {"files[]": [(io.BytesIO(body), name) for name, body in files.items()]}
    if raw_packet is not None:
        data["packet"] = raw_packet
    elif description is not None:
        data["packet"] = json.dumps(description)
    return client.post(URL, data=data, content_type="multipart/form-data",
                       headers=headers or {})


def one_section(*items, **packet):
    return {"sections": [{"items": list(items)}], **packet}


def refusal(response, status, code):
    assert response.status_code == status, (response.status_code, response.data[:400])
    body = response.get_json()
    assert body["code"] == code, body
    assert isinstance(body["error"], str) and body["error"]
    return body


def texts(response):
    return [page.extract_text() or "" for page in PdfReader(io.BytesIO(response.data)).pages]


def big_pdf(padding):
    """A one-page PDF of more than ``padding`` bytes."""
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    writer.add_metadata({"/Subject": "x" * padding})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def nothing_left(client):
    """No result in output/, nothing staged."""
    assert os.listdir(client.output_dir) == []
    assert ph.entry_names(client) == []


@pytest.fixture
def anonymous(client):
    """Keyless API calls allowed, as the live demo runs."""
    APP.config["API_ANONYMOUS"] = True
    try:
        yield client
    finally:
        APP.config["API_ANONYMOUS"] = False


@pytest.fixture
def keyed(client, make_user):
    """A verified free user and a live key for them: ``(user, headers)``."""
    user = make_user(email="owner@x.io")
    return user, auth(key_for(user))


@pytest.fixture
def no_jobs(monkeypatch):
    """Record any job the endpoint would start, and start none."""
    jobs = []
    monkeypatch.setattr(api_packet, "run_in_job", lambda *a: jobs.append(a))
    return jobs


@pytest.fixture
def mixed(tmp_path, builders):
    """One file of each kind a packet mixes: PDF, Word, Markdown, PNG."""
    pdf = builders.pdf(tmp_path / "report.pdf", pages=2, marker=builders.PDF_MARKER_A)
    docx = builders.docx(tmp_path / "letter.docx")
    md = builders.markdown(tmp_path / "notes.md")
    png = builders.png(tmp_path / "chart.png")
    return {p.name: p.read_bytes() for p in (pdf, docx, md, png)}


A = {"a.pdf": ph.pdf_bytes(2, marker="A")}


# --------------------------------------------------------------------------
# The happy path
# --------------------------------------------------------------------------
def test_cover_dividers_and_contents_from_mixed_files(client, keyed, mixed, builders):
    _user, headers = keyed
    description = {
        "title": "ignored when there is a cover",
        "cover": {"title": "Application Packet", "subtitle": "Sam Doe", "date": "2026-12-09"},
        "options": {"contents": True, "page_numbers": True, "paper": "a4"},
        "sections": [
            {"title": "Letters", "divider": True, "items": [
                {"file": "letter.docx", "label": "Cover letter"},
                {"file": "notes.md"},
            ]},
            {"title": "Evidence", "divider": True, "items": [
                {"file": "report.pdf", "pages": "2,1", "rotate": 90},
                {"kind": "blank"},
                {"file": "chart.png"},
            ]},
        ],
    }
    response = post(client, mixed, description, headers)
    assert response.status_code == 200, response.get_json()
    assert response.mimetype == "application/pdf"
    assert "Application_Packet.pdf" in response.headers["Content-Disposition"]

    reader = PdfReader(io.BytesIO(response.data))
    assert response.headers["X-Docist-Pages"] == str(len(reader.pages))
    pages = texts(response)
    assert "Application Packet" in pages[0] and "Sam Doe" in pages[0]
    # The contents page lists both sections and every file by its label.
    for title in ("Letters", "Evidence", "Cover letter", "notes.md", "report.pdf", "chart.png"):
        assert title in pages[1], title
    assert "Letters" in pages[2]                      # the first divider
    assert any(builders.DOCX_HEADING in t for t in pages[3:])
    assert any(builders.MD_HEADING in t for t in pages[3:])
    # The PDF's second page, then its first, both turned; a blank; the image.
    evidence = next(i for i, t in enumerate(pages) if i > 2 and "Evidence" in t
                    and builders.PDF_MARKER_A not in t)
    assert builders.PDF_MARKER_A in pages[evidence + 1]
    assert builders.PDF_MARKER_A in pages[evidence + 2]
    assert reader.pages[evidence + 1].rotation == 90
    assert reader.pages[evidence + 2].rotation == 90
    assert len(reader.pages) == evidence + 5
    # A4 for the generated pages and the converted files.
    assert abs(float(reader.pages[0].mediabox.width) - 595.28) < 1
    docx_page = next(i for i, t in enumerate(pages) if builders.DOCX_HEADING in t)
    assert abs(float(reader.pages[docx_page].mediabox.width) - 595.28) < 1
    # One bookmark per section, with its files under it.
    outline = reader.outline
    assert [o.title for o in outline if not isinstance(o, list)] == ["Letters", "Evidence"]
    nested = [o for o in outline if isinstance(o, list)]
    assert [o.title for o in nested[1]] == ["report.pdf", "chart.png"]
    nothing_left(client)


def test_ids_and_kinds_are_optional_and_the_label_defaults_to_the_name(anonymous):
    files = {"a.pdf": ph.pdf_bytes(1, marker="A"), "b.pdf": ph.pdf_bytes(1, marker="B")}
    response = post(anonymous, files, one_section({"file": "b.pdf"}, {"file": "a.pdf"},
                                                  options={"page_numbers": False}))
    assert response.status_code == 200, response.get_json()
    pages = texts(response)
    assert "B-p0" in pages[0] and "A-p0" in pages[1]
    reader = PdfReader(io.BytesIO(response.data))
    assert [o.title for o in reader.outline if not isinstance(o, list)] == ["b.pdf", "a.pdf"]
    assert "packet.pdf" in response.headers["Content-Disposition"]
    nothing_left(anonymous)


def test_the_packet_title_names_the_download_without_a_cover(anonymous):
    response = post(anonymous, A, one_section({"file": "a.pdf"}, title="Term 2 handouts"))
    assert response.status_code == 200
    assert "Term_2_handouts.pdf" in response.headers["Content-Disposition"]


@pytest.mark.parametrize("spec,expected", [
    ("3,1-2", ["X-p2", "X-p0", "X-p1"]),
    ("2", ["X-p1"]),
    ("1-3", ["X-p0", "X-p1", "X-p2"]),
    (" 3 , 3 ,1", ["X-p2", "X-p2", "X-p0"]),
])
def test_pages_are_1_based_ranges_in_the_order_written(anonymous, spec, expected):
    files = {"x.pdf": ph.pdf_bytes(3, marker="X")}
    response = post(anonymous, files, one_section({"file": "x.pdf", "pages": spec},
                                                  options={"page_numbers": False}))
    assert response.status_code == 200, response.get_json()
    pages = texts(response)
    assert len(pages) == len(expected)
    for text, marker in zip(pages, expected):
        assert marker in text


def test_rotate_without_pages_turns_every_page(anonymous):
    files = {"x.pdf": ph.pdf_bytes(3, marker="X")}
    response = post(anonymous, files, one_section({"file": "x.pdf", "rotate": 270}))
    assert response.status_code == 200, response.get_json()
    reader = PdfReader(io.BytesIO(response.data))
    assert [p.rotation for p in reader.pages] == [270, 270, 270]


def test_one_file_used_twice_is_uploaded_once(anonymous):
    files = {"a.pdf": ph.pdf_bytes(3)}
    description = one_section({"file": "a.pdf", "pages": "3"}, {"kind": "blank"},
                              {"file": "a.pdf", "pages": "1"})
    response = post(anonymous, files, description)
    assert response.status_code == 200, response.get_json()
    assert response.headers["X-Docist-Pages"] == "3"


def test_the_website_packet_routes_are_not_used(anonymous, monkeypatch):
    from routes import packet_build, packet_stage

    def boom(*args, **kwargs):
        raise AssertionError("the website's packet code ran")

    monkeypatch.setattr(packet_stage, "run_in_job", boom)
    monkeypatch.setattr(packet_build, "run_in_job", boom)
    assert post(anonymous, A, one_section({"file": "a.pdf"})).status_code == 200


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
def test_no_key_is_401(client):
    response = post(client, A, one_section({"file": "a.pdf"}))
    assert response.status_code == 401
    assert response.get_json() == {"error": "API key required. Create one at /account."}


@pytest.mark.parametrize("header", ["Bearer wrong-key", "Bearer ", "Basic abc"])
def test_a_bad_key_is_401_even_when_keyless_calls_are_on(anonymous, header):
    response = post(anonymous, A, one_section({"file": "a.pdf"}), {"Authorization": header})
    assert response.status_code == 401
    assert response.get_json() == {"error": "Invalid or revoked API key."}


def test_a_revoked_key_is_401(client, keyed):
    user, headers = keyed
    with APP.app_context():
        ApiKey.revoke_all(db.session.get(User, user.id))
        db.session.commit()
    assert post(client, A, one_section({"file": "a.pdf"}), headers).status_code == 401


def test_the_browser_session_does_not_authenticate_it(client, make_user, login):
    login(client, make_user())
    assert post(client, A, one_section({"file": "a.pdf"})).status_code == 401


def test_it_is_listed_and_documented(client):
    assert URL in client.get("/api/v1/formats").get_json()["operations"]
    body = client.get("/api").get_data(as_text=True)
    assert f'<span class="verb">POST</span>{URL}</h2>' in body


# --------------------------------------------------------------------------
# The daily limit: one operation per build, as on the website
# --------------------------------------------------------------------------
def test_a_build_costs_one_operation_and_a_refusal_none(client, keyed, metered):
    metered(free=3)
    _user, headers = keyed
    files = {"a.pdf": ph.pdf_bytes(2), "b.md": b"# B\n"}
    ok = post(client, files, one_section({"file": "a.pdf"}, {"file": "b.md"}), headers)
    assert ok.status_code == 200
    assert ok.headers["X-Docist-Usage-Limit"] == "3"
    assert ok.headers["X-Docist-Usage-Remaining"] == "2"
    bad = post(client, files, one_section({"file": "a.pdf", "pages": "7"},
                                          {"file": "b.md"}), headers)
    assert bad.status_code == 400
    assert bad.headers["X-Docist-Usage-Remaining"] == "2"
    with APP.app_context():
        assert db.session.query(Usage).one().count == 1


def test_over_the_daily_limit_is_429_with_no_work(client, keyed, metered, no_jobs):
    metered(free=3)
    user, headers = keyed
    with APP.app_context():
        db.session.add(Usage(subject=f"u:{user.id}", day=today(), count=3))
        db.session.commit()
    response = post(client, A, one_section({"file": "a.pdf"}), headers)
    body = refusal(response, 429, "daily_limit")
    assert body["limit"] == 3 and body["used"] == 3
    assert int(response.headers["Retry-After"]) > 0
    assert no_jobs == []


def test_keyless_calls_count_against_the_guest_limit(anonymous, metered):
    metered(anon=1)
    assert post(anonymous, A, one_section({"file": "a.pdf"})).status_code == 200
    refusal(post(anonymous, A, one_section({"file": "a.pdf"})), 429, "daily_limit")


# --------------------------------------------------------------------------
# Size and count limits
# --------------------------------------------------------------------------
def test_the_per_build_cap_is_the_website_packet_builders(client, make_user):
    assert "api.api_packet" in uploads.PAID_ENDPOINTS
    free, paid = make_user(email="f@x.io"), make_user(email="p@x.io", plan="monthly")
    with APP.app_context():
        for user, limit in ((free, uploads.free_limit_bytes()), (paid, uploads.paid_limit_bytes())):
            user = db.session.get(User, user.id)
            assert api_packet.build_cap(user) == limit
            assert uploads.limit_bytes(user, "api.api_packet") == limit
            assert api_packet.build_cap(user) == uploads.limit_bytes(user, "packet_stage.stage")


def test_a_paid_key_may_send_more_than_the_free_limit(client, make_user, monkeypatch):
    monkeypatch.setitem(APP.config, "MAX_CONTENT_LENGTH", 4000)
    monkeypatch.setitem(APP.config, "MAX_CONTENT_LENGTH_PAID", 400000)
    big = {"a.pdf": big_pdf(6000)}
    free = auth(key_for(make_user(email="f@x.io")))
    paid = auth(key_for(make_user(email="p@x.io", plan="monthly")))
    refusal(post(client, big, one_section({"file": "a.pdf"}), free), 413, "upload_too_large")
    response = post(client, big, one_section({"file": "a.pdf"}), paid)
    assert response.status_code == 200, response.get_json()


def test_files_only_the_free_limit_bounds_share_it_across_the_request(
        client, make_user, monkeypatch, no_jobs):
    monkeypatch.setitem(APP.config, "MAX_CONTENT_LENGTH", 4000)
    monkeypatch.setitem(APP.config, "MAX_CONTENT_LENGTH_PAID", 400000)
    paid = auth(key_for(make_user(email="p@x.io", plan="monthly")))
    files = {"a.md": b"# A\n" + b"a" * 3000, "b.md": b"# B\n" + b"b" * 3000}
    body = refusal(post(client, files, one_section({"file": "a.md"}, {"file": "b.md"}), paid),
                   400, "rejected")
    assert "in one request" in body["error"]
    assert no_jobs == []


def test_over_100_files_is_too_large_before_any_work(anonymous, no_jobs):
    files = {f"f{n}.pdf": ph.pdf_bytes(1) for n in range(101)}
    description = one_section(*({"file": name} for name in files))
    body = refusal(post(anonymous, files, description), 400, "too_large")
    assert body["limit_files"] == 100 and body["items"] == []
    assert no_jobs == []


def test_100_files_are_fine(anonymous):
    files = {f"f{n}.pdf": ph.pdf_bytes(1, marker=f"F{n}") for n in range(100)}
    description = one_section(*({"file": name} for name in files))
    response = post(anonymous, files, description)
    assert response.status_code == 200, response.get_json()
    assert response.headers["X-Docist-Pages"] == "100"


def test_pdfs_over_the_per_build_cap_are_too_large(anonymous, monkeypatch):
    size = len(ph.pdf_bytes(1, marker="a"))
    monkeypatch.setattr(api_packet, "build_cap", lambda user: size + 10)
    files = {"a.pdf": ph.pdf_bytes(1, marker="a"), "b.pdf": ph.pdf_bytes(1, marker="b")}
    body = refusal(post(anonymous, files, one_section({"file": "a.pdf"}, {"file": "b.pdf"})),
                   400, "too_large")
    assert body["limit_bytes"] == size + 10 and "file" not in body
    nothing_left(anonymous)


def test_one_file_over_the_per_build_cap_is_named(anonymous, monkeypatch):
    monkeypatch.setattr(api_packet, "build_cap", lambda user: 100)
    body = refusal(post(anonymous, A, one_section({"file": "a.pdf"})), 400, "too_large")
    assert body["file"] == "a.pdf" and body["limit_bytes"] == 100


def test_a_converted_file_counts_as_the_pdf_it_becomes(anonymous, monkeypatch, tmp_path,
                                                       builders):
    png = builders.png(tmp_path / "chart.png").read_bytes()
    monkeypatch.setattr(api_packet, "build_cap", lambda user: len(png) + 1)
    # The image is under the cap as sent; as a PDF it is over it.
    body = refusal(post(anonymous, {"chart.png": png}, one_section({"file": "chart.png"})),
                   400, "too_large")
    assert body["file"] == "chart.png"


def test_a_body_over_the_upload_limit_is_413(anonymous, monkeypatch):
    monkeypatch.setitem(APP.config, "MAX_CONTENT_LENGTH", 2000)
    response = post(anonymous, {"a.pdf": ph.pdf_bytes(1) + b" " * 4000},
                    one_section({"file": "a.pdf"}))
    refusal(response, 413, "upload_too_large")


def test_a_description_over_1_mib_is_413(anonymous):
    response = post(anonymous, A, None, raw_packet="x" * (limits.FORM_FIELD_BYTES + 1))
    refusal(response, 413, "upload_too_large")


# --------------------------------------------------------------------------
# Refusals of the description, before any work
# --------------------------------------------------------------------------
@pytest.mark.parametrize("raw", ["not json", "[1, 2]", '"text"', "{"])
def test_a_description_that_is_not_a_json_object_is_invalid(anonymous, raw, no_jobs):
    body = refusal(post(anonymous, A, None, raw_packet=raw), 400, "invalid")
    assert body["items"] == []
    assert no_jobs == []


@pytest.mark.parametrize("description", [
    {},
    {"sections": "nope"},
    {"sections": [["not", "a", "section"]]},
    {"sections": [{"items": "nope"}]},
    {"sections": [{"title": 5, "items": []}]},
    {"sections": [{"divider": "yes", "items": []}]},
    {"cover": "Title", "sections": []},
    {"cover": {"title": 7}, "sections": []},
    {"options": {"paper": "legal"}, "sections": []},
    {"options": {"contents": "yes"}, "sections": []},
    {"options": {"start_number": 0}, "sections": []},
    {"options": {"number_position": "middle"}, "sections": []},
    {"options": [], "sections": []},
], ids=lambda d: json.dumps(d)[:40])
def test_a_malformed_packet_is_invalid_before_any_work(anonymous, no_jobs, description):
    body = refusal(post(anonymous, {}, description), 400, "invalid")
    assert isinstance(body["items"], list)
    assert no_jobs == []


@pytest.mark.parametrize("item", [
    {"id": "x", "kind": "video", "file": "a.pdf"},
    {"id": "x", "file": "a.pdf", "label": 3},
    {"id": "x", "file": "a.pdf", "pages": [{"src": 0}]},
    {"id": "x", "file": "a.pdf", "pages": 1},
    {"id": "x", "file": "a.pdf", "pages": ""},
    {"id": "x", "file": "a.pdf", "pages": "0"},
    {"id": "x", "file": "a.pdf", "pages": "2-1"},
    {"id": "x", "file": "a.pdf", "pages": "1,,2"},
    {"id": "x", "file": "a.pdf", "pages": "one"},
    {"id": "x", "file": "a.pdf", "rotate": 45},
    {"id": "x", "file": "a.pdf", "rotate": "90"},
    {"id": "x", "file": "a.pdf", "rotate": True},
], ids=lambda d: json.dumps(d)[:50])
def test_a_malformed_item_is_invalid_and_named_before_any_work(anonymous, no_jobs, item):
    files = {"a.pdf": ph.pdf_bytes(2), "b.pdf": ph.pdf_bytes(1, marker="B")}
    body = refusal(post(anonymous, files, one_section(item, {"id": "ok", "file": "b.pdf"})),
                   400, "invalid")
    assert body["items"] == [{"id": "x", "code": "invalid"}]
    assert no_jobs == []


def test_browser_page_refs_are_not_the_api_syntax(anonymous):
    """The website's 0-based ``{src, rot}`` refs and ``src_pages`` are not
    part of the API: ``pages`` is a range string, and a stray ``src_pages``
    is ignored."""
    description = one_section({"id": "x", "file": "a.pdf", "src_pages": 9, "pages": "2"},
                              options={"page_numbers": False})
    response = post(anonymous, A, description)
    assert response.status_code == 200, response.get_json()
    assert "A-p1" in texts(response)[0]


def test_two_items_with_one_id_are_invalid(anonymous):
    description = one_section({"id": "x", "file": "a.pdf"}, {"id": "x", "kind": "blank"})
    body = refusal(post(anonymous, A, description), 400, "invalid")
    assert body["items"] == [{"id": "x", "code": "invalid"}]


def test_an_item_naming_no_upload_is_invalid_and_named(anonymous, no_jobs):
    description = one_section({"file": "a.pdf"}, {"id": "missing", "file": "b.pdf"},
                              {"id": "nameless", "kind": "file"})
    body = refusal(post(anonymous, A, description), 400, "invalid")
    assert body["items"] == [{"id": "missing", "code": "invalid"},
                             {"id": "nameless", "code": "invalid"}]
    assert "uploaded" in body["error"]
    assert no_jobs == []


def test_generated_ids_skip_the_ones_given(anonymous):
    description = one_section({"id": "i1", "file": "a.pdf"}, {"file": "nope.pdf"})
    body = refusal(post(anonymous, A, description), 400, "invalid")
    assert body["items"] == [{"id": "i2", "code": "invalid"}]


@pytest.mark.parametrize("files,description,needle", [
    (A, None, "'packet' form field"),
    ({**A, "b.pdf": ph.pdf_bytes(1, marker="B")}, one_section({"file": "a.pdf"}), "b.pdf"),
])
def test_form_problems_are_bad_request(anonymous, no_jobs, files, description, needle):
    body = refusal(post(anonymous, files, description), 400, "bad_request")
    assert needle in body["error"]
    assert no_jobs == []


def test_two_uploads_with_one_name_are_bad_request(anonymous):
    data = {"files[]": [(io.BytesIO(ph.pdf_bytes(1)), "a.pdf"),
                        (io.BytesIO(ph.pdf_bytes(1, marker="other")), "a.pdf")],
            "packet": json.dumps(one_section({"file": "a.pdf"}))}
    response = anonymous.post(URL, data=data, content_type="multipart/form-data")
    assert "a.pdf" in refusal(response, 400, "bad_request")["error"]


def test_a_type_docist_cannot_read_is_rejected_before_any_work(anonymous, no_jobs):
    files = {"a.pdf": ph.pdf_bytes(1), "thing.exe": b"\x00\x01"}
    body = refusal(post(anonymous, files, one_section({"file": "a.pdf"}, {"file": "thing.exe"})),
                   400, "rejected")
    assert "thing.exe" in body["error"] and body["file"] == "thing.exe"
    assert no_jobs == []


# --------------------------------------------------------------------------
# Refusals from the work
# --------------------------------------------------------------------------
def test_a_page_past_the_last_is_out_of_range(anonymous):
    description = one_section({"id": "x", "file": "a.pdf", "pages": "1,3"},
                              {"id": "y", "file": "a.pdf", "pages": "2"})
    body = refusal(post(anonymous, A, description), 400, "out_of_range")
    assert body["items"] == [{"id": "x", "code": "out_of_range"}]
    nothing_left(anonymous)


def test_a_packet_with_no_pages_is_empty(anonymous):
    body = refusal(post(anonymous, {}, {"cover": {"title": "Only a cover"},
                                        "sections": [{"items": []}]}), 400, "empty")
    assert body["items"] == []


def test_over_the_output_page_cap_is_too_large(anonymous, monkeypatch):
    """The pipeline's own count: the files' 2 pages fit the cap of 3, the
    cover and contents page take it past."""
    monkeypatch.setattr(packet_mod, "MAX_OUTPUT_PAGES", 3)
    description = one_section({"file": "a.pdf"}, cover={"title": "T"},
                              options={"contents": True})
    body = refusal(post(anonymous, A, description), 400, "too_large")
    assert body["items"] == []


def test_whole_files_past_the_page_cap_stop_before_the_build(anonymous, monkeypatch):
    """In the job, the file items' pages are counted as they are bound, and
    the packet is refused once they pass the cap, before the build."""
    monkeypatch.setattr(packet_mod, "MAX_OUTPUT_PAGES", 3)
    monkeypatch.setattr(api_packet, "packet_pipeline",
                        lambda *a: pytest.fail("the build should not run"))
    description = one_section({"file": "a.pdf"}, {"file": "a.pdf", "rotate": 90})
    body = refusal(post(anonymous, A, description), 400, "too_large")
    assert body["items"] == [] and body["limit_pages"] == 3
    nothing_left(anonymous)


def test_page_choices_past_the_cap_in_the_job_stop_before_listing(anonymous, monkeypatch):
    """The job lists a page choice only up to the pages left under the cap."""
    monkeypatch.setattr(packet_mod, "MAX_OUTPUT_PAGES", 3)
    monkeypatch.setattr(api_packet, "packet_pipeline",
                        lambda *a: pytest.fail("the build should not run"))
    # Past the description's check (which counted 0 pages for the whole
    # file), the whole file's 2 pages leave 1 for "1,2".
    description = one_section({"file": "a.pdf"}, {"file": "a.pdf", "pages": "1,2"})
    body = refusal(post(anonymous, A, description), 400, "too_large")
    assert body["limit_pages"] == 3


def _post_measured(client, files, description):
    """POST under tracemalloc: ``(response, peak bytes, seconds)``."""
    start = time.perf_counter()
    tracemalloc.start()
    try:
        response = post(client, files, description)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return response, peak, time.perf_counter() - start


def test_a_huge_page_range_is_refused_before_any_work(anonymous, no_jobs):
    """A range is counted, never listed: two billion pages cost nothing."""
    description = one_section({"id": "x", "file": "a.pdf", "pages": "1-999999"})
    response, peak, seconds = _post_measured(anonymous, A, description)
    body = refusal(response, 400, "too_large")
    assert body["items"] == [{"id": "x", "code": "too_large"}]
    assert body["limit_pages"] == 2000
    assert no_jobs == []
    assert peak < 8 * 1024 * 1024 and seconds < 5

    description = one_section({"id": "x", "file": "a.pdf", "pages": "1-2000000000"})
    response, peak, seconds = _post_measured(anonymous, A, description)
    body = refusal(response, 400, "invalid")
    assert body["items"] == [{"id": "x", "code": "invalid"}]
    assert no_jobs == []
    assert peak < 8 * 1024 * 1024 and seconds < 5


def test_a_page_number_past_the_highest_allowed_is_invalid(anonymous, no_jobs):
    for spec in (str(api_packet.MAX_PAGE_NUMBER + 1), "1-" + "9" * 5000):
        body = refusal(post(anonymous, A, one_section({"id": "x", "file": "a.pdf",
                                                       "pages": spec})), 400, "invalid")
        assert body["items"] == [{"id": "x", "code": "invalid"}]
    assert no_jobs == []


def test_page_choices_past_the_cap_together_are_too_large(anonymous, no_jobs):
    description = one_section({"id": "x", "file": "a.pdf", "pages": "1-1000"},
                              {"id": "y", "file": "a.pdf", "pages": "1-1001"})
    body = refusal(post(anonymous, A, description), 400, "too_large")
    assert body["items"] == [] and body["limit_pages"] == 2000
    assert no_jobs == []


def test_many_repeats_are_refused_without_reading_them_all(anonymous, no_jobs):
    """Short ranges repeated up to the description's size are refused from
    the count, not by listing them."""
    spec = ",".join(["1-2"] * 150_000)                # about 600 KB
    description = one_section({"id": "x", "file": "a.pdf", "pages": spec})
    response, peak, seconds = _post_measured(anonymous, A, description)
    body = refusal(response, 400, "too_large")
    assert body["items"] == [{"id": "x", "code": "too_large"}]
    assert no_jobs == []
    assert seconds < 5


def test_repeats_up_to_the_page_cap_still_build(anonymous):
    description = one_section({"file": "a.pdf", "pages": ",".join(["1-2"] * 999)},
                              {"file": "a.pdf", "pages": "2,1"},
                              options={"page_numbers": False})
    response = post(anonymous, A, description)
    assert response.status_code == 200, response.get_json()
    assert response.headers["X-Docist-Pages"] == "2000"
    assert len(PdfReader(io.BytesIO(response.data)).pages) == 2000


def test_a_limit_in_the_job_is_limit(anonymous, monkeypatch):
    def hog(*args):
        raise MemoryError("simulated")

    monkeypatch.setattr(api_packet, "packet_pipeline", hog)
    body = refusal(post(anonymous, A, one_section({"file": "a.pdf"})), 400, "limit")
    assert body["error"] == limits.memory_message() and body["items"] == []
    nothing_left(anonymous)


def test_a_server_failure_is_a_500_with_a_code(anonymous, monkeypatch):
    def broken(work, tmpdir):
        raise OSError("disk")

    monkeypatch.setattr(api_packet, "run_in_job", broken)
    body = refusal(post(anonymous, A, one_section({"file": "a.pdf"})), 500, "server_error")
    assert "disk" not in body["error"]


@pytest.mark.parametrize("name,data,code", [
    ("evil.pdf", b"MZ\x90\x00 not a pdf", "rejected"),
    ("bad.pdf", b"%PDF-1.4\nnot a pdf at all\n", "unreadable"),
])
def test_a_file_docist_cannot_use_is_named(anonymous, name, data, code):
    files = {"a.pdf": ph.pdf_bytes(1), name: data}
    body = refusal(post(anonymous, files, one_section({"file": "a.pdf"}, {"file": name})),
                   400, code)
    assert body["file"] == name
    nothing_left(anonymous)


def test_a_file_that_will_not_convert_is_rejected_and_named(anonymous, monkeypatch):
    from converters import ConversionError

    def fails(src, dst, opts):
        raise ConversionError("Could not convert notes.md: it is broken.")

    monkeypatch.setattr(api_packet, "get_converter", lambda ext: fails)
    files = {**A, "notes.md": b"# Notes\n"}
    body = refusal(post(anonymous, files, one_section({"file": "a.pdf"}, {"file": "notes.md"})),
                   400, "rejected")
    assert body["file"] == "notes.md" and "it is broken" in body["error"]


def test_a_converter_crash_gives_no_library_text(anonymous, monkeypatch):
    def crashes(src, dst, opts):
        raise RuntimeError("/srv/secret/path exploded")

    monkeypatch.setattr(api_packet, "get_converter", lambda ext: crashes)
    files = {**A, "notes.md": b"# Notes\n"}
    body = refusal(post(anonymous, files, one_section({"file": "a.pdf"}, {"file": "notes.md"})),
                   400, "rejected")
    assert body["file"] == "notes.md" and "/srv" not in body["error"]


def test_a_password_protected_pdf_is_encrypted(anonymous):
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)
    body = refusal(post(anonymous, {"locked.pdf": buf.getvalue()},
                        one_section({"file": "locked.pdf"})), 400, "encrypted")
    assert body["file"] == "locked.pdf"


# --------------------------------------------------------------------------
# Results belong to their caller
# --------------------------------------------------------------------------
def test_the_result_exists_only_in_its_response(client, make_user):
    owner_headers = auth(key_for(make_user(email="owner@x.io")))
    response = post(client, {"a.pdf": ph.pdf_bytes(2, marker="Private")},
                    one_section({"file": "a.pdf"}), owner_headers)
    assert response.status_code == 200
    nothing_left(client)
    assert "filename" not in (response.get_json(silent=True) or {})
