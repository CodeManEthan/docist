"""The connector's tool calls: the in-process /api/v1 call and who it runs
as, one call per account, /files ids in and results out, and what a call
costs (mcp_remote/tools.py, mcp_remote/inprocess.py, utils/identity.py)."""
import errno
import io
import json
import logging
import os
import subprocess
import sys
import threading

import pytest
from pypdf import PdfReader
from sqlalchemy import select
from werkzeug.datastructures import FileStorage

import app as flask_app_module
from connector_helpers import ISSUER, in_app, mint, post, rpc, sign_in
from mcp_remote import files as store
from mcp_remote import inprocess, limits, tools
from models import ApiKey, ConnectorFile, Usage, User, db
from utils import identity
from utils.metering import today
from utils.ratelimit import RateLimiter

app = flask_app_module.app


@pytest.fixture(autouse=True)
def _fresh_limits():
    limits.reset()
    yield
    limits.reset()


@pytest.fixture
def connector(client, monkeypatch):
    monkeypatch.setitem(app.config, 'MCP_REMOTE', True)
    monkeypatch.setitem(app.config, 'OAUTH_ISSUER', ISSUER)
    monkeypatch.setitem(app.config, 'MCP_RESOURCE', None)
    return client


@pytest.fixture
def user(connector, make_user):
    return make_user('owner@x.io')


@pytest.fixture
def token(user):
    return mint(user.id)[0]


@pytest.fixture
def pdfs(tmp_path, builders):
    """``pdfs(name, pages=1, marker=...)``: a PDF in a fresh folder."""
    def make(name='doc.pdf', pages=1, marker='PdfContent', folder='in'):
        where = tmp_path / folder
        where.mkdir(exist_ok=True)
        path = where / name
        builders.pdf(path, pages=pages, marker=marker)
        return path
    return make


def put(user, path, name=None):
    """Store ``path`` in ``user``'s /files as an upload; returns its id."""
    def _do():
        owner = db.session.get(User, user.id)
        with open(path, 'rb') as handle:
            row = store.save_upload(owner, FileStorage(
                stream=io.BytesIO(handle.read()), filename=name or os.path.basename(path)))
        return row.id
    with app.test_request_context(base_url=ISSUER):
        return _do()


def call(client, token, name, args, modern=False):
    resp = post(client, rpc('tools/call', {'name': name, 'arguments': args}, modern=modern),
                token)
    assert resp.status_code == 200, resp.data
    return resp.get_json()['result']


def text_of(result):
    return '\n'.join(block['text'] for block in result['content'] if block['type'] == 'text')


def api_key(user):
    def _do():
        raw, _key = ApiKey.issue(db.session.get(User, user.id), 'k')
        db.session.commit()
        return raw
    return in_app(_do)


def used_today(user):
    return in_app(lambda: Usage.get(f'u:{user.id}', today()))


def file_rows(user):
    return in_app(lambda: [(row.name, row.kind) for row in db.session.execute(
        select(ConnectorFile).where(ConnectorFile.user_id == user.id)
        .order_by(ConnectorFile.created_at)).scalars()])


# --------------------------------------------------------------------------
# A call runs the API and keeps its result in /files
# --------------------------------------------------------------------------
def test_a_merge_runs_the_api_and_keeps_its_result(connector, user, token, pdfs):
    first = put(user, pdfs('a.pdf', pages=2, marker='Alpha'))
    second = put(user, pdfs('b.pdf', pages=1, marker='Beta'))
    result = call(connector, token, 'docist_merge', {'file_ids': [first, second],
                                                     'output_name': 'joined'})
    assert result['isError'] is False, result
    data = result['structuredContent']
    assert data['name'] == 'joined.pdf' and data['pages'] == 3
    assert data['download_url'] == f"{ISSUER}/files/{data['file_id']}"
    assert data['file_id'] not in (first, second)
    assert file_rows(user)[-1] == ('joined.pdf', 'result')
    on_disk = connector.files_dir / data['file_id']
    assert on_disk.stat().st_size == data['size_bytes']
    assert len(PdfReader(str(on_disk)).pages) == 3
    assert data['file_id'] in text_of(result) and data['download_url'] in text_of(result)
    # The owner downloads it with their browser session.
    sign_in(connector, user)
    got = connector.get(f"/files/{data['file_id']}", base_url=ISSUER)
    assert got.status_code == 200 and got.data == on_disk.read_bytes()


def test_a_result_feeds_the_next_call(connector, user, token, pdfs):
    source = put(user, pdfs('long.pdf', pages=4))
    first = call(connector, token, 'docist_extract_pages', {'file_id': source,
                                                            'ranges': '2-3'})
    assert first['isError'] is False, first
    assert first['structuredContent']['pages'] == 2
    second = call(connector, token, 'docist_rotate_pages',
                  {'file_id': first['structuredContent']['file_id'], 'angle': 90})
    assert second['isError'] is False, second
    assert second['structuredContent']['pages'] == 2


def test_the_modern_era_gives_a_resource_link(connector, user, token, pdfs):
    source = put(user, pdfs())
    result = call(connector, token, 'docist_compress', {'file_id': source}, modern=True)
    assert result['isError'] is False, result
    links = [b for b in result['content'] if b['type'] == 'resource_link']
    assert links and links[0]['uri'] == result['structuredContent']['download_url']
    assert links[0]['mimeType'] == 'application/pdf'


def test_text_comes_back_inline_up_to_the_cap(connector, user, token, pdfs, monkeypatch):
    source = put(user, pdfs(marker='InlineMarker'))
    result = call(connector, token, 'docist_extract_text', {'file_id': source})
    assert result['isError'] is False, result
    inline = [b for b in result['content'] if b['type'] == 'resource']
    assert inline and 'InlineMarker' in inline[0]['resource']['text']
    assert tools.TEXT_INLINE_MAX == 60_000

    monkeypatch.setattr(tools, 'TEXT_INLINE_MAX', 5)
    result = call(connector, token, 'docist_extract_text', {'file_id': source})
    assert result['isError'] is False
    assert not [b for b in result['content'] if b['type'] == 'resource']
    assert 'not shown here' in text_of(result)
    # The whole text is still a file in /files.
    assert 'InlineMarker' in (connector.files_dir
                              / result['structuredContent']['file_id']).read_text()


def test_no_base64_anywhere(connector, user, token, pdfs):
    source = put(user, pdfs())
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 180})
    kinds = {block['type'] for block in result['content']}
    assert kinds <= {'text', 'resource_link', 'resource'}
    assert 'blob' not in json.dumps(result)


# --------------------------------------------------------------------------
# File ids: the caller's own, live files only
# --------------------------------------------------------------------------
def test_another_persons_file_id_is_no_such_file(connector, user, token, pdfs, make_user):
    other = make_user('other@x.io')
    theirs = put(other, pdfs('theirs.pdf', folder='other'))
    refused = call(connector, token, 'docist_rotate_pages', {'file_id': theirs, 'angle': 90})
    unknown = call(connector, token, 'docist_rotate_pages', {'file_id': '0' * 32, 'angle': 90})
    malformed = call(connector, token, 'docist_rotate_pages', {'file_id': '../x', 'angle': 90})
    for result, shown in ((refused, theirs), (unknown, '0' * 32), (malformed, '../x')):
        assert result['isError'] is True
        assert text_of(result).startswith('No such file:')
    # Word for word the same, but for the id it echoes.
    assert text_of(refused).replace(theirs, 'X') == text_of(unknown).replace('0' * 32, 'X')
    assert file_rows(user) == []
    assert file_rows(other) == [('theirs.pdf', 'upload')]


def test_another_persons_file_in_a_merge_or_packet(connector, user, token, pdfs, make_user):
    mine = put(user, pdfs('mine.pdf'))
    theirs = put(make_user('other@x.io'), pdfs('theirs.pdf', folder='other'))
    merge = call(connector, token, 'docist_merge', {'file_ids': [mine, theirs]})
    packet = call(connector, token, 'docist_packet', {'sections': [
        {'items': [{'file_id': mine}, {'file_id': theirs}]}]})
    for result in (merge, packet):
        assert result['isError'] is True and text_of(result).startswith('No such file:')
    assert file_rows(user) == [('mine.pdf', 'upload')]


def test_an_expired_file_is_no_such_file(connector, user, token, pdfs, monkeypatch):
    source = put(user, pdfs())

    def expire():
        db.session.get(ConnectorFile, source).expires_at = store.utcnow()
        db.session.commit()
    in_app(expire)
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is True and text_of(result).startswith('No such file:')


def test_a_wrong_type_is_refused_before_the_api(connector, user, token, tmp_path, monkeypatch):
    note = tmp_path / 'note.md'
    note.write_text('# Note\n\nHello.\n')
    source = put(user, note)
    called = []
    monkeypatch.setattr(inprocess, 'run_wsgi_app', lambda *a: called.append(a))
    result = call(connector, token, 'docist_booklet', {'file_id': source})
    assert result['isError'] is True and '.pdf' in text_of(result)
    assert called == []


# --------------------------------------------------------------------------
# The packet: built from its own uploads
# --------------------------------------------------------------------------
def test_same_named_files_go_up_as_scan_and_scan_2(connector, user, token, pdfs,
                                                    monkeypatch):
    one = put(user, pdfs('scan.pdf', marker='FirstScan', folder='a'))
    two = put(user, pdfs('scan.pdf', marker='SecondScan', folder='b'))
    seen = []
    real = inprocess.build_environ

    def spy(endpoint, field, uploads, data):
        seen.append((endpoint, field, [name for _path, name in uploads], data))
        return real(endpoint, field, uploads, data)
    monkeypatch.setattr(inprocess, 'build_environ', spy)
    result = call(connector, token, 'docist_packet', {
        'bookmarks': True, 'sections': [{'title': 'Scans', 'items': [
            {'file_id': one}, {'file_id': two}, {'file_id': one, 'pages': '1'}]}]})
    assert result['isError'] is False, result
    endpoint, field, names, data = seen[0]
    assert endpoint == '/api/v1/packet' and field == 'files[]'
    assert names == ['scan.pdf', 'scan-2.pdf']          # one upload per distinct file
    packet = json.loads(data['packet'])
    files = [item['file'] for item in packet['sections'][0]['items']]
    assert files == ['scan.pdf', 'scan-2.pdf', 'scan.pdf']
    # The renamed twin keeps the name the person knows as its label.
    assert packet['sections'][0]['items'][1]['label'] == 'scan.pdf'
    out = connector.files_dir / result['structuredContent']['file_id']
    assert len(PdfReader(str(out)).pages) == 3
    assert result['structuredContent']['pages'] == 3


# --------------------------------------------------------------------------
# What a call costs
# --------------------------------------------------------------------------
def test_a_call_costs_one_operation_and_a_failure_none(connector, user, token, pdfs, metered):
    source = put(user, pdfs())
    assert used_today(user) == 0
    done = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert done['isError'] is False and used_today(user) == 1
    assert done['structuredContent']['operations_left_today'] == 2
    failed = call(connector, token, 'docist_extract_pages', {'file_id': source,
                                                             'ranges': '9-12'})
    assert failed['isError'] is True and used_today(user) == 1
    listed = call(connector, token, 'docist_list_files', {})
    assert listed['isError'] is False and used_today(user) == 1


def test_the_daily_limit_is_shared_with_api_keys(connector, user, token, pdfs, metered):
    metered(free=2)
    source = put(user, pdfs())
    raw_key = api_key(user)
    with open(pdfs('k.pdf', folder='k'), 'rb') as handle:
        resp = connector.post('/api/v1/pages/rotate', data={'file': (handle, 'k.pdf'), 'angle': '90'},
                              headers={'Authorization': f'Bearer {raw_key}'})
    assert resp.status_code == 200 and used_today(user) == 1
    assert call(connector, token, 'docist_rotate_pages',
                {'file_id': source, 'angle': 90})['isError'] is False
    assert used_today(user) == 2
    over = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert over['isError'] is True
    assert text_of(over).startswith('Daily limit reached.') and 'midnight UTC' in text_of(over)
    assert used_today(user) == 2


def test_a_paid_account_has_its_paid_limit(connector, make_user, pdfs, metered):
    metered(free=1, paid=0)
    paid = make_user('paid@x.io', plan='paid')
    raw = mint(paid.id)[0]
    source = put(paid, pdfs())
    for _ in range(3):
        result = call(connector, raw, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
        assert result['isError'] is False, result
        assert result['structuredContent']['operations_left_today'] is None


# --------------------------------------------------------------------------
# The caps and an owner that is gone
# --------------------------------------------------------------------------
def test_a_call_at_a_cap_is_refused_before_it_runs(connector, user, token, pdfs, metered,
                                                    monkeypatch):
    source = put(user, pdfs())
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_FILES', 1)
    called = []
    monkeypatch.setattr(inprocess, 'run_wsgi_app', lambda *a: called.append(a))
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is True
    assert 'holds 1 files' in text_of(result) and f'{ISSUER}/files' in text_of(result)
    assert called == [] and used_today(user) == 0


def test_a_result_is_kept_past_a_cap_and_the_next_call_refused(connector, user, token, pdfs,
                                                                 monkeypatch):
    source = put(user, pdfs(pages=3))
    size = (connector.files_dir / source).stat().st_size
    monkeypatch.setitem(app.config, 'FILES_ACCOUNT_BYTES', size + 1)
    first = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert first['isError'] is False, first                 # under the cap before it ran
    assert len(file_rows(user)) == 2                         # kept, past the cap
    second = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert second['isError'] is True and 'MB in all' in text_of(second)
    assert len(file_rows(user)) == 2


def test_a_result_whose_owner_went_is_removed(connector, user, token, pdfs, monkeypatch):
    source = put(user, pdfs())
    monkeypatch.setattr(store.billing, 'lock_user', lambda user_id: None)
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is True and 'no longer exists' in text_of(result)
    assert sorted(p.name for p in connector.files_dir.iterdir() if p.is_file()) == [source]


# --------------------------------------------------------------------------
# A file that fails under a call
# --------------------------------------------------------------------------
def _no_lane_left(connector):
    lanes = connector.files_dir / inprocess.LANES_DIR
    return not lanes.exists() or list(lanes.iterdir()) == []


def _logged_without_personal_data(caplog, user, *file_ids):
    lines = [r.getMessage() for r in caplog.records if r.name == 'mcp_remote.tools']
    assert lines, 'the file error was not logged'
    for line in lines:
        assert user.email not in line and str(user.id) not in line.split('(')[0]
        for file_id in file_ids:
            assert file_id not in line
        assert '/' not in line                     # no path
    return lines


@pytest.mark.parametrize('error, says', [
    (None, 'no longer in Docist'),
    (PermissionError(errno.EACCES, 'Permission denied'), 'could not read the files'),
])
def test_an_upload_gone_or_unreadable_as_the_call_opens_it(connector, user, token, pdfs,
                                                            metered, monkeypatch, caplog,
                                                            error, says):
    source = put(user, pdfs())
    real = inprocess.build_environ

    def between_bind_and_open(endpoint, field, uploads, data):
        if error is not None:
            raise error
        for path, _name in uploads:
            os.remove(path)        # the janitor or the person, after the ids were bound
        return real(endpoint, field, uploads, data)
    monkeypatch.setattr(inprocess, 'build_environ', between_bind_and_open)
    caplog.set_level(logging.WARNING, logger='mcp_remote.tools')
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is True
    assert says in text_of(result) and 'Nothing was charged' in text_of(result)
    assert used_today(user) == 0
    assert _no_lane_left(connector)
    lines = _logged_without_personal_data(caplog, user, source)
    assert 'ENOENT' in lines[0] if error is None else 'EACCES' in lines[0]
    monkeypatch.setattr(inprocess, 'build_environ', real)
    again = put(user, pdfs('b.pdf', folder='b'))
    assert call(connector, token, 'docist_rotate_pages',
                {'file_id': again, 'angle': 90})['isError'] is False   # the lane is free


@pytest.mark.parametrize('code, says', [
    (errno.ENOSPC, "the server's disk is full"),
    (errno.EIO, "a storage error on Docist's server"),
])
def test_a_result_that_cannot_be_written_is_an_error_and_free(connector, user, token, pdfs,
                                                              metered, monkeypatch, caplog,
                                                              code, says):
    source = put(user, pdfs())
    real = store.add_result

    def failing_disk(user_id, name, write):
        def write_then_fail(path):
            write(path)
            raise OSError(code, os.strerror(code), path)
        return real(user_id, name, write_then_fail)
    monkeypatch.setattr(store, 'add_result', failing_disk)
    caplog.set_level(logging.WARNING, logger='mcp_remote.tools')
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is True, result
    assert says in text_of(result) and 'Nothing was charged' in text_of(result)
    assert used_today(user) == 0                    # the API counted it; the call gave it back
    assert file_rows(user) == [('doc.pdf', 'upload')]
    assert sorted(p.name for p in connector.files_dir.iterdir() if p.is_file()) == [source]
    assert _no_lane_left(connector)
    lines = _logged_without_personal_data(caplog, user, source)
    assert errno.errorcode[code] in lines[0]
    monkeypatch.setattr(store, 'add_result', real)
    done = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert done['isError'] is False and used_today(user) == 1


def test_a_result_gone_before_its_text_is_read_still_answers(tmp_path):
    assert tools._inline_text(str(tmp_path / 'gone.txt'), 'gone.txt') is None


# --------------------------------------------------------------------------
# One call per account
# --------------------------------------------------------------------------
def _hold_lane_elsewhere(user_id):
    """Another process holding the account's lane, as the other gunicorn
    worker would; returns the process, which holds it until stdin closes."""
    path = inprocess.lane_path(user_id, app.config)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, '-c',
         'import fcntl,os,sys\n'
         f'fd=os.open({path!r}, os.O_RDWR|os.O_CREAT)\n'
         'fcntl.flock(fd, fcntl.LOCK_EX)\n'
         'print("held", flush=True)\n'
         'sys.stdin.read()\n'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == 'held'
    return proc


def test_a_second_call_while_one_runs_is_busy(connector, user, token, pdfs, metered,
                                               make_user):
    source = put(user, pdfs())
    other = make_user('other@x.io')
    other_source = put(other, pdfs('o.pdf', folder='o'))
    holder = _hold_lane_elsewhere(user.id)
    try:
        busy = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
        assert busy['isError'] is True and text_of(busy) == tools.BUSY
        assert used_today(user) == 0
        # Listing files takes no lane, and another account is not held up.
        assert call(connector, token, 'docist_list_files', {})['isError'] is False
        theirs = call(connector, mint(other.id)[0], 'docist_rotate_pages',
                      {'file_id': other_source, 'angle': 90})
        assert theirs['isError'] is False
    finally:
        holder.stdin.close()
        holder.wait(10)
    again = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert again['isError'] is False


def test_a_call_leaves_no_lane_behind(connector, user, token, pdfs):
    source = put(user, pdfs())
    assert call(connector, token, 'docist_rotate_pages',
                {'file_id': source, 'angle': 90})['isError'] is False
    lanes = connector.files_dir / inprocess.LANES_DIR
    assert list(lanes.iterdir()) == []
    # And the files janitor, which judges files/ itself, never sees it.
    assert in_app(lambda: store.sweep(app.config))['orphans'] == 0


def test_a_lane_removed_under_a_waiting_call_is_taken_afresh(connector, user):
    """A call that locks the file of a call that just ended (and removed it)
    takes a new file, so two calls never hold two different files."""
    holder = _hold_lane_elsewhere(user.id)
    path = inprocess.lane_path(user.id, app.config)
    with app.app_context():
        with inprocess.account_lane(user.id) as held:
            assert held is False
        os.unlink(path)          # what the ending call does, still holding it
        with inprocess.account_lane(user.id) as held:
            assert held is True
            assert os.path.exists(path)
            with inprocess.account_lane(user.id) as again:
                assert again is False
        assert not os.path.exists(path)
    holder.stdin.close()
    holder.wait(10)


def test_two_concurrent_calls_of_one_account(connector, user, token, pdfs, monkeypatch):
    """A real second request while the first is inside its API call."""
    source = put(user, pdfs())
    inside, release = threading.Event(), threading.Event()
    real = inprocess.run_wsgi_app

    def slow(*args):
        inside.set()
        assert release.wait(30)
        return real(*args)
    monkeypatch.setattr(inprocess, 'run_wsgi_app', slow)
    results = {}

    def first():
        with app.test_client() as other_client:
            results['first'] = call(other_client, token, 'docist_rotate_pages',
                                    {'file_id': source, 'angle': 90})
    worker = threading.Thread(target=first)
    worker.start()
    try:
        assert inside.wait(30)
        second = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
        assert second['isError'] is True and text_of(second) == tools.BUSY
    finally:
        release.set()
        worker.join(60)
    assert results['first']['isError'] is False, results['first']


# --------------------------------------------------------------------------
# The outer request commits before the inner call
# --------------------------------------------------------------------------
def test_the_outer_request_commits_before_the_inner_call(connector, user, token, pdfs,
                                                          monkeypatch):
    source = put(user, pdfs())
    seen = {}
    real_marker = inprocess.internal_call
    real_run = inprocess.run_wsgi_app

    def marker(user_id):
        seen['outer_open'] = db.session().in_transaction()
        seen['outer'] = db.session()
        return real_marker(user_id)

    def run(*args):
        seen['inner'] = db.session()
        return real_run(*args)
    monkeypatch.setattr(inprocess, 'internal_call', marker)
    monkeypatch.setattr(inprocess, 'run_wsgi_app', run)
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is False
    assert seen['outer_open'] is False
    assert seen['inner'] is not seen['outer']


# --------------------------------------------------------------------------
# The internal identity
# --------------------------------------------------------------------------
def _rotate_form(pdfs):
    return {'file': (open(pdfs('f.pdf', folder='f'), 'rb'), 'f.pdf'), 'angle': '90'}


@pytest.mark.parametrize('header', ['docist.internal_call', 'Docist-Internal-Call',
                                    'Docist_Internal_Call', 'X-Docist-Internal-Call'])
def test_a_client_header_cannot_name_a_user(connector, user, pdfs, header, monkeypatch):
    monkeypatch.setitem(app.config, 'API_ANONYMOUS', False)
    resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                          headers={header: str(user.id)})
    assert resp.status_code == 401
    assert resp.get_json()['error'].startswith('API key required')


def test_a_query_string_cannot_name_a_user(connector, user, pdfs, monkeypatch):
    monkeypatch.setitem(app.config, 'API_ANONYMOUS', False)
    resp = connector.post(f'/api/v1/pages/rotate?docist.internal_call={user.id}',
                          data=_rotate_form(pdfs))
    assert resp.status_code == 401
    assert resp.get_json()['error'].startswith('API key required')


def test_a_forged_header_with_anonymous_use_stays_anonymous(connector, user, pdfs, metered,
                                                            monkeypatch):
    monkeypatch.setitem(app.config, 'API_ANONYMOUS', True)
    metered(anon=7, free=1000)
    resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                          headers={'docist.internal_call': str(user.id)})
    assert resp.status_code == 200
    assert resp.headers['X-Docist-Usage-Limit'] == '7'
    assert used_today(user) == 0


@pytest.mark.parametrize('value', [lambda u: u.id, lambda u: str(u.id), lambda u: object(),
                                   lambda u: {'user_id': u.id}])
def test_anything_but_a_live_internal_call_under_the_key_is_401(connector, user, pdfs, value,
                                                                caplog):
    resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                          environ_overrides={identity.INTERNAL_CALL_KEY: value(user)})
    assert resp.status_code == 401
    assert 'not a live internal call' in caplog.text


def test_a_stale_internal_call_is_401(connector, user, pdfs, caplog):
    with identity.internal_call(user.id) as marker:
        pass
    resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                          environ_overrides={identity.INTERNAL_CALL_KEY: marker})
    assert resp.status_code == 401
    assert 'not a live internal call' in caplog.text


def test_a_lookalike_instance_is_401(connector, user, pdfs):
    class InternalCall:   # same name, not the app's class
        def __init__(self, user_id):
            self.user_id = user_id
    resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                          environ_overrides={identity.INTERNAL_CALL_KEY: InternalCall(user.id)})
    assert resp.status_code == 401


def test_a_live_internal_call_is_its_user(connector, user, pdfs, metered):
    with identity.internal_call(user.id) as marker:
        resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                              environ_overrides={identity.INTERNAL_CALL_KEY: marker})
    assert resp.status_code == 200 and used_today(user) == 1


def test_an_internal_call_with_authorization_is_refused(connector, user, pdfs, caplog):
    raw_key = api_key(user)
    with identity.internal_call(user.id) as marker:
        resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                              headers={'Authorization': f'Bearer {raw_key}'},
                              environ_overrides={identity.INTERNAL_CALL_KEY: marker})
    assert resp.status_code == 401
    assert 'carries an Authorization header' in caplog.text


@pytest.mark.parametrize('change', ['disabled', 'unverified', 'deleted'])
def test_an_internal_call_rechecks_the_account(connector, user, pdfs, change):
    def apply():
        row = db.session.get(User, user.id)
        if change == 'disabled':
            row.disabled = True
        elif change == 'unverified':
            row.verified_at = None
        else:
            db.session.delete(row)
        db.session.commit()
    in_app(apply)
    with identity.internal_call(user.id) as marker:
        resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                              environ_overrides={identity.INTERNAL_CALL_KEY: marker})
    assert resp.status_code == 401


@pytest.mark.parametrize('change', ['disabled', 'unverified'])
def test_an_account_changed_mid_call_is_refused(connector, user, token, pdfs, metered,
                                                monkeypatch, change):
    """The token passed at the door; the account changes before the API runs."""
    source = put(user, pdfs())
    real = store.cap_refusal

    def change_then_check(user_id, *args, **kwargs):
        row = db.session.get(User, user_id)
        if change == 'disabled':
            row.disabled = True
        else:
            row.verified_at = None
        return real(user_id, *args, **kwargs)
    monkeypatch.setattr(store, 'cap_refusal', change_then_check)
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is True
    assert 'can no longer be used' in text_of(result)
    assert used_today(user) == 0 and len(file_rows(user)) == 1


def test_the_key_is_not_read_outside_the_api(connector, user, login):
    with identity.internal_call(user.id) as marker:
        resp = connector.get('/account', environ_overrides={identity.INTERNAL_CALL_KEY: marker})
    assert resp.status_code in (302, 303) and '/login' in resp.headers['Location']


def test_the_post_limit_skips_live_internal_calls_only(connector, user, pdfs, monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_FORCE', True)
    monkeypatch.setitem(app.config, 'RATE_LIMIT_ENABLED', True)
    monkeypatch.setattr(app, 'limiter', RateLimiter(1, 60))
    with identity.internal_call(user.id) as marker:
        for _ in range(3):
            resp = connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                                  environ_overrides={identity.INTERNAL_CALL_KEY: marker})
            assert resp.status_code == 200
    statuses = [connector.post('/api/v1/pages/rotate', data=_rotate_form(pdfs),
                               environ_overrides={identity.INTERNAL_CALL_KEY: 'x'}).status_code
                for _ in range(2)]
    assert statuses == [401, 429]


def test_the_inner_request_copies_no_outer_header(connector, user, token, pdfs, monkeypatch):
    source = put(user, pdfs())
    seen = []
    real = inprocess.run_wsgi_app

    def spy(wsgi, environ):
        seen.append(dict(environ))
        return real(wsgi, environ)
    monkeypatch.setattr(inprocess, 'run_wsgi_app', spy)
    resp = post(connector, rpc('tools/call', {'name': 'docist_rotate_pages', 'arguments': {
        'file_id': source, 'angle': 90}}), token,
        headers={'Cookie': 'session=abc', 'X-Forwarded-For': '9.9.9.9'},
        environ_base={'REMOTE_ADDR': '203.0.113.5'})
    assert resp.get_json()['result']['isError'] is False
    environ = seen[0]
    assert not [key for key in environ if key.startswith('HTTP_') and key not in (
        'HTTP_HOST',)]
    assert environ['REMOTE_ADDR'] == '203.0.113.5'
    assert type(environ[identity.INTERNAL_CALL_KEY]) is identity.InternalCall


def test_a_result_downloads_when_the_folder_is_relative(connector, user, token, pdfs,
                                                        tmp_path, monkeypatch):
    """``files/`` as the app sets it, relative to the working directory, with
    the server started somewhere other than the app's own folder."""
    work = tmp_path / 'elsewhere'
    (work / 'files').mkdir(parents=True)
    monkeypatch.chdir(work)
    monkeypatch.setitem(app.config, 'FILES_FOLDER', 'files')
    source = put(user, pdfs())
    result = call(connector, token, 'docist_rotate_pages', {'file_id': source, 'angle': 90})
    assert result['isError'] is False, result
    sign_in(connector, user)
    got = connector.get(f"/files/{result['structuredContent']['file_id']}", base_url=ISSUER)
    assert got.status_code == 200
    assert got.data == (work / 'files' / result['structuredContent']['file_id']).read_bytes()
