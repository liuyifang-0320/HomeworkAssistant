"""Resource and formula guards apply to OOXML parts before openpyxl loads them."""
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.etree import ElementTree as ET

import pytest
import openpyxl

from app import importer
from test_foundation import client, workbook

NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'


def parts_of(content):
    with ZipFile(BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def pack_parts(parts):
    stream = BytesIO()
    with ZipFile(stream, 'w', ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return stream.getvalue()


def preview(client, content):
    return client.post('/api/admin/course-tables/import/preview', data={'name': '隔离测试'},
                       files={'file': ('isolated.xlsx', content)})


@pytest.mark.parametrize('part', ['xl/sharedStrings.xml', 'xl/unusualStrings.xml'])
def test_shared_string_count_is_bounded_before_loading_any_part(client, monkeypatch, part):
    content = parts_of(workbook([['学号', '姓名'], ['0001', '测试甲']]))
    content[part] = (f'<sst xmlns="{NS}">' + '<si/>' * 3 + '</sst>').encode()
    monkeypatch.setattr(importer, 'MAX_SHARED_STRINGS', 2)
    called = []
    monkeypatch.setattr(importer.openpyxl, 'load_workbook', lambda *args, **kwargs: called.append(True))
    response = preview(client, pack_parts(content))
    assert response.status_code == 422 and '共享字符串' in response.json()['error']['message']
    assert called == []


def test_style_count_is_bounded_before_openpyxl_loading(client, monkeypatch):
    content = parts_of(workbook([['学号', '姓名'], ['0001', '测试甲']]))
    root = ET.fromstring(content['xl/styles.xml'])
    count = sum(element.tag.rsplit('}', 1)[-1] in {'xf', 'font', 'fill', 'border', 'numFmt', 'dxf'} for element in root.iter())
    styles = root.find(f'{{{NS}}}cellXfs')
    for _ in range(3):
        ET.SubElement(styles, f'{{{NS}}}xf', {'numFmtId': '0', 'fontId': '0', 'fillId': '0', 'borderId': '0', 'xfId': '0'})
    content['xl/styles.xml'] = ET.tostring(root)
    monkeypatch.setattr(importer, 'MAX_STYLE_RECORDS', count + 2)
    called = []
    monkeypatch.setattr(importer.openpyxl, 'load_workbook', lambda *args, **kwargs: called.append(True))
    response = preview(client, pack_parts(content))
    assert response.status_code == 422 and '样式记录' in response.json()['error']['message']
    assert called == []


def test_global_xml_element_guard_covers_nonworksheet_parts(client, monkeypatch):
    content = parts_of(workbook([['学号', '姓名'], ['0001', '测试甲']]))
    # Put an unrelated XML member first: the global bound must reject it before workbook loading.
    content = {'xl/objects/large.xml': b'<objects>' + b'<empty/>' * 25 + b'</objects>', **content}
    monkeypatch.setattr(importer, 'MAX_SCANNED_ELEMENTS', 20)
    called = []
    monkeypatch.setattr(importer.openpyxl, 'load_workbook', lambda *args, **kwargs: called.append(True))
    response = preview(client, pack_parts(content))
    assert response.status_code == 422 and 'XML 扫描量' in response.json()['error']['message']
    assert called == []


def test_global_format_row_guard_stops_sparse_blank_row_bombs(client, monkeypatch):
    content = parts_of(workbook([['学号', '姓名'], ['0001', '测试甲']]))
    sheet = ET.fromstring(content['xl/worksheets/sheet1.xml'])
    data = sheet.find(f'{{{NS}}}sheetData')
    for row in (500, 5000, 1048576):
        ET.SubElement(data, f'{{{NS}}}row', {'r': str(row)})
    content['xl/worksheets/sheet1.xml'] = ET.tostring(sheet)
    monkeypatch.setattr(importer, 'MAX_SCANNED_ROWS', 4)
    response = preview(client, pack_parts(content))
    assert response.status_code == 422 and '格式行扫描量' in response.json()['error']['message']


@pytest.mark.parametrize('extension', ['xml', 'bin'])
def test_relationship_path_alias_cannot_bypass_formula_rejection(client, extension):
    content = parts_of(workbook([['学号', '姓名'], ['=1+1', '测试甲']]))
    target = f'otherSheets/sheet1.{extension}'.encode()
    content['xl/' + target.decode()] = content.pop('xl/worksheets/sheet1.xml')
    for path in ['xl/_rels/workbook.xml.rels', '[Content_Types].xml']:
        content[path] = content[path].replace(b'worksheets/sheet1.xml', target)
    response = preview(client, pack_parts(content))
    assert response.status_code == 422 and '公式' in response.json()['error']['message']
    assert client.get('/api/admin/course-tables').json() == []


@pytest.mark.parametrize('prefix', [b'', b' \n\t' * 2000, b'\xef\xbb\xbf'])
def test_nonxml_extension_relationship_cannot_bypass_preload_cell_guard(client, monkeypatch, prefix):
    content = parts_of(workbook([['学号', '姓名'], ['0001', '测试甲']]))
    sheet = ET.fromstring(content.pop('xl/worksheets/sheet1.xml'))
    data = sheet.find(f'{{{NS}}}sheetData')
    row = ET.SubElement(data, f'{{{NS}}}row', {'r': '3'})
    for number in range(30):
        ET.SubElement(row, f'{{{NS}}}c', {'r': f'{openpyxl.utils.get_column_letter(number + 1)}3', 's': '0'})
    content['xl/otherSheets/sheet1.bin'] = prefix + ET.tostring(sheet)
    for path in ['xl/_rels/workbook.xml.rels', '[Content_Types].xml']:
        content[path] = content[path].replace(b'worksheets/sheet1.xml', b'otherSheets/sheet1.bin')
    monkeypatch.setattr(importer, 'MAX_SCANNED_CELLS', 20)
    called = []
    monkeypatch.setattr(importer.openpyxl, 'load_workbook', lambda *args, **kwargs: called.append(True))
    response = preview(client, pack_parts(content))
    assert response.status_code == 422 and '单元格扫描量' in response.json()['error']['message']
    assert called == []


def test_valid_student_count_excludes_all_ambiguous_duplicate_rows(client):
    response = preview(client, workbook([['学号', '姓名'], ['0001', '测试甲'], ['0001', '测试乙'], ['0002', '测试丙']]))
    value = response.json()
    assert value['student_count'] == 1 and not value['can_confirm']
    assert {error['row'] for error in value['anomalies'] if error['code'] == 'duplicate_student_no'} == {2, 3}
