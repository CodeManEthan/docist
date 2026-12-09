"""The MCP tool catalog (integrations/mcp/src/docist_mcp/catalog.py) against the API.

Every Docist MCP server builds its tools from that one catalog, so these
checks hold for all of them:

  * every /api/v1 operation has a tool, or sits in the catalog's one
    exclusion list with its reason; adding an operation without deciding
    which fails here;
  * the export endpoint has one tool per output kind;
  * names, titles, annotations, file roles and schemas follow one shape, and
    no description states a size limit (the server's answer decides);
  * each tool's form, as the catalog prepares it, is accepted by the real
    endpoint and answers the file the description names.

The catalog is loaded by path, the way the app loads it, because it is
standard library only and the app does not install its package.
"""
import importlib.util
import io
import json
import os
import re
import sys
from pathlib import Path

import pytest

import app as flask_app_module
from converters import supported_extensions
from pdf_ops.ocr import is_available as ocr_is_available
from routes import api, export

APP = flask_app_module.app
CATALOG_PATH = (Path(__file__).resolve().parents[2]
                / 'integrations' / 'mcp' / 'src' / 'docist_mcp' / 'catalog.py')


def _load_catalog():
    spec = importlib.util.spec_from_file_location('docist_mcp_catalog', CATALOG_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module      # dataclasses look the module up by name
    spec.loader.exec_module(module)
    return module


catalog = _load_catalog()
TOOL_IDS = [spec.name for spec in catalog.TOOLS]


# --------------------------------------------------------------------------
# Coverage: every operation has a tool or a stated reason
# --------------------------------------------------------------------------
def test_every_api_operation_has_a_tool_or_an_exclusion():
    tooled = {spec.endpoint for spec in catalog.TOOLS}
    excluded = set(catalog.EXCLUDED)
    missing = [op for op in api.OPERATIONS if op not in tooled and op not in excluded]
    assert not missing, f'API operations with no tool and no exclusion: {missing}'


def test_no_operation_is_both_a_tool_and_excluded():
    tooled = {spec.endpoint for spec in catalog.TOOLS}
    assert not tooled & set(catalog.EXCLUDED)


def test_tools_and_exclusions_name_only_real_operations():
    real = set(api.OPERATIONS)
    assert {spec.endpoint for spec in catalog.TOOLS} <= real
    assert set(catalog.EXCLUDED) <= real


def test_only_the_password_tools_are_excluded():
    assert set(catalog.EXCLUDED) == {'/api/v1/protect', '/api/v1/unlock'}
    for reason in catalog.EXCLUDED.values():
        assert 'password' in reason


def test_export_has_one_tool_per_output_kind():
    kinds = [spec.fixed.get('operation') for spec in catalog.TOOLS
             if spec.endpoint == '/api/v1/export']
    assert sorted(kinds) == sorted(export.VALID_OPERATIONS)


# --------------------------------------------------------------------------
# One shape for every tool
# --------------------------------------------------------------------------
def test_names_are_unique_prefixed_and_short():
    assert len(set(TOOL_IDS)) == len(TOOL_IDS)
    for name in TOOL_IDS:
        assert re.fullmatch(r'docist_[a-z0-9_]+', name), name
        assert len(name) <= 48, name     # room for a client's server prefix within 64


@pytest.mark.parametrize('spec', catalog.TOOLS, ids=TOOL_IDS)
def test_every_operation_tool_writes_a_new_file(spec):
    assert spec.annotations == {'readOnlyHint': False, 'destructiveHint': False,
                                'openWorldHint': False}
    assert spec.title and spec.title[0].isupper()
    assert spec.files in catalog.FILE_ROLES


@pytest.mark.parametrize('spec', catalog.TOOLS, ids=TOOL_IDS)
def test_descriptions_state_no_size_limit(spec):
    for mode in (catalog.LOCAL, catalog.REMOTE):
        text = catalog.description(spec, mode)
        assert not re.search(r'\d\s*(?:MB|MiB|GB)\b', text), (spec.name, mode)


def test_merge_description_lists_what_the_app_merges():
    listed = {ext.strip() for ext in catalog.MERGE_TYPES.split(',')}
    assert listed == {'.pdf', *supported_extensions()}


@pytest.mark.parametrize('spec', catalog.TOOLS, ids=TOOL_IDS)
def test_schemas_are_whole(spec):
    for mode in (catalog.LOCAL, catalog.REMOTE):
        schema = catalog.input_schema(spec, mode)
        assert schema['additionalProperties'] is False
        assert set(schema['required']) <= set(schema['properties'])
        for name, prop in schema['properties'].items():
            assert prop.get('description'), (spec.name, name)
            if 'default' in prop:        # every default passes its own schema
                catalog.validate_arguments({'properties': {name: prop}}, {name: prop['default']})


@pytest.mark.parametrize('spec', catalog.TOOLS, ids=TOOL_IDS)
def test_remote_options_are_the_local_options(spec):
    local = catalog.input_schema(spec, catalog.LOCAL)
    remote = catalog.input_schema(spec, catalog.REMOTE)
    local_file, remote_file = {
        catalog.ONE: ('path', 'file_id'), catalog.MANY: ('paths', 'file_ids'),
        catalog.ITEMS: ('sections', 'sections')}[spec.files]
    assert local_file in local['properties'] and remote_file in remote['properties']
    if spec.files == catalog.ITEMS:
        # The sections differ only in the key a file item names its file by.
        local_item = local['properties'][local_file]['items']['properties']['items']['items']
        remote_item = remote['properties'][remote_file]['items']['properties']['items']['items']
        assert (set(local_item['properties']) - {'path'}
                == set(remote_item['properties']) - {'file_id'})
        assert 'path' in local_item['properties'] and 'file_id' in remote_item['properties']
    local['properties'].pop(local_file)
    remote['properties'].pop(remote_file)
    assert local['properties'] == remote['properties']
    assert ([r for r in local['required'] if r != local_file]
            == [r for r in remote['required'] if r != remote_file])
    assert catalog.description(spec, catalog.LOCAL) != catalog.description(spec, catalog.REMOTE)


def test_validate_arguments():
    schema = catalog.input_schema(catalog.BY_NAME['docist_watermark'], catalog.REMOTE)
    catalog.validate_arguments(schema, {'file_id': 'a', 'text': 'DRAFT', 'opacity': 1})
    for bad in ({'file_id': 'a'}, {'file_id': 'a', 'text': ''},
                {'file_id': 'a', 'text': 'x', 'opacity': 2},
                {'file_id': 'a', 'text': 'x', 'font_size': 0},
                {'file_id': 'a', 'text': 'x', 'opacity': True},
                {'file_id': 'a', 'text': 'x', 'operation': 'images'}):
        with pytest.raises(catalog.InputError):
            catalog.validate_arguments(schema, bad)


def test_validate_arguments_new_option_kinds():
    nup = catalog.input_schema(catalog.BY_NAME['docist_n_up'], catalog.LOCAL)
    catalog.validate_arguments(nup, {'path': '/x.pdf', 'n': 4})
    bates = catalog.input_schema(catalog.BY_NAME['docist_bates_numbers'], catalog.LOCAL)
    catalog.validate_arguments(bates, {'path': '/x.pdf', 'color': '#a0b'})
    for schema, bad in ((nup, {'path': '/x.pdf', 'n': 3}),
                        (nup, {'path': '/x.pdf', 'n': '2'}),
                        (bates, {'path': '/x.pdf', 'color': 'red'}),
                        (bates, {'path': '/x.pdf', 'digits': 11}),
                        (bates, {'path': '/x.pdf', 'start': -1})):
        with pytest.raises(catalog.InputError):
            catalog.validate_arguments(schema, bad)


def test_fixed_fields_win_over_the_form():
    spec = catalog.BY_NAME['docist_export_images']
    data, _ = catalog.prepare(spec, {}, ['a.pdf'], lambda: {})
    assert data['operation'] == 'images'
    data, _ = catalog.prepare(catalog.BY_NAME['docist_extract_text'], {}, ['a.pdf'],
                              lambda: {})
    assert data['operation'] == 'text'


def test_pdf_only_tools_refuse_other_types_before_any_call():
    def formats():
        raise AssertionError('not needed')
    with pytest.raises(catalog.InputError, match='Accepted: .pdf'):
        catalog.prepare(catalog.BY_NAME['docist_compress'], {}, ['/tmp/a.docx'], formats)


def test_header_footer_needs_one_slot():
    spec = catalog.BY_NAME['docist_header_footer']
    with pytest.raises(catalog.InputError, match='at least one slot'):
        catalog.prepare(spec, {'header_left': '  '}, ['a.pdf'], lambda: {})


# --------------------------------------------------------------------------
# The catalog's form against the real endpoint
# --------------------------------------------------------------------------
# The required options (and any that make a short run) for each tool.
SAMPLE_ARGS = {
    'docist_merge': {},
    'docist_packet': {'cover_title': 'Catalog check', 'contents': True},
    'docist_convert': {'target': 'txt'},
    'docist_extract_pages': {'ranges': '1-2'},
    'docist_remove_pages': {'ranges': '2'},
    'docist_rotate_pages': {'angle': 90, 'ranges': '1'},
    'docist_split': {'mode': 'every_n', 'value': '1'},
    'docist_compress': {},
    'docist_ocr': {},
    'docist_extract_text': {},
    'docist_export_images': {'dpi': 30},
    'docist_booklet': {},
    'docist_n_up': {'n': 2},
    'docist_watermark': {'text': 'DRAFT'},
    'docist_header_footer': {'footer_center': 'Page {page} of {pages}'},
    'docist_bates_numbers': {'prefix': 'ACME'},
}


def test_every_tool_has_sample_arguments():
    assert set(SAMPLE_ARGS) == set(TOOL_IDS)


def _form_value(value):
    """A form value as an HTTP client sends it."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


@pytest.fixture
def anonymous(client):
    prev = APP.config['API_ANONYMOUS']
    APP.config['API_ANONYMOUS'] = True
    try:
        yield client
    finally:
        APP.config['API_ANONYMOUS'] = prev


@pytest.mark.parametrize('spec', catalog.TOOLS, ids=TOOL_IDS)
def test_the_endpoint_accepts_the_catalog_form(spec, anonymous, tmp_path, builders):
    if spec.name == 'docist_ocr' and not ocr_is_available():
        pytest.skip('Tesseract is not installed')
    args = dict(SAMPLE_ARGS[spec.name])
    count = 1 if spec.files == catalog.ONE else 2
    paths = [builders.pdf(tmp_path / f'doc{i}.pdf', pages=3, marker=f'Doc{i}')
             for i in range(count)]
    file_param = catalog.file_parameter(spec, catalog.LOCAL)[0]
    if spec.files == catalog.ITEMS:
        args[file_param] = [
            {'title': 'One', 'divider': True, 'items': [{'path': str(paths[0])}]},
            {'title': 'Two', 'items': [{'path': str(paths[1]), 'pages': '3,1', 'rotate': 90},
                                       {'blank': True}, {'path': str(paths[0]), 'pages': '2'}]}]
        names = catalog.item_files(args, catalog.LOCAL)
        uploads = [(p.name, p) for p in paths]
    else:
        args[file_param] = [str(p) for p in paths] if count > 1 else str(paths[0])
        names = [str(p) for p in paths]
        uploads = [(p.name, p) for p in paths]
    catalog.validate_arguments(catalog.input_schema(spec, catalog.LOCAL), args)
    if spec.files != catalog.ITEMS:
        args.pop(file_param)     # the other roles' prepare() never sees the files

    formats = anonymous.get('/api/v1/formats').get_json()
    data, action = catalog.prepare(spec, args, [os.path.basename(n) for n in names],
                                   lambda: formats)
    assert action
    form = {key: _form_value(value) for key, value in data.items()}
    form[spec.field] = [(io.BytesIO(p.read_bytes()), name) for name, p in uploads]

    response = anonymous.post(spec.endpoint, data=form, content_type='multipart/form-data')
    assert response.status_code == 200, (spec.name, response.get_data(as_text=True)[:300])
    got = response.headers['Content-Disposition']
    expected_ext = os.path.splitext(catalog.fallback_name(spec, args))[1]
    assert re.search(re.escape(expected_ext) + r'"?$', got), (spec.name, got)


# --------------------------------------------------------------------------
# The packet tool's items role
# --------------------------------------------------------------------------
def test_unique_names_number_repeats_before_the_extension():
    assert catalog.unique_names(['scan.pdf', 'a.md', 'scan.pdf', 'scan.pdf']) == [
        'scan.pdf', 'a.md', 'scan-2.pdf', 'scan-3.pdf']
    assert catalog.unique_names(['scan-2.pdf', 'scan.pdf', 'scan.pdf']) == [
        'scan-2.pdf', 'scan.pdf', 'scan-3.pdf']
    assert catalog.unique_names(['README', 'README']) == ['README', 'README-2']


def test_a_renamed_unlabelled_item_is_labelled_with_its_own_name():
    args = {'sections': [{'title': 'A', 'items': [
        {'path': '/one/scan.pdf'}, {'blank': True}, {'path': '/two/scan.pdf'},
        {'path': '/three/scan.pdf', 'label': 'Back page'},
        {'path': '/four/scan.pdf', 'label': '  '}, {'path': '/one/scan.pdf'}]}]}
    originals = ['scan.pdf'] * 5
    names = ['scan.pdf', 'scan-2.pdf', 'scan-3.pdf', 'scan-4.pdf', 'scan.pdf']
    labelled = catalog.label_renamed(args, originals, names)
    items = labelled['sections'][0]['items']
    assert [item.get('label') for item in items] == [
        None, None, 'scan.pdf', 'Back page', 'scan.pdf', None]
    assert labelled['sections'][0]['title'] == 'A'
    assert 'label' not in args['sections'][0]['items'][2]       # the call's args unchanged

    form = json.loads(catalog._packet_form(labelled, names)[catalog.PACKET_FIELD])
    entries = [i for i in form['sections'][0]['items'] if i.get('kind') != 'blank']
    assert [(e['file'], e.get('label')) for e in entries] == [
        ('scan.pdf', None), ('scan-2.pdf', 'scan.pdf'), ('scan-3.pdf', 'Back page'),
        ('scan-4.pdf', 'scan.pdf'), ('scan.pdf', None)]


def test_item_files_lists_each_file_item_in_order():
    args = {'sections': [{'items': [{'path': '/a.pdf'}, {'blank': True}]},
                         {'items': [{'path': '/b.md'}, {'path': '/a.pdf'}]}]}
    assert catalog.item_files(args, catalog.LOCAL) == ['/a.pdf', '/b.md', '/a.pdf']
    remote = {'sections': [{'items': [{'file_id': 'f1'}, {'blank': True}]}]}
    assert catalog.item_files(remote, catalog.REMOTE) == ['f1']


@pytest.mark.parametrize('items,needle', [
    ([{'blank': True}], 'at least one file'),
    ([{}], 'either a file'),
    ([{'path': '/a.pdf', 'blank': True}], 'either a file'),
])
def test_item_files_refuses_a_bad_item(items, needle):
    with pytest.raises(catalog.InputError, match=needle):
        catalog.item_files({'sections': [{'items': items}]}, catalog.LOCAL)


def test_the_packet_form_is_the_apis_description():
    spec = catalog.BY_NAME['docist_packet']
    args = {'cover_title': 'Pack', 'cover_note': '  ', 'contents': True, 'paper': 'a4',
            'sections': [{'title': 'S', 'divider': True, 'items': [
                {'path': '/x/a.pdf', 'pages': '3,1', 'rotate': 90, 'label': 'First'},
                {'blank': True}, {'path': '/y/a.pdf', 'pages': ' '}]}]}
    data, action = catalog.prepare(spec, args, ['a.pdf', 'a-2.pdf'],
                                   lambda: {'merge_extensions': ['.pdf']})
    assert set(data) == {'packet'} and action == 'Built a packet of 2 files'
    packet = json.loads(data['packet'])
    assert packet['cover'] == {'title': 'Pack'}
    assert packet['options']['paper'] == 'a4' and packet['options']['contents'] is True
    assert packet['sections'] == [{'title': 'S', 'divider': True, 'items': [
        {'id': 'section 1 item 1', 'file': 'a.pdf', 'label': 'First', 'pages': '3,1',
         'rotate': 90},
        {'id': 'section 1 item 2', 'kind': 'blank'},
        {'id': 'section 1 item 3', 'file': 'a-2.pdf'}]}]


def test_the_packet_tool_refuses_types_the_app_cannot_merge():
    spec = catalog.BY_NAME['docist_packet']
    args = {'sections': [{'items': [{'path': '/a.exe'}]}]}
    with pytest.raises(catalog.InputError, match='Unsupported file type'):
        catalog.prepare(spec, args, ['a.exe'], lambda: {'merge_extensions': ['.pdf']})


@pytest.mark.parametrize('sections,needle', [
    ([], 'at least 1'),
    ([{'title': 'x'}], 'needs items'),
    ([{'items': []}], 'at least 1'),
    ([{'items': [{'path': '/a.pdf', 'rotate': 45}]}], 'rotate must be one of'),
    ([{'items': [{'path': '/a.pdf', 'pages': 3}]}], 'pages must be string'),
    ([{'items': [{'path': '/a.pdf', 'colour': 'red'}]}], 'unknown key'),
    ([{'items': [{'file_id': 'f1'}]}], 'unknown key'),
    ([{'items': [{'path': ''}]}], 'must not be empty'),
    (['nope'], 'must be object'),
])
def test_the_sections_schema_is_checked(sections, needle):
    schema = catalog.input_schema(catalog.BY_NAME['docist_packet'], catalog.LOCAL)
    with pytest.raises(catalog.InputError, match=re.escape(needle)):
        catalog.validate_arguments(schema, {'sections': sections})
