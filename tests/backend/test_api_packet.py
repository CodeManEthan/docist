"""POST /api/v1/packet: the Packet Builder through the REST API.

One multipart request carries ``files[]`` and the packet description
(``packet``, JSON). The endpoint stages and builds through the same calls as
the browser's /packet/stage and /packet/build, so these tests pin down what
the API door adds: key auth, the daily limit at one operation per build, the
staging caps shared with the browser, the browser's refusal codes, the file
in the response body, and nothing left behind for anyone to fetch.

The browser routes keep their own tests (test_packet_routes.py,
test_staging.py), unchanged.
"""
import io
import json
import multiprocessing
import os

import pytest
from pypdf import PdfReader, PdfWriter

import app as flask_app_module
import packet_helpers as ph
from models import ApiKey, Usage, User, db
from pdf_ops import limits
from routes import packet_build, packet_stage
from utils import staging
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


def entries(client):
    return ph.entry_names(client)


def store():
    return staging.Store.from_config(APP.config)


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
def mixed(tmp_path, builders):
    """One file of each kind a packet mixes: PDF, Word, Markdown, PNG."""
    pdf = builders.pdf(tmp_path / "report.pdf", pages=2, marker=builders.PDF_MARKER_A)
    docx = builders.docx(tmp_path / "letter.docx")
    md = builders.markdown(tmp_path / "notes.md")
    png = builders.png(tmp_path / "chart.png")
    return {p.name: p.read_bytes() for p in (pdf, docx, md, png)}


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
                {"file": "report.pdf", "pages": [{"src": 1}, {"src": 0, "rot": 90}]},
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
    # The PDF's pages in the order the description gave, then a blank, then the image.
    evidence = next(i for i, t in enumerate(pages) if i > 2 and "Evidence" in t
                    and builders.PDF_MARKER_A not in t)
    assert builders.PDF_MARKER_A in pages[evidence + 1]
    assert reader.pages[evidence + 2].rotation == 90
    assert len(reader.pages) == evidence + 5
    # A4 for the generated pages and the converted files.
    assert abs(float(reader.pages[0].mediabox.width) - 595.28) < 1
    # One bookmark per section, with its files under it.
    outline = reader.outline
    assert [o.title for o in outline if not isinstance(o, list)] == ["Letters", "Evidence"]

    # Nothing stored: no result in output/, nothing left staged.
    assert os.listdir(client.output_dir) == []
    assert entries(client) == []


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


def test_one_file_used_twice_is_uploaded_once(anonymous):
    files = {"a.pdf": ph.pdf_bytes(3)}
    description = one_section({"file": "a.pdf", "pages": [{"src": 2}]}, {"kind": "blank"},
                              {"file": "a.pdf", "pages": [{"src": 0}]})
    response = post(anonymous, files, description)
    assert response.status_code == 200, response.get_json()
    assert response.headers["X-Docist-Pages"] == "3"
    assert entries(anonymous) == []


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
def test_no_key_is_401(client):
    response = post(client, {"a.pdf": ph.pdf_bytes(1)}, one_section({"file": "a.pdf"}))
    assert response.status_code == 401
    assert response.get_json() == {"error": "API key required. Create one at /account."}
    assert entries(client) == []


@pytest.mark.parametrize("header", ["Bearer wrong-key", "Bearer ", "Basic abc"])
def test_a_bad_key_is_401_even_when_keyless_calls_are_on(anonymous, header):
    response = post(anonymous, {"a.pdf": ph.pdf_bytes(1)}, one_section({"file": "a.pdf"}),
                    {"Authorization": header})
    assert response.status_code == 401
    assert response.get_json() == {"error": "Invalid or revoked API key."}
    assert entries(anonymous) == []


def test_a_revoked_key_is_401(client, keyed):
    user, headers = keyed
    with APP.app_context():
        ApiKey.revoke_all(db.session.get(User, user.id))
        db.session.commit()
    response = post(client, {"a.pdf": ph.pdf_bytes(1)}, one_section({"file": "a.pdf"}), headers)
    assert response.status_code == 401


def test_the_browser_session_does_not_authenticate_it(client, make_user, login):
    login(client, make_user())
    response = post(client, {"a.pdf": ph.pdf_bytes(1)}, one_section({"file": "a.pdf"}))
    assert response.status_code == 401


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
    bad = post(client, files, one_section({"file": "a.pdf", "pages": [{"src": 7}]},
                                          {"file": "b.md"}), headers)
    assert bad.status_code == 400
    assert bad.headers["X-Docist-Usage-Remaining"] == "2"


def test_over_the_daily_limit_is_429_with_no_work(client, keyed, metered, monkeypatch):
    metered(free=3)
    user, headers = keyed
    with APP.app_context():
        db.session.add(Usage(subject=f"u:{user.id}", day=today(), count=3))
        db.session.commit()
    jobs = []
    monkeypatch.setattr(packet_stage, "run_in_job", lambda *a: jobs.append(a))
    response = post(client, {"a.pdf": ph.pdf_bytes(1)}, one_section({"file": "a.pdf"}), headers)
    body = refusal(response, 429, "daily_limit")
    assert body["limit"] == 3 and body["used"] == 3
    assert int(response.headers["Retry-After"]) > 0
    assert jobs == [] and entries(client) == []


def test_keyless_calls_count_against_the_guest_limit(anonymous, metered):
    metered(anon=1)
    files = {"a.pdf": ph.pdf_bytes(1)}
    assert post(anonymous, files, one_section({"file": "a.pdf"})).status_code == 200
    refusal(post(anonymous, files, one_section({"file": "a.pdf"})), 429, "daily_limit")


# --------------------------------------------------------------------------
# Staging caps: the same per-subject quota as the browser's stage
# --------------------------------------------------------------------------
def test_over_the_staging_quota_names_the_file_and_stages_nothing(anonymous, monkeypatch):
    monkeypatch.setitem(APP.config, "STAGING_SUBJECT_FILES", 1)
    files = {"a.pdf": ph.pdf_bytes(1, marker="a"), "b.pdf": ph.pdf_bytes(1, marker="b")}
    response = post(anonymous, files, one_section({"file": "a.pdf"}, {"file": "b.pdf"}))
    body = refusal(response, 400, "staging_quota")
    assert body["file"] == "b.pdf"
    assert body["cap_files"] == 1 and body["subject_files"] == 1
    for field in ("cap_bytes", "subject_bytes", "holder_bytes", "holder_files"):
        assert isinstance(body[field], int)
    # The file this request did stage was released with it.
    assert entries(anonymous) == []


def test_the_quota_is_shared_with_the_same_accounts_browser_tabs(client, keyed, login,
                                                                  monkeypatch):
    user, headers = keyed
    login(client, user)
    tab = ph.staged(client, ph.pdf_bytes(1, marker="tab"))
    monkeypatch.setitem(APP.config, "STAGING_SUBJECT_FILES", 1)
    response = post(client, {"a.pdf": ph.pdf_bytes(1, marker="api")},
                    one_section({"file": "a.pdf"}), headers)
    body = refusal(response, 400, "staging_quota")
    assert body["subject_files"] == 1 and body["holder_files"] == 0
    assert entries(client) == [tab["stage_id"]]


def test_the_global_staging_cap_is_staging_full(anonymous, monkeypatch):
    monkeypatch.setitem(APP.config, "STAGING_GLOBAL_BYTES", 10)
    response = post(anonymous, {"a.pdf": ph.pdf_bytes(1)}, one_section({"file": "a.pdf"}))
    assert refusal(response, 400, "staging_full")["file"] == "a.pdf"


def test_a_file_over_the_per_build_cap_as_a_pdf_is_too_large(anonymous, monkeypatch):
    monkeypatch.setattr(packet_stage, "packet_limit_bytes", lambda user: 100)
    response = post(anonymous, {"a.pdf": ph.pdf_bytes(1)}, one_section({"file": "a.pdf"}))
    body = refusal(response, 400, "too_large")
    assert body["file"] == "a.pdf" and body["limit_bytes"] == 100
    assert entries(anonymous) == []


def test_a_body_over_the_upload_limit_is_413(anonymous, monkeypatch):
    monkeypatch.setitem(APP.config, "MAX_CONTENT_LENGTH", 2000)
    response = post(anonymous, {"a.pdf": ph.pdf_bytes(1) + b" " * 4000},
                    one_section({"file": "a.pdf"}))
    refusal(response, 413, "upload_too_large")


def test_a_description_over_1_mib_is_413(anonymous):
    response = post(anonymous, {"a.pdf": ph.pdf_bytes(1)}, None,
                    raw_packet="x" * (limits.FORM_FIELD_BYTES + 1))
    refusal(response, 413, "upload_too_large")


# --------------------------------------------------------------------------
# The browser's refusals, from the API
# --------------------------------------------------------------------------
A = {"a.pdf": ph.pdf_bytes(2)}


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", '"text"', "{"])
def test_a_description_that_is_not_a_json_object_is_invalid(anonymous, raw):
    body = refusal(post(anonymous, A, None, raw_packet=raw), 400, "invalid")
    assert body["items"] == []
    assert entries(anonymous) == []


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
def test_a_malformed_packet_is_invalid_before_any_work(anonymous, monkeypatch, description):
    jobs = []
    monkeypatch.setattr(packet_stage, "run_in_job", lambda *a: jobs.append(a))
    body = refusal(post(anonymous, {}, description), 400, "invalid")
    assert isinstance(body["items"], list)
    assert jobs == []


@pytest.mark.parametrize("item", [
    {"id": "x", "kind": "video", "file": "a.pdf"},
    {"id": "x", "file": "a.pdf", "label": 3},
    {"id": "x", "file": "a.pdf", "pages": [{"src": "1"}]},
    {"id": "x", "file": "a.pdf", "pages": [{"src": 0, "rot": 45}]},
    {"id": "x", "file": "a.pdf", "pages": "1-2"},
    {"id": "x", "file": "a.pdf", "src_pages": "2", "pages": [{"src": 0}]},
], ids=lambda d: json.dumps(d)[:50])
def test_a_malformed_item_is_invalid_and_named(anonymous, item):
    files = {"a.pdf": ph.pdf_bytes(2), "b.pdf": ph.pdf_bytes(1, marker="B")}
    body = refusal(post(anonymous, files, one_section(item, {"id": "ok", "file": "b.pdf"})),
                   400, "invalid")
    assert body["items"] == [{"id": "x", "code": "invalid"}]
    assert entries(anonymous) == []


def test_two_items_with_one_id_are_invalid(anonymous):
    description = one_section({"id": "x", "file": "a.pdf"}, {"id": "x", "kind": "blank"})
    body = refusal(post(anonymous, A, description), 400, "invalid")
    assert body["items"] == [{"id": "x", "code": "invalid"}]


def test_an_item_naming_no_upload_is_invalid_and_named(anonymous):
    description = one_section({"file": "a.pdf"}, {"id": "missing", "file": "b.pdf"},
                              {"id": "nameless", "kind": "file"})
    body = refusal(post(anonymous, A, description), 400, "invalid")
    assert body["items"] == [{"id": "missing", "code": "invalid"},
                             {"id": "nameless", "code": "invalid"}]
    assert "uploaded" in body["error"]
    assert entries(anonymous) == []


def test_generated_ids_skip_the_ones_given(anonymous):
    description = one_section({"id": "i1", "file": "a.pdf"}, {"file": "nope.pdf"})
    body = refusal(post(anonymous, A, description), 400, "invalid")
    assert body["items"] == [{"id": "i2", "code": "invalid"}]


def test_refs_made_on_another_page_count_are_stale(anonymous):
    description = one_section({"id": "x", "file": "a.pdf", "src_pages": 5,
                               "pages": [{"src": 0}]})
    body = refusal(post(anonymous, A, description), 400, "stale")
    assert body["items"] == [{"id": "x", "code": "stale"}]
    assert entries(anonymous) == []


def test_a_ref_past_the_last_page_is_out_of_range(anonymous):
    description = one_section({"id": "x", "file": "a.pdf", "pages": [{"src": 0}, {"src": 2}]})
    body = refusal(post(anonymous, A, description), 400, "out_of_range")
    assert body["items"] == [{"id": "x", "code": "out_of_range"}]


def test_a_packet_with_no_pages_is_empty(anonymous):
    body = refusal(post(anonymous, A, one_section({"file": "a.pdf", "pages": []},
                                                  cover={"title": "Only a cover"})),
                   400, "empty")
    assert body["items"] == []


def test_over_the_output_page_cap_is_too_large(anonymous, monkeypatch):
    from pdf_ops import packet as packet_mod
    monkeypatch.setattr(packet_mod, "MAX_OUTPUT_PAGES", 3)
    description = one_section({"file": "a.pdf", "pages": [{"src": 0}] * 4})
    body = refusal(post(anonymous, A, description), 400, "too_large")
    assert body["items"] == []


def test_over_the_per_build_byte_cap_is_too_large(anonymous, monkeypatch):
    monkeypatch.setattr(packet_build, "packet_limit_bytes", lambda user: 10)
    body = refusal(post(anonymous, A, one_section({"file": "a.pdf"})), 400, "too_large")
    assert body["limit_bytes"] == 10 and body["items"] == []
    assert entries(anonymous) == []


def test_a_limit_in_the_build_job_is_limit(anonymous, monkeypatch):
    def hog(*args):
        raise MemoryError("simulated")

    monkeypatch.setattr(packet_build, "packet_pipeline", hog)
    body = refusal(post(anonymous, A, one_section({"file": "a.pdf"})), 400, "limit")
    assert body["error"] == limits.memory_message() and body["items"] == []
    assert entries(anonymous) == []


def test_a_build_server_failure_is_a_500_with_a_code(anonymous, monkeypatch):
    def broken(work, tmpdir):
        raise OSError("disk")

    monkeypatch.setattr(packet_build, "run_in_job", broken)
    body = refusal(post(anonymous, A, one_section({"file": "a.pdf"})), 500, "server_error")
    assert "disk" not in body["error"]
    assert entries(anonymous) == []


@pytest.mark.parametrize("name,data,code", [
    ("evil.pdf", b"MZ\x90\x00 not a pdf", "rejected"),
    ("bad.pdf", b"%PDF-1.4\nnot a pdf at all\n", "unreadable"),
])
def test_a_file_the_stage_refuses_is_named(anonymous, name, data, code):
    files = {"a.pdf": ph.pdf_bytes(1), name: data}
    body = refusal(post(anonymous, files, one_section({"file": "a.pdf"}, {"file": name})),
                   400, code)
    assert body["file"] == name
    # The file staged before it was released with the request.
    assert entries(anonymous) == []


def test_a_type_docist_cannot_read_is_rejected_before_any_work(anonymous, monkeypatch):
    jobs = []
    monkeypatch.setattr(packet_stage, "run_in_job", lambda *a: jobs.append(a))
    files = {"a.pdf": ph.pdf_bytes(1), "thing.exe": b"\x00\x01"}
    body = refusal(post(anonymous, files, one_section({"file": "a.pdf"}, {"file": "thing.exe"})),
                   400, "rejected")
    assert "thing.exe" in body["error"]
    assert jobs == [] and entries(anonymous) == []


def test_a_password_protected_pdf_is_encrypted(anonymous):
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)
    body = refusal(post(anonymous, {"locked.pdf": buf.getvalue()},
                        one_section({"file": "locked.pdf"})), 400, "encrypted")
    assert body["file"] == "locked.pdf"


def _hold_lane(root, subject, ready, done):
    st = staging.Store(root, ttl_seconds=7200, max_age_seconds=86400)
    with st.lane(subject, "work") as taken:
        assert taken
        ready.set()
        done.wait(30)


def test_the_work_lane_held_elsewhere_is_busy(anonymous):
    with APP.test_request_context(environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        from utils.identity import anon_subject
        subject = anon_subject()
    ctx = multiprocessing.get_context("fork")
    ready, done = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold_lane,
                       args=(str(anonymous.staging_dir), subject, ready, done))
    proc.start()
    try:
        assert ready.wait(30)
        response = post(anonymous, A, one_section({"file": "a.pdf"}))
        refusal(response, 429, "busy")
        assert int(response.headers["Retry-After"]) >= 1
    finally:
        done.set()
        proc.join(30)


@pytest.mark.parametrize("files,description,needle", [
    ({"a.pdf": ph.pdf_bytes(1)}, None, "'packet' form field"),
    ({"a.pdf": ph.pdf_bytes(1), "b.pdf": ph.pdf_bytes(1, marker="B")},
     one_section({"file": "a.pdf"}), "b.pdf"),
])
def test_form_problems_are_bad_request(anonymous, files, description, needle):
    body = refusal(post(anonymous, files, description), 400, "bad_request")
    assert needle in body["error"]
    assert entries(anonymous) == []


def test_two_uploads_with_one_name_are_bad_request(anonymous):
    data = {"files[]": [(io.BytesIO(ph.pdf_bytes(1)), "a.pdf"),
                        (io.BytesIO(ph.pdf_bytes(1, marker="other")), "a.pdf")],
            "packet": json.dumps(one_section({"file": "a.pdf"}))}
    response = anonymous.post(URL, data=data, content_type="multipart/form-data")
    assert "a.pdf" in refusal(response, 400, "bad_request")["error"]


# --------------------------------------------------------------------------
# Results belong to their owner
# --------------------------------------------------------------------------
def test_another_users_key_cannot_fetch_the_result(client, make_user, login):
    """The API's result exists only in its own response. What a user leaves
    on the server (a browser build's result, a tab's staged file) is out of
    reach of another user's key, and that key's own call doesn't reuse it."""
    owner = make_user(email="owner@x.io")
    other_headers = auth(key_for(make_user(email="other@x.io")))
    owner_headers = auth(key_for(owner))
    data = ph.pdf_bytes(2, marker="Private")

    # The owner's API build: the PDF in the response, nothing stored.
    response = post(client, {"a.pdf": data}, one_section({"file": "a.pdf"}), owner_headers)
    assert response.status_code == 200
    assert os.listdir(client.output_dir) == [] and entries(client) == []

    # The owner's browser tab stages the file and builds a result.
    login(client, owner)
    tab = ph.staged(client, data)
    built = ph.build(client, ph.packet(ph.file_item("i1", tab)), [tab]).get_json()
    other = APP.test_client()

    # The other key can't download that result or read the staged pages.
    got = other.get(f"/download?filename={built['filename']}", headers=other_headers)
    assert got.status_code == 404 and b"Private" not in got.data
    page = other.get(f"/packet/stage/{tab['stage_id']}/page/0", headers=other_headers)
    assert page.status_code == 404

    # The other key's packet of the same bytes is staged apart and released,
    # and the owner's entry keeps only the owner's hold.
    response = post(other, {"a.pdf": data}, one_section({"file": "a.pdf"}), other_headers)
    assert response.status_code == 200
    assert entries(client) == [tab["stage_id"]]
    meta = store().read_meta(tab["stage_id"])
    assert list(meta["holders"]) == [ph.HOLDER]


def test_the_owners_key_reuses_their_tabs_file_and_leaves_the_tab_its_hold(
        client, keyed, login, monkeypatch):
    user, headers = keyed
    login(client, user)
    data = ph.pdf_bytes(2, marker="Mine")
    tab = ph.staged(client, data)
    jobs = []
    real = packet_stage.run_in_job
    monkeypatch.setattr(packet_stage, "run_in_job",
                        lambda work, tmpdir: jobs.append(1) or real(work, tmpdir))
    response = post(client, {"mine.pdf": data}, one_section({"file": "mine.pdf"}), headers)
    assert response.status_code == 200
    assert jobs == []    # dedup: no stage job
    assert entries(client) == [tab["stage_id"]]
    assert list(store().read_meta(tab["stage_id"])["holders"]) == [ph.HOLDER]
