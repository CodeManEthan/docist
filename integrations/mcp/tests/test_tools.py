"""Every tool, end to end, against the real Docist app on a local port."""
import io
import shutil
import zipfile
from pathlib import Path

import pytest
from pypdf import PdfReader

from helpers import call, error_text

# Every API operation but Protect and Unlock, whose passwords would pass
# through the assistant's chat.
TOOL_NAMES = {
    'docist_merge', 'docist_packet', 'docist_convert', 'docist_extract_pages',
    'docist_remove_pages',
    'docist_rotate_pages', 'docist_split', 'docist_compress', 'docist_ocr',
    'docist_extract_text', 'docist_export_images', 'docist_booklet', 'docist_n_up',
    'docist_watermark', 'docist_header_footer', 'docist_bates_numbers',
}


def ok(result):
    assert not result.is_error, ' '.join(getattr(b, 'text', '') for b in result.content)
    data = result.structured_content
    path = Path(data['output_path'])
    assert path.is_file()
    assert data['summary'] and '\n' not in data['summary']
    return path, data['summary']


def pages(path):
    return len(PdfReader(str(path)).pages)


def text_of(path):
    return '\n'.join(page.extract_text() or '' for page in PdfReader(str(path)).pages)


def test_lists_exactly_the_tools(make_server):
    import asyncio
    from mcp import Client

    async def go():
        async with Client(make_server()) as client:
            return (await client.list_tools()).tools
    tools = asyncio.run(go())
    assert {t.name for t in tools} == TOOL_NAMES
    for tool in tools:
        assert len(tool.description) > 80
        assert tool.input_schema['type'] == 'object'
        assert tool.output_schema['required'] == ['output_path', 'summary']


def test_merge_three_files_in_order(make_server, samples):
    report, note, chart = (samples[n] for n in
                           ('sample-report.pdf', 'sample-note.md', 'sample-chart.png'))
    result = call(make_server(), 'docist_merge',
                  {'paths': [str(note), str(report), str(chart)]})
    out, summary = ok(result)
    assert out.parent == note.parent
    assert out.name == 'sample-note-merged.pdf'
    assert 'Merged 3 files' in summary and 'operations left today' in summary
    assert pages(out) == pages(report) + 2
    reader = PdfReader(str(out))
    assert [item.title for item in reader.outline] == [
        'sample-note', 'sample-report', 'sample-chart']


def test_merge_output_name_and_never_overwrites(make_server, samples):
    report = samples['sample-report.pdf']
    server = make_server()
    args = {'paths': [str(report), str(samples['sample-note.md'])],
            'output_name': 'packet', 'page_numbers': False}
    first, _ = ok(call(server, 'docist_merge', args))
    second, _ = ok(call(server, 'docist_merge', args))
    assert first.name == 'packet.pdf'
    assert second.name == 'packet-2.pdf'
    # The inputs are untouched.
    assert report.read_bytes() == (Path(__file__).parents[3] / 'static/samples/sample-report.pdf').read_bytes()


def test_merge_interleave(make_server, samples, tmp_path):
    fronts = samples['sample-report.pdf']
    backs = tmp_path / 'backs.pdf'
    shutil.copy(fronts, backs)
    out, _ = ok(call(make_server(), 'docist_merge',
                     {'paths': [str(fronts), str(backs)], 'interleave': True}))
    assert pages(out) == 2 * pages(fronts)


def test_convert_markdown_to_pdf(make_server, samples):
    out, summary = ok(call(make_server(), 'docist_convert',
                           {'path': str(samples['sample-note.md']), 'target': 'pdf'}))
    assert out.name == 'sample-note.pdf'
    assert pages(out) >= 1
    assert 'to .pdf' in summary


def test_convert_png_to_jpg(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_convert',
                     {'path': str(samples['sample-chart.png']), 'target': '.jpg'}))
    assert out.suffix == '.jpg'
    assert out.read_bytes()[:3] == b'\xff\xd8\xff'


def test_convert_multipage_pdf_to_png_is_a_zip(make_server, samples):
    out, summary = ok(call(make_server(), 'docist_convert',
                           {'path': str(samples['sample-report.pdf']), 'target': '.png'}))
    assert out.suffix == '.zip'
    assert '2 files' in summary


def test_convert_refuses_an_impossible_target_before_uploading(make_server, samples):
    message = error_text(call(make_server('limited'), 'docist_convert',
                              {'path': str(samples['sample-note.md']), 'target': '.xlsx'}))
    # The limited key would have answered 429: the refusal came first.
    assert "can't convert .md to .xlsx" in message
    assert '.pdf' in message


def test_extract_pages(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_extract_pages',
                     {'path': str(samples['sample-report.pdf']), 'ranges': '2'}))
    assert out.name == 'sample-report_extracted.pdf'
    assert pages(out) == 1


def test_extract_pages_bad_range_is_the_api_message(make_server, samples):
    message = error_text(call(make_server(), 'docist_extract_pages',
                              {'path': str(samples['sample-report.pdf']), 'ranges': '9'}))
    assert '9' in message


def test_extract_text(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_extract_text',
                     {'path': str(samples['sample-report.pdf'])}))
    assert out.name == 'sample-report.txt'
    body = out.read_text()
    assert '--- Page 1 ---' in body and '--- Page 2 ---' in body


def test_split_every_page(make_server, samples):
    out, summary = ok(call(make_server(), 'docist_split',
                           {'path': str(samples['sample-report.pdf']),
                            'mode': 'every_n', 'value': '1'}))
    assert out.name == 'sample-report_split.zip'
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert len(names) == 2
        assert all(len(PdfReader(io.BytesIO(zf.read(n))).pages) == 1 for n in names)
    assert '2 files' in summary


def test_split_by_ranges(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_split',
                     {'path': str(samples['sample-report.pdf']),
                      'mode': 'ranges', 'value': '1;2;1-2'}))
    with zipfile.ZipFile(out) as zf:
        assert len(zf.namelist()) == 3


def test_booklet(make_server, samples):
    out, summary = ok(call(make_server(), 'docist_booklet',
                           {'path': str(samples['sample-report.pdf']), 'paper': 'a4'}))
    assert out.name == 'sample-report_booklet.pdf'
    assert pages(out) == 2          # 2 pages padded to 4, two per side
    assert 'a4 booklet' in summary


def test_watermark(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_watermark',
                     {'path': str(samples['sample-report.pdf']), 'text': 'DRAFT-MCP',
                      'position': 'footer'}))
    assert out.name == 'sample-report-watermarked.pdf'
    assert 'DRAFT-MCP' in text_of(out)


def test_ocr(make_server, samples):
    """With Tesseract installed (CI) the PDF comes back searchable; without it
    (some sandboxes) the API's own "needs Tesseract" message is surfaced."""
    result = call(make_server(), 'docist_ocr', {'path': str(samples['sample-report.pdf'])})
    if shutil.which('tesseract') and shutil.which('gs'):
        out, _ = ok(result)
        assert out.name == 'sample-report_searchable.pdf'
        assert pages(out) == 2
    else:
        assert 'Tesseract' in error_text(result)


def test_remove_pages(make_server, samples):
    out, summary = ok(call(make_server(), 'docist_remove_pages',
                           {'path': str(samples['sample-report.pdf']), 'ranges': '2'}))
    assert out.name == 'sample-report_trimmed.pdf'
    assert pages(out) == 1
    assert 'Removed pages 2' in summary


def test_rotate_some_pages(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_rotate_pages',
                     {'path': str(samples['sample-report.pdf']), 'angle': 90,
                      'ranges': '1'}))
    assert out.name == 'sample-report_rotated.pdf'
    assert [page.rotation for page in PdfReader(str(out)).pages] == [90, 0]


def test_rotate_every_page_by_default(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_rotate_pages',
                     {'path': str(samples['sample-report.pdf']), 'angle': 180}))
    assert [page.rotation for page in PdfReader(str(out)).pages] == [180, 180]


def test_compress(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_compress',
                     {'path': str(samples['sample-report.pdf']), 'image_quality': 40}))
    assert out.name == 'sample-report_compressed.pdf'
    assert pages(out) == 2


def test_export_images(make_server, samples):
    out, summary = ok(call(make_server(), 'docist_export_images',
                           {'path': str(samples['sample-report.pdf']), 'fmt': 'jpg',
                            'dpi': 30}))
    assert out.name == 'sample-report_images.zip'
    with zipfile.ZipFile(out) as zf:
        names = sorted(zf.namelist())
        assert names == ['page_001.jpg', 'page_002.jpg']
        assert zf.read(names[0])[:3] == b'\xff\xd8\xff'
    assert '2 files' in summary


def test_n_up(make_server, samples):
    out, summary = ok(call(make_server(), 'docist_n_up',
                           {'path': str(samples['sample-report.pdf']), 'n': 2}))
    assert out.name == 'sample-report_2up.pdf'
    assert pages(out) == 1
    assert '2 pages on each letter sheet' in summary


def test_header_footer(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_header_footer',
                     {'path': str(samples['sample-report.pdf']),
                      'footer_center': 'Page {page} of {pages}', 'header_left': 'MCP-HEAD'}))
    assert out.name == 'sample-report-stamped.pdf'
    text = text_of(out)
    assert 'Page 1 of 2' in text and 'Page 2 of 2' in text and 'MCP-HEAD' in text


def test_header_footer_needs_text_before_uploading(make_server, samples):
    # The limited key would have answered 429: the refusal came first.
    message = error_text(call(make_server('limited'), 'docist_header_footer',
                              {'path': str(samples['sample-report.pdf'])}))
    assert 'at least one slot' in message


def test_bates_numbers(make_server, samples):
    out, _ = ok(call(make_server(), 'docist_bates_numbers',
                     {'path': str(samples['sample-report.pdf']), 'prefix': 'ACME',
                      'digits': 4, 'start': 7}))
    assert out.name == 'sample-report-bates.pdf'
    text = text_of(out)
    assert 'ACME0007' in text and 'ACME0008' in text


@pytest.mark.parametrize('tool,args', [
    ('docist_extract_pages', {'ranges': '1'}),
    ('docist_remove_pages', {'ranges': '1'}),
    ('docist_rotate_pages', {'angle': 90}),
    ('docist_split', {'mode': 'every_n', 'value': '1'}),
    ('docist_compress', {}),
    ('docist_ocr', {}),
    ('docist_booklet', {}),
    ('docist_n_up', {'n': 4}),
    ('docist_watermark', {'text': 'X'}),
    ('docist_header_footer', {'header_left': 'X'}),
    ('docist_bates_numbers', {}),
    ('docist_extract_text', {}),
    ('docist_export_images', {}),
])
def test_pdf_tools_refuse_other_types_locally(make_server, samples, tool, args):
    message = error_text(call(make_server(), tool,
                              {'path': str(samples['sample-note.md']), **args}))
    assert 'Unsupported file type' in message and '.pdf' in message


# -- the packet -----------------------------------------------------------------
def test_packet_with_cover_dividers_and_contents(make_server, samples, tmp_path):
    report, note, chart = (samples[n] for n in
                           ('sample-report.pdf', 'sample-note.md', 'sample-chart.png'))
    other = tmp_path / 'other'
    other.mkdir()
    twin = other / 'sample-report.pdf'      # same name, another folder
    shutil.copy(report, twin)
    result = call(make_server(), 'docist_packet', {
        'cover_title': 'Field Report', 'cover_subtitle': 'MCP test', 'contents': True,
        'sections': [
            {'title': 'Notes', 'divider': True,
             'items': [{'path': str(note), 'label': 'The note'}]},
            {'title': 'Evidence', 'divider': True, 'items': [
                {'path': str(report), 'pages': '2,1', 'rotate': 90},
                {'blank': True},
                {'path': str(chart)},
                {'path': str(twin), 'pages': '1'},
                {'path': str(report), 'pages': '2'},
            ]},
        ],
    })
    out, summary = ok(result)
    assert out.parent == note.parent
    assert out.name == 'Field_Report.pdf'
    # cover, contents, divider, note, divider, 2 report pages, blank, chart,
    # the twin's page, the report's page again
    assert pages(out) == 11
    assert 'Built a packet of 4 files' in summary and '11 pages' in summary
    reader = PdfReader(str(out))
    assert 'Field Report' in reader.pages[0].extract_text()
    contents = reader.pages[1].extract_text()
    for line in ('Notes', 'Evidence', 'The note', 'sample-report.pdf', 'sample-chart.png'):
        assert line in contents, line
    # The twin goes up as sample-report-2.pdf but reads as its own name.
    assert contents.count('sample-report.pdf') == 3 and 'sample-report-2' not in contents
    assert reader.pages[5].rotation == 90 and reader.pages[6].rotation == 90
    assert [o.title for o in reader.outline if not isinstance(o, list)] == ['Notes', 'Evidence']
    evidence = reader.outline[reader.outline.index(
        next(o for o in reader.outline if not isinstance(o, list) and o.title == 'Evidence')) + 1]
    assert [o.title for o in evidence if not isinstance(o, list)].count('sample-report.pdf') == 3


def test_packet_rotates_every_page_without_pages(make_server, samples):
    report = samples['sample-report.pdf']
    out, _ = ok(call(make_server(), 'docist_packet', {
        'sections': [{'items': [{'path': str(report), 'rotate': 180}]}],
        'page_numbers': False, 'output_name': 'turned'}))
    assert out.name == 'turned.pdf'
    reader = PdfReader(str(out))
    assert len(reader.pages) == pages(report)
    assert {page.rotation for page in reader.pages} == {180}


def test_packet_refusal_names_the_item(make_server, samples):
    message = error_text(call(make_server(), 'docist_packet', {
        'sections': [{'items': [{'blank': True},
                                {'path': str(samples['sample-report.pdf']), 'pages': '9'}]}]}))
    assert 'out_of_range' in message and 'section 1 item 2 (out_of_range)' in message


@pytest.mark.parametrize('item,needle', [
    ({'blank': True}, 'at least one file'),
    ({}, 'either a file'),
    ({'path': 'X', 'blank': True}, 'either a file'),
    ({'path': 'X', 'rotate': 45}, 'rotate must be one of'),
    ({'path': 'X', 'colour': 'red'}, 'unknown key(s): colour'),
    ({'path': '/no/such/file.pdf'}, 'File not found'),
])
def test_packet_refuses_before_uploading(make_server, samples, item, needle):
    item = {k: (str(samples['sample-report.pdf']) if v == 'X' else v) for k, v in item.items()}
    # The limited key would have answered 429: the refusal came first.
    message = error_text(call(make_server('limited'), 'docist_packet',
                              {'sections': [{'items': [item]}]}))
    assert needle in message


def test_packet_bad_page_syntax_is_the_servers_refusal(make_server, samples):
    message = error_text(call(make_server(), 'docist_packet', {
        'sections': [{'items': [{'path': str(samples['sample-report.pdf']),
                                 'pages': 'one'}]}]}))
    assert 'section 1 item 1 (invalid)' in message
