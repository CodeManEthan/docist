"""The remote connector's /files store: the page, uploads and their checks,
owner-only download and delete, the caps, the result writer, the janitor,
and the privacy text that shows only while the connector's switch is on.

Account deletion with /files rows and files (the schema-walk guard, files
removed only after the commit, a rollback keeping them) is in
test_account_delete.py.
"""
import io
import os
import re
import time
from datetime import timedelta
from pathlib import Path

import pytest

import app as flask_app_module
from conftest import build_pdf
from mcp_remote import files, limits
from models import ApiKey, ConnectorFile, Usage, User, db, utcnow
from routes import files as files_routes
from test_connector_data import connect_app, put_file
from utils import uploads
from utils.cleanup import FilesJanitor
from utils.ratelimit import RateLimiter

ROOT = Path(__file__).resolve().parents[2]
app = flask_app_module.app
JSON = {'Accept': 'application/json'}
MIB = 1024 * 1024


def _db(fn):
    with app.app_context():
        return fn()


@pytest.fixture(autouse=True)
def _fresh_limits():
    limits.reset()
    yield
    limits.reset()


@pytest.fixture
def connector(client, monkeypatch):
    """The test client with the connector on."""
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', 'https://docist.example')
    return client


@pytest.fixture
def owner(connector, make_user, login):
    user = make_user(email='owner@x.io')
    login(connector, user)
    return user


def _pdf_bytes(tmp_path, pages=1):
    path = tmp_path / f'src-{pages}-{time.monotonic_ns()}.pdf'
    build_pdf(str(path), pages=pages)
    return path.read_bytes()


def _upload(client, *named, headers=JSON, **extra):
    """POST /files with ``named`` as ``(name, bytes)`` pairs."""
    data = {'file': [(io.BytesIO(content), name) for name, content in named]}
    data.update(extra)
    return client.post('/files', data=data, content_type='multipart/form-data',
                       headers=headers)


def _rows(user_id=None):
    def _work():
        query = ConnectorFile.query
        if user_id is not None:
            query = query.filter_by(user_id=user_id)
        return [(r.id, r.name, r.kind, r.bytes) for r in query.order_by(ConnectorFile.name)]
    return _db(_work)


def _on_disk(client):
    return sorted(p.name for p in client.files_dir.iterdir())


# --- the table and the folder ---------------------------------------------------------

def test_the_table_links_each_file_to_one_account(client):
    table = ConnectorFile.__table__
    assert table.name == 'connector_files'
    assert {c.name for c in table.columns} == {'id', 'user_id', 'name', 'bytes', 'kind',
                                               'created_at', 'expires_at'}
    assert [(fk.parent.name, fk.column.table.name) for fk in table.foreign_keys] == [
        ('user_id', 'users')]


def test_the_folder_is_made_at_start_and_ignored_by_git():
    assert '/files/' in (ROOT / '.gitignore').read_text().splitlines()
    assert 'files' in (ROOT / '.dockerignore').read_text().splitlines()
    source = (ROOT / 'app.py').read_text()
    assert "os.makedirs(app.config['FILES_FOLDER'], exist_ok=True)" in source


def test_defaults_are_the_documented_caps_and_retention(client):
    assert files.caps(app.config) == {'files': 50, 'bytes': 500 * MIB, 'store': 4096 * MIB}
    # Kept as long as the website keeps its results.
    assert files.max_age_seconds(app.config) == app.config['OUTPUT_MAX_AGE']
    assert files.ORPHAN_AGE == 15 * 60


# --- the switch, the page and its headers ---------------------------------------------

def test_switch_off_every_files_route_is_the_404_even_for_the_owner(client, make_user, login):
    user = make_user()
    login(client, user)
    file_id = put_file(client.files_dir, user.id)
    for method, path in (('GET', '/files'), ('POST', '/files'), ('GET', f'/files/{file_id}'),
                         ('POST', f'/files/{file_id}/delete')):
        unknown = client.open('/no-such-page-anywhere', method=method)
        resp = client.open(path, method=method)
        assert resp.status_code == 404, (method, path)
        assert resp.data == unknown.data, (method, path)
        assert 'X-Frame-Options' not in resp.headers
    assert _on_disk(client) == [file_id]


def test_the_page_is_unframeable_uncached_and_sends_no_referer(owner, connector):
    resp = connector.get('/files')
    assert resp.status_code == 200
    assert resp.headers['X-Frame-Options'] == 'DENY'
    assert resp.headers['Content-Security-Policy'] == "frame-ancestors 'none'"
    assert resp.headers['Cache-Control'] == 'no-store'
    assert resp.headers['Referrer-Policy'] == 'no-referrer'
    body = resp.get_data(as_text=True)
    assert 'noindex' in body
    assert 'action="/files"' in body and 'name="csrf_token"' in body


def test_a_csrf_refusal_is_unframeable_too(owner, connector, csrf_on, tmp_path):
    resp = _upload(connector, ('a.pdf', _pdf_bytes(tmp_path)))
    assert resp.status_code == 400
    assert resp.headers['X-Frame-Options'] == 'DENY'
    assert _rows() == []


def test_the_page_is_not_in_the_main_nav(owner, connector):
    for path in ('/files', '/', '/account', '/packet'):
        body = connector.get(path).get_data(as_text=True)
        nav = re.search(r'<nav class="tool-nav"[^>]*>(.*?)</nav>', body, re.S).group(1)
        assert '/files' not in nav, path


def test_the_account_page_links_it_only_with_the_switch_on(client, make_user, login,
                                                           monkeypatch):
    login(client, make_user())
    assert 'href="/files"' not in client.get('/account').get_data(as_text=True)
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', 'https://docist.example')
    assert 'href="/files"' in client.get('/account').get_data(as_text=True)


def test_the_page_states_the_numbers_from_settings(owner, connector, monkeypatch):
    monkeypatch.setitem(app.config, 'OUTPUT_MAX_AGE', 3600)
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 7)
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_BYTES', 30 * MIB)
    body = connector.get('/files').get_data(as_text=True)
    assert '<span data-retention="files">1 hour</span>' in body
    assert 'up to\n               7 files and 30 MB' in body
    assert f'Each file can be up to {uploads.limit_mb(app.config["MAX_CONTENT_LENGTH"])} MB' \
        in body


def test_search_engines_are_kept_off(connector):
    robots = connector.get('/robots.txt').get_data(as_text=True)
    assert 'Disallow: /files\n' in robots
    assert '/files' not in connector.get('/sitemap.xml').get_data(as_text=True)


# --- who may use it -------------------------------------------------------------------

def test_a_guest_is_sent_to_sign_in_alike_for_every_id(connector, make_user):
    user = make_user()
    file_id = put_file(connector.files_dir, user.id)
    for path in ('/files', f'/files/{file_id}', '/files/' + '0' * 32):
        resp = connector.get(path)
        assert resp.status_code == 302
        assert resp.headers['Location'] == f'/login?next={path}'
    resp = connector.post(f'/files/{file_id}/delete')
    assert resp.status_code == 302 and resp.headers['Location'].startswith('/login')
    resp = _upload(connector, ('a.pdf', b'%PDF-1.4\n'))
    assert resp.status_code == 302
    assert _on_disk(connector) == [file_id] and len(_rows()) == 1


def test_an_unverified_account_cannot_upload(connector, make_user, login, tmp_path):
    login(connector, make_user(verified=False))
    body = connector.get('/files').get_data(as_text=True)
    assert 'Verify your email address' in body and 'action="/files"' not in body
    resp = _upload(connector, ('a.pdf', _pdf_bytes(tmp_path)))
    assert resp.status_code == 403
    assert _rows() == [] and _on_disk(connector) == []


def test_a_bearer_token_or_api_key_reaches_nothing(owner, connector):
    file_id = put_file(connector.files_dir, owner.id, content=b'%PDF-secret\n')
    grant = connect_app(owner.id, 'a')['grant']
    raw_key = _db(lambda: (ApiKey.issue(db.session.get(User, owner.id), 'k')[0],
                           db.session.commit())[0])
    with connector.session_transaction() as sess:
        sess.clear()
    for token in (f'access-a-{grant}', raw_key):
        headers = {'Authorization': f'Bearer {token}'}
        for path in ('/files', f'/files/{file_id}'):
            resp = connector.get(path, headers=headers)
            assert resp.status_code == 302, (token, path)
            assert b'secret' not in resp.data
        resp = connector.post(f'/files/{file_id}/delete', headers=headers)
        assert resp.status_code == 302
    assert _on_disk(connector) == [file_id]


def test_another_account_can_neither_read_list_nor_delete(connector, make_user, login):
    mine, theirs = make_user(email='mine@x.io'), make_user(email='theirs@x.io')
    file_id = put_file(connector.files_dir, mine.id, 'private-report.pdf',
                       content=b'%PDF-private\n')
    login(connector, theirs)
    unknown = connector.get('/files/' + 'f' * 32)
    assert unknown.status_code == 404
    resp = connector.get(f'/files/{file_id}')
    assert resp.status_code == 404 and resp.data == unknown.data
    assert 'private-report' not in connector.get('/files').get_data(as_text=True)
    resp = connector.post(f'/files/{file_id}/delete', headers=JSON)
    assert resp.status_code == 404
    assert _on_disk(connector) == [file_id] and len(_rows(mine.id)) == 1
    # And the store's own lookup agrees: no answer for someone else's id.
    assert _db(lambda: files.find(theirs.id, file_id)) is None


@pytest.mark.parametrize('bad', ['abc', 'Z' * 32, '0' * 31, '0' * 33, '..%2F..%2Fapp.py'])
def test_malformed_ids_are_the_same_404(owner, connector, bad):
    assert connector.get(f'/files/{bad}').status_code == 404
    assert connector.post(f'/files/{bad}/delete', headers=JSON).status_code == 404


def test_an_expired_file_is_gone_for_its_owner_too(owner, connector):
    now = utcnow()
    file_id = put_file(connector.files_dir, owner.id, 'old.pdf', created=now - timedelta(days=2),
                       expires=now - timedelta(seconds=1))
    unknown = connector.get('/files/' + 'e' * 32)
    resp = connector.get(f'/files/{file_id}')
    assert resp.status_code == 404 and resp.data == unknown.data
    assert 'old.pdf' not in connector.get('/files').get_data(as_text=True)
    assert connector.post(f'/files/{file_id}/delete', headers=JSON).status_code == 404


# --- download and delete --------------------------------------------------------------

def test_the_owner_downloads_an_attachment_that_never_runs_as_a_page(owner, connector):
    file_id = put_file(connector.files_dir, owner.id, 'notes.html',
                       content=b'<script>alert(1)</script>')
    resp = connector.get(f'/files/{file_id}')
    assert resp.status_code == 200
    assert resp.data == b'<script>alert(1)</script>'
    assert resp.headers['Content-Disposition'].startswith('attachment')
    assert 'notes.html' in resp.headers['Content-Disposition']
    assert resp.headers['Content-Security-Policy'] == (
        "default-src 'none'; sandbox; frame-ancestors 'none'")
    assert resp.headers['X-Content-Type-Options'] == 'nosniff'
    assert resp.headers['X-Frame-Options'] == 'DENY'
    assert resp.headers['Cache-Control'] == 'no-store'


def test_a_non_ascii_name_survives_the_download(owner, connector):
    file_id = put_file(connector.files_dir, owner.id, 'отчёт.pdf')
    disposition = connector.get(f'/files/{file_id}').headers['Content-Disposition']
    assert "filename*=UTF-8''%D0%BE%D1%82%D1%87%D1%91%D1%82.pdf" in disposition


def test_the_page_lists_the_owners_live_files_newest_first(owner, connector, make_user):
    now = utcnow()
    put_file(connector.files_dir, owner.id, 'first.pdf', created=now - timedelta(hours=2))
    put_file(connector.files_dir, owner.id, 'second.pdf', kind='result',
             created=now - timedelta(hours=1))
    put_file(connector.files_dir, make_user(email='else@x.io').id, 'elses.pdf')
    body = connector.get('/files').get_data(as_text=True)
    assert body.index('second.pdf') < body.index('first.pdf')
    assert 'elses.pdf' not in body
    assert '<td>a tool</td>' in body and '<td>you</td>' in body


def test_a_row_whose_file_is_lost_is_not_listed(owner, connector):
    file_id = put_file(connector.files_dir, owner.id, 'lost.pdf')
    (connector.files_dir / file_id).unlink()
    assert 'lost.pdf' not in connector.get('/files').get_data(as_text=True)
    assert connector.get(f'/files/{file_id}').status_code == 404


def test_the_owner_deletes_a_file_row_first_then_the_file(owner, connector):
    keep = put_file(connector.files_dir, owner.id, 'keep.pdf')
    gone = put_file(connector.files_dir, owner.id, 'gone.pdf')
    resp = connector.post(f'/files/{gone}/delete')
    assert resp.status_code == 303 and resp.headers['Location'] == '/files'
    assert _on_disk(connector) == [keep]
    assert [row[0] for row in _rows()] == [keep]
    assert 'Deleted gone.pdf.' in connector.get('/files').get_data(as_text=True)
    resp = connector.post(f'/files/{keep}/delete', headers=JSON)
    assert resp.get_json() == {'deleted': keep}
    assert _on_disk(connector) == [] and _rows() == []


def test_delete_needs_the_csrf_token(owner, connector, csrf_on):
    file_id = put_file(connector.files_dir, owner.id)
    assert connector.post(f'/files/{file_id}/delete').status_code == 400
    assert _on_disk(connector) == [file_id]
    connector.get('/files')
    with connector.session_transaction() as sess:
        token = sess['csrf']
    resp = connector.post(f'/files/{file_id}/delete', data={'csrf_token': token})
    assert resp.status_code == 303 and _on_disk(connector) == []


# --- uploads --------------------------------------------------------------------------

def test_an_upload_is_kept_under_a_random_id_for_the_retention_time(owner, connector,
                                                                    tmp_path):
    content = _pdf_bytes(tmp_path)
    before = utcnow()
    resp = _upload(connector, ('My report.pdf', content))
    assert resp.status_code == 201
    stored = resp.get_json()['files'][0]
    assert re.fullmatch(r'[0-9a-f]{32}', stored['id'])
    assert stored['name'] == 'My report.pdf' and stored['kind'] == 'upload'
    assert stored['download'] == f"/files/{stored['id']}"
    assert _on_disk(connector) == [stored['id']]
    assert (connector.files_dir / stored['id']).read_bytes() == content
    row = _db(lambda: db.session.get(ConnectorFile, stored['id']))
    assert row.user_id == owner.id and row.bytes == len(content)
    kept = timedelta(seconds=app.config['OUTPUT_MAX_AGE'])
    assert before + kept <= row.expires_at <= utcnow() + kept
    assert connector.get(f"/files/{stored['id']}").data == content


def test_a_form_upload_redirects_back_with_a_message(owner, connector, tmp_path):
    resp = _upload(connector, ('a.pdf', _pdf_bytes(tmp_path)), ('b.png', b'not a png'),
                   headers={'Accept': 'text/html'})
    assert resp.status_code == 303 and resp.headers['Location'] == '/files'
    body = connector.get('/files').get_data(as_text=True)
    assert 'Uploaded a.pdf.' in body
    assert 'b.png: The file does not look like a .png file' in body
    assert [row[1] for row in _rows()] == ['a.pdf']


def test_uploads_are_sniffed_as_the_api_sniffs_them(owner, connector, tmp_path):
    cases = [('fake.pdf', b'MZ\x90\x00 this is an exe'), ('fake.docx', b'%PDF-1.4\n'),
             ('notes.txt', b'text\x00with a NUL'), ('tool.exe', b'MZ'), ('noext', b'%PDF-1.4')]
    for name, content in cases:
        resp = _upload(connector, (name, content))
        assert resp.status_code == 400, name
        assert name in resp.get_json()['error']
    assert _rows() == [] and _on_disk(connector) == []
    assert _upload(connector, ('notes.txt', b'plain text')).status_code == 201


def test_every_extension_a_tool_takes_is_accepted():
    accepted = files.accepted_extensions()
    assert {'.pdf', '.docx', '.png', '.jpg', '.heic', '.md', '.txt', '.html'} <= set(accepted)
    assert '.exe' not in accepted and '' not in accepted


def test_uploading_costs_no_operation(owner, connector, metered, tmp_path):
    metered(free=1)
    for n in range(3):
        assert _upload(connector, (f'{n}.pdf', _pdf_bytes(tmp_path))).status_code == 201
    assert _db(lambda: Usage.query.count()) == 0


def test_an_upload_carries_the_csrf_token_as_header_or_field(owner, connector, csrf_on,
                                                            tmp_path):
    content = _pdf_bytes(tmp_path)
    assert _upload(connector, ('a.pdf', content)).status_code == 400
    connector.get('/files')
    with connector.session_transaction() as sess:
        token = sess['csrf']
    assert _upload(connector, ('a.pdf', content),
                   headers={**JSON, 'X-CSRF-Token': token}).status_code == 201
    assert _upload(connector, ('b.pdf', content), csrf_token=token).status_code == 201
    assert len(_rows()) == 2


def test_nothing_chosen_is_refused(owner, connector):
    assert _upload(connector).status_code == 400


def test_each_file_takes_the_tiers_merge_limit(connector, make_user, login, monkeypatch,
                                               tmp_path):
    monkeypatch.setitem(app.config, 'MAX_CONTENT_LENGTH', 1 * MIB)
    monkeypatch.setitem(app.config, 'MAX_CONTENT_LENGTH_PAID', 3 * MIB)
    big = _pdf_bytes(tmp_path) + b'%' + b'0' * (int(1.5 * MIB))
    free = make_user(email='free@x.io')
    paid = make_user(email='paid@x.io', plan='monthly')
    with app.app_context():
        assert files.upload_limit(db.session.get(User, free.id)) == 1 * MIB
        assert files.upload_limit(db.session.get(User, paid.id)) == 3 * MIB
        assert uploads.limit_bytes(db.session.get(User, paid.id), 'files.upload') == \
            uploads.limit_bytes(db.session.get(User, paid.id), 'api.api_merge')
    login(connector, free)
    resp = _upload(connector, ('big.pdf', big))
    assert resp.status_code == 413
    assert resp.get_json()['limit_mb'] == 1
    login(connector, paid)
    assert _upload(connector, ('big.pdf', big)).status_code == 201
    assert [row[1] for row in _rows(paid.id)] == ['big.pdf'] and _rows(free.id) == []


def test_a_file_over_the_limit_inside_a_larger_body_is_refused(owner, connector, monkeypatch):
    monkeypatch.setattr(files, 'upload_limit', lambda user: 100)
    resp = _upload(connector, ('a.pdf', b'%PDF-1.4\n' + b'0' * 200))
    assert resp.status_code == 400 and 'up to' in resp.get_json()['error']
    assert _on_disk(connector) == []


def test_uploads_are_limited_per_account(connector, make_user, login, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)
    monkeypatch.setattr(app, 'limiter', RateLimiter(1000, 60))
    monkeypatch.setitem(limits._limiters, 'files_upload', RateLimiter(2, 60))
    content = _pdf_bytes(tmp_path)
    first, second = make_user(email='one@x.io'), make_user(email='two@x.io')
    login(connector, first)
    assert _upload(connector, ('a.pdf', content)).status_code == 201
    assert _upload(connector, ('b.pdf', content)).status_code == 201
    resp = _upload(connector, ('c.pdf', content))
    assert resp.status_code == 429 and int(resp.headers['Retry-After']) >= 1
    login(connector, second)
    assert _upload(connector, ('d.pdf', content)).status_code == 201
    assert len(_rows(first.id)) == 2


# --- the caps -------------------------------------------------------------------------

def test_an_upload_past_the_file_cap_is_refused(owner, connector, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 2)
    content = _pdf_bytes(tmp_path)
    for name in ('a.pdf', 'b.pdf'):
        assert _upload(connector, (name, content)).status_code == 201
    resp = _upload(connector, ('c.pdf', content))
    assert resp.status_code == 400 and '2 files' in resp.get_json()['error']
    assert len(_on_disk(connector)) == 2


def test_an_upload_past_the_byte_cap_is_refused(owner, connector, monkeypatch):
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_BYTES', 1000)
    assert _upload(connector, ('a.txt', b'x' * 600)).status_code == 201
    resp = _upload(connector, ('b.txt', b'x' * 600))
    assert resp.status_code == 400 and 'MB in all' in resp.get_json()['error']
    assert len(_on_disk(connector)) == 1


def test_the_store_cap_counts_every_account(owner, connector, make_user, monkeypatch):
    monkeypatch.setitem(app.config, 'FILES_STORE_BYTES', 1000)
    put_file(connector.files_dir, make_user(email='big@x.io').id, content=b'x' * 900)
    resp = _upload(connector, ('a.txt', b'y' * 200))
    assert resp.status_code == 400 and 'store is full' in resp.get_json()['error']
    assert _upload(connector, ('a.txt', b'y' * 50)).status_code == 201


def test_expired_files_count_against_no_cap(owner, connector, monkeypatch):
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 1)
    put_file(connector.files_dir, owner.id, expires=utcnow() - timedelta(seconds=1))
    assert _upload(connector, ('a.txt', b'text')).status_code == 201


def test_a_tool_call_is_refused_only_once_a_cap_is_reached(client, make_user, monkeypatch):
    user = make_user()
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 2)
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_BYTES', 1000)
    monkeypatch.setitem(app.config, 'FILES_STORE_BYTES', 5000)
    put_file(client.files_dir, user.id, content=b'x' * 10)
    assert _db(lambda: files.cap_refusal(user.id)) is None
    put_file(client.files_dir, user.id, content=b'x' * 10)
    refusal = _db(lambda: files.cap_refusal(user.id))
    assert refusal.cap == 'files'
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 50)
    put_file(client.files_dir, user.id, content=b'x' * 980)
    assert _db(lambda: files.cap_refusal(user.id)).cap == 'bytes'
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_BYTES', 10 ** 6)
    put_file(client.files_dir, make_user(email='o@x.io').id, content=b'x' * 4000)
    assert _db(lambda: files.cap_refusal(user.id)).cap == 'store'


def test_a_result_is_kept_past_the_cap_and_the_next_call_refused(client, make_user,
                                                                 monkeypatch):
    user = make_user()
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 1)
    assert _db(lambda: files.cap_refusal(user.id)) is None   # the call may run
    put_file(client.files_dir, user.id)                     # something else fills the cap

    def write(path):
        Path(path).write_bytes(b'%PDF-result\n')

    row = _db(lambda: (lambda r: (r.kind, r.bytes, r.name))(
        files.add_result(user.id, 'scan-merged.pdf', write)))
    assert row == ('result', len(b'%PDF-result\n'), 'scan-merged.pdf')
    assert len(_rows(user.id)) == 2 and len(_on_disk(client)) == 2
    assert _db(lambda: files.cap_refusal(user.id)).cap == 'files'


# --- the writer and the owner's deletion ----------------------------------------------

def test_a_result_written_after_its_owner_is_deleted_is_removed_at_once(client, make_user):
    from utils import account_deletion
    user = make_user()
    _db(lambda: account_deletion.delete_account(db.session.get(User, user.id),
                                                skip_billing=True))
    written = []

    def write(path):
        written.append(path)
        Path(path).write_bytes(b'%PDF-late\n')

    with pytest.raises(files.OwnerGone):
        _db(lambda: files.add_result(user.id, 'late.pdf', write))
    assert written and not os.path.exists(written[0])
    assert _on_disk(client) == [] and _rows() == []


def test_a_writer_that_fails_leaves_no_file(client, make_user):
    user = make_user()

    def write(path):
        Path(path).write_bytes(b'half')
        raise RuntimeError('the tool died')

    with pytest.raises(RuntimeError):
        _db(lambda: files.add_result(user.id, 'x.pdf', write))
    assert _on_disk(client) == [] and _rows() == []


def test_the_row_is_written_under_the_owners_lock(client, make_user, monkeypatch):
    from utils import billing
    user = make_user()
    seen = []
    real = billing.lock_user

    def spy(user_id):
        seen.append(user_id)
        return real(user_id)

    monkeypatch.setattr(billing, 'lock_user', spy)
    _db(lambda: files.add_result(user.id, 'r.pdf', lambda p: Path(p).write_bytes(b'%PDF')))
    assert seen == [user.id]


# --- names ----------------------------------------------------------------------------

@pytest.mark.parametrize('raw, ext, shown', [
    ('report.pdf', '.pdf', 'report.pdf'),
    ('C:\\Users\\me\\scan.PDF', '.pdf', 'scan.PDF'),
    ('../../etc/passwd.txt', '.txt', 'passwd.txt'),
    ('a\x00b\r\nc.pdf', '.pdf', 'abc.pdf'),
    ('отчёт.pdf', '.pdf', 'отчёт.pdf'),
    ('', '.pdf', 'file.pdf'),
    ('...pdf', '.pdf', 'pdf.pdf'),
    ('scan', '.pdf', 'scan.pdf'),
    ('x' * 300 + '.pdf', '.pdf', 'x' * 196 + '.pdf'),
])
def test_names_are_cleaned(raw, ext, shown):
    assert files.clean_name(raw, ext) == shown


# --- the janitor ----------------------------------------------------------------------

def _age(path, seconds):
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_the_janitor_deletes_expired_rows_and_their_files(client, make_user):
    user = make_user()
    now = utcnow()
    live = put_file(client.files_dir, user.id, 'live.pdf')
    dead = put_file(client.files_dir, user.id, 'dead.pdf', created=now - timedelta(days=2),
                    expires=now - timedelta(seconds=1))
    counts = _db(lambda: files.sweep(app.config))
    assert counts == {'expired': 1, 'lost': 0, 'orphans': 0}
    assert _on_disk(client) == [live] and [row[0] for row in _rows()] == [live]
    assert dead not in _on_disk(client)


def test_the_janitor_removes_an_orphan_older_than_15_minutes_and_leaves_a_newer(client,
                                                                               make_user):
    user = make_user()
    named = put_file(client.files_dir, user.id)
    _age(client.files_dir / named, 3600)               # named by a live row: kept
    old = client.files_dir / ('a' * 32)
    new = client.files_dir / ('b' * 32)
    part = client.files_dir / '.part-left-behind'
    for path in (old, new, part):
        path.write_bytes(b'%PDF')
    _age(old, files.ORPHAN_AGE + 60)
    _age(part, files.ORPHAN_AGE + 60)
    _age(new, files.ORPHAN_AGE - 60)
    counts = _db(lambda: files.sweep(app.config))
    assert counts['orphans'] == 2
    assert _on_disk(client) == sorted([named, new.name])


def test_the_janitor_drops_a_settled_row_whose_file_is_lost(client, make_user):
    user = make_user()
    now = utcnow()
    settled = put_file(client.files_dir, user.id, created=now - timedelta(minutes=20))
    fresh = put_file(client.files_dir, user.id, created=now - timedelta(minutes=1))
    (client.files_dir / settled).unlink()
    (client.files_dir / fresh).unlink()
    counts = _db(lambda: files.sweep(app.config))
    assert counts['lost'] == 1
    assert [row[0] for row in _rows()] == [fresh]


@pytest.mark.parametrize('failure', [
    OSError(24, 'Too many open files'),
    PermissionError(13, 'Permission denied'),
    FileNotFoundError(2, 'No such file or directory'),
])
def test_a_listing_that_fails_deletes_nothing_and_is_logged(client, make_user, monkeypatch,
                                                           caplog, failure):
    user = make_user()
    now = utcnow()
    settled = put_file(client.files_dir, user.id, created=now - timedelta(minutes=20))
    expired = put_file(client.files_dir, user.id, created=now - timedelta(days=2),
                       expires=now - timedelta(seconds=1))
    orphan = client.files_dir / ('c' * 32)
    orphan.write_bytes(b'%PDF')
    _age(orphan, files.ORPHAN_AGE + 60)
    _age(client.files_dir / settled, 3600)
    real = os.listdir

    def listdir(path):
        if os.path.abspath(path) == os.path.abspath(client.files_dir):
            raise failure
        return real(path)

    monkeypatch.setattr(files.os, 'listdir', listdir)
    with app.app_context():
        with pytest.raises(files.StoreUnreadable):
            files.sweep(app.config)
        assert FilesJanitor(interval=300).maybe_sweep(app.config, app.logger) is None
    assert 'connector file cleanup failed' in caplog.text
    assert 'cannot list' in caplog.text
    # Put the real listdir back before reading the folder here: before Python 3.13,
    # Path.iterdir calls os.listdir, so _on_disk would hit the injected failure.
    monkeypatch.setattr(files.os, 'listdir', real)
    # Nothing went: not the settled row, not the expired one, not the orphan.
    assert sorted(row[0] for row in _rows()) == sorted([settled, expired])
    assert _on_disk(client) == sorted([settled, expired, orphan.name])

    # The next run that can read the folder finds every file still there.
    counts = _db(lambda: files.sweep(app.config))
    assert counts == {'expired': 1, 'lost': 0, 'orphans': 1}
    assert [row[0] for row in _rows()] == [settled]
    assert _on_disk(client) == [settled]


def test_a_listed_file_that_cannot_be_read_is_not_lost(client, make_user, monkeypatch):
    user = make_user()
    settled = put_file(client.files_dir, user.id, created=utcnow() - timedelta(minutes=20))
    unreadable = os.path.abspath(client.files_dir / settled)
    real_isfile = os.path.isfile

    def isfile(path):   # os.path.isfile answers False when stat fails
        return False if os.path.abspath(path) == unreadable else real_isfile(path)

    monkeypatch.setattr(files.os.path, 'isfile', isfile)
    counts = _db(lambda: files.sweep(app.config))
    assert counts == {'expired': 0, 'lost': 0, 'orphans': 0}
    assert [row[0] for row in _rows()] == [settled]
    assert _on_disk(client) == [settled]


def test_the_janitor_runs_at_most_once_per_interval_and_swallows_failures(client,
                                                                          monkeypatch,
                                                                          caplog):
    janitor = FilesJanitor(interval=300)
    with app.app_context():
        assert janitor.maybe_sweep(app.config, app.logger, now=1000.0) == {
            'expired': 0, 'lost': 0, 'orphans': 0}
        assert janitor.maybe_sweep(app.config, app.logger, now=1100.0) is None

        def broken(config):
            raise RuntimeError('disk gone')

        monkeypatch.setattr(files, 'sweep', broken)
        assert janitor.maybe_sweep(app.config, app.logger, now=1400.0) is None
    assert 'connector file cleanup failed' in caplog.text


def test_the_janitor_is_wired_into_the_request_chain():
    source = (ROOT / 'app.py').read_text()
    assert '_files_janitor = FilesJanitor(interval=300)' in source
    assert '_files_janitor.maybe_sweep(app.config, app.logger)' in source


# --- privacy and DATA.md --------------------------------------------------------------

def test_switch_off_privacy_says_nothing_about_files_for_an_assistant(client):
    body = client.get('/privacy').get_data(as_text=True)
    assert 'Files for your assistant' not in body and 'href="/files"' not in body
    assert 'assistant-files' not in body


def test_switch_on_privacy_says_what_files_keeps_for_how_long_and_who_sees_it(
        connector, monkeypatch):
    monkeypatch.setitem(app.config, 'OUTPUT_MAX_AGE', 2 * 3600)
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 9)
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_BYTES', 40 * MIB)
    body = connector.get('/privacy').get_data(as_text=True)
    section = body[body.index('id="assistant-files"'):]
    section = section[:section.index('</section>')]
    assert '<span data-retention="files">2 hours</span>' in section
    assert 'Only you, signed in, and the apps you have connected' in section
    assert 'sends a tool' in section and 'app that asked for it' in section
    assert 'up to 9 files and 40 MB' in section
    assert 'the files on your Files page' in body   # in what deletion removes


def test_a_changed_retention_applies_to_new_files_and_every_page_says_so(owner, connector,
                                                                         monkeypatch, tmp_path):
    first = put_file(connector.files_dir, owner.id, 'first.pdf')
    stamped = _db(lambda: db.session.get(ConnectorFile, first).expires_at)
    monkeypatch.setitem(app.config, 'OUTPUT_MAX_AGE', 3600)   # lowered from 24 hours
    before = utcnow()
    second = _upload(connector, ('second.pdf', _pdf_bytes(tmp_path))).get_json()
    second = second['files'][0]['id']
    after = utcnow()
    rows = _db(lambda: {row.id: row.expires_at for row in ConnectorFile.query})
    # The stored file keeps the time it was given; the new one gets the new time.
    assert rows[first] == stamped and rows[first] - before > timedelta(hours=23)
    assert before + timedelta(hours=1) <= rows[second] <= after + timedelta(hours=1)

    privacy = connector.get('/privacy').get_data(as_text=True)
    section = privacy[privacy.index('id="assistant-files"'):]
    section = ' '.join(section[:section.index('</section>')].split())
    assert '<span data-retention="files">1 hour</span> after it arrives' in section
    assert ('That is the time set when the file arrives: if Docist changes it, files '
            'already stored keep the time they were given, and your Files page shows when '
            'each one will be deleted.') in section

    page = ' '.join(connector.get('/files').get_data(as_text=True).split())
    assert ('<span data-retention="files">1 hour</span> after it arrives, then deleted; a '
            'file keeps the time set when it arrived, shown in the list below.') in page
    assert stamped.strftime('%Y-%m-%d %H:%M') + ' UTC' in page
    assert rows[second].strftime('%Y-%m-%d %H:%M') + ' UTC' in page

    text = (ROOT / 'docs' / 'DATA.md').read_text()
    section = ' '.join(
        text[text.index('## Files for an assistant'):text.index('## Deleting an account')]
        .split())
    assert ('a new value applies to files that arrive afterwards, and files already stored '
            'keep the expiry they were given.') in section
    assert '`DOCIST_OUTPUT_MAX_AGE_MINUTES` after arriving, as set when it arrived' in text


def test_data_md_describes_the_store():
    text = (ROOT / 'docs' / 'DATA.md').read_text()
    section = text[text.index('## Files for an assistant'):text.index('## Deleting an account')]
    assert 'DOCIST_MCP_REMOTE' in section and 'connector_files' in section
    assert 'DOCIST_OUTPUT_MAX_AGE_MINUTES' in section and '15 minutes' in section
    assert '| Files for an assistant' in text


def test_data_md_says_a_signed_out_visitor_is_sent_to_sign_in(connector, make_user, login,
                                                              tmp_path):
    text = (ROOT / 'docs' / 'DATA.md').read_text()
    section = ' '.join(
        text[text.index('## Files for an assistant'):text.index('## Deleting an account')]
        .split())
    said = ("Any other signed-in account gets the same 404 for an id as for one that never "
            "existed. A visitor who isn't signed in and follows a file link (`/files/<id>`) "
            "is sent to sign in (`/login?next=...`) before any lookup, the same redirect for "
            "every id, real, unknown or malformed, and comes back to the link once signed "
            "in, where only the owner gets the file.")
    assert said in section
    assert 'app or visitor gets the same 404' not in section
    # What it says is what happens.
    user = make_user(email='own@x.io')
    login(connector, user)
    fid = _upload(connector, ('a.pdf', _pdf_bytes(tmp_path))).get_json()['files'][0]['id']
    with app.test_client() as visitor:
        for path in (f'/files/{fid}', '/files/' + 'f' * 32, '/files/not-an-id'):
            r = visitor.get(path)
            assert r.status_code == 302 and r.headers['Location'] == f'/login?next={path}'
        r = visitor.get(f'/files/{fid}', headers={'Authorization': 'Bearer dcst_x'})
        assert r.status_code == 302 and r.headers['Location'].startswith('/login?next=')


def test_the_routes_read_the_limit_through_the_one_helper():
    source = (ROOT / 'mcp_remote' / 'files.py').read_text()
    assert "limit_bytes(user, UPLOAD_LIMIT_ENDPOINT)" in source
    assert files.UPLOAD_LIMIT_ENDPOINT == 'api.api_merge'
    assert 'user.plan' not in source
    assert 'user.plan' not in (ROOT / 'routes' / 'files.py').read_text()
    assert files_routes.bp.name == 'files'
