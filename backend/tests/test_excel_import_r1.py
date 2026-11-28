"""Excel Import R1: synthetic isolated workbooks protect the Leader's contracts.

No real roster, user workbook, running database, or local production token is used.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import openpyxl
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import PatternFill
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app import importer
from app.storage import FileSystemStorage
from test_foundation import TOKEN, HEADERS, client, upload, workbook
from test_stage03b import current_key, new_payload, xls_workbook
from test_stage03c import create_project, submit, submission_rows, storage_state


PREVIEW = '/api/admin/course-tables/import/preview'
CONFIRM = '/api/admin/course-tables/import/confirm'


def save_book(book):
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


def sample_workbook(*, header_row=2, styled_extent=False, extra_sheet=False):
    """A synthetic counterpart of the title/header/history shape, without names."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = '测试名单'
    for row in range(1, header_row):
        sheet.cell(row, 1, f'说明文字 {row}')
    if header_row > 1:
        sheet.merge_cells('A1:T1')
    for column, value in enumerate(['学号', '姓名', '班级', '第一章', '第二章'], 1):
        sheet.cell(header_row, column, value)
    for row, values in enumerate([
        ['0001', '测试甲', '测试班', '√', '✓'],
        ['0002', '测试乙', '测试班', None, '√'],
        ['0003', '测试丙', '测试班', '✓', None],
    ], header_row + 1):
        for column, value in enumerate(values, 1):
            sheet.cell(row, column, value)
    if styled_extent:
        sheet.cell(header_row + 5, 16384).fill = PatternFill('solid', fgColor='EFEFEF')
        sheet.cell(1048576, 1).fill = PatternFill('solid', fgColor='EFEFEF')
    if extra_sheet:
        notes = book.create_sheet('课程说明')
        notes['A1'] = '这是说明表，不是名单'
    return save_book(book)


def preview(client, content, *, filename='隔离测试.xlsx', selection=None, name='隔离课程'):
    data = {'name': name}
    if selection is not None:
        data['selection'] = json.dumps(selection, ensure_ascii=False)
    return client.post(PREVIEW, data=data, files={'file': (filename, content)})


def confirm(client, content, selection, *, request_id=None, filename='隔离测试.xlsx', name='隔离课程'):
    return client.post(CONFIRM, data={
        'name': name, 'selection': json.dumps(selection, ensure_ascii=False),
        'request_id': request_id or uuid4().hex,
    }, files={'file': (filename, content)})


def selected(preview_json, *, kinds=None, acknowledge=False):
    result = deepcopy(preview_json['selection'])
    assert result is not None, preview_json
    result['columns'] = [{'column': column['column'], 'kind':
                         (kinds or {}).get(column['name'], column['kind'])}
                         for column in preview_json['columns']]
    if acknowledge:
        result['acknowledge_warnings'] = True
    return result


def imported_sample(client, *, content=None):
    content = content or sample_workbook()
    response = preview(client, content)
    assert response.status_code == 200, response.text
    selection = selected(response.json(), kinds={'第一章': 'legacy_assignment', '第二章': 'legacy_assignment'})
    response = confirm(client, content, selection)
    assert response.status_code == 201, response.text
    return response.json()


def whole_state(client):
    with client.app.state.db.connect() as conn:
        tables = ['course_tables', 'students', 'projects', 'drafts',
                  'project_roster_snapshot', 'submissions', 'project_exports']
        rows = {table: [dict(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                for table in tables}
    return rows, storage_state(client)


def current_book(client, table_id):
    return openpyxl.load_workbook(BytesIO(client.app.state.storage.read(current_key(client, table_id))))


def mutate_current_book(client, table_id, edit):
    key = current_key(client, table_id)
    book = current_book(client, table_id)
    edit(book['测试名单'])
    content = save_book(book)
    client.app.state.storage.path(key).write_bytes(content)
    # 受控 fixture 同步登记新字节，继续验证 Excel 行定位；未登记改动另由完整性测试拒绝。
    with client.app.state.db.connect() as conn:
        conn.execute('UPDATE file_objects SET size_bytes=?,sha256=? WHERE storage_key=?',
                     (len(content), sha256(content).hexdigest(), key))


def sample_submission(client, project, **changes):
    changes.setdefault('fields', {'学号': '0001', '姓名': '测试甲', '日期': '20261003'})
    return submit(client, project, **changes)


def test_preview_is_read_only_and_cancel_has_no_saved_course_or_file(client):
    original = sample_workbook(styled_extent=True)
    before = whole_state(client)
    result = preview(client, original)
    assert result.status_code == 200, result.text
    assert result.json()['source_sha256'] == sha256(original).hexdigest()
    assert result.json()['selection']['header_row'] == 2
    assert result.json()['student_count'] == 3
    assert whole_state(client) == before
    # Closing the preview has no server-side operation or saved partial course.
    assert client.get('/api/admin/course-tables').json() == []
    assert whole_state(client) == before


@pytest.mark.parametrize('notes', range(6))
def test_standard_header_and_one_to_five_note_rows_have_exact_row_candidates(client, notes):
    result = preview(client, sample_workbook(header_row=notes + 1))
    assert result.status_code == 200, result.text
    value = result.json()
    assert value['selection']['header_row'] == notes + 1
    assert value['selection']['sheet'] == '测试名单'
    assert value['student_count'] == 3
    assert value['anomalies'] == []
    assert [row['row'] for row in value['sample_students']] == [notes + 2, notes + 3, notes + 4]


def test_multiple_roster_sheets_require_explicit_choice_and_never_save_preview(client):
    book = openpyxl.Workbook()
    for sheet in [book.active, book.create_sheet('第二份名单')]:
        sheet.append(['学号', '姓名'])
        sheet.append(['0001', '测试甲'])
    content = save_book(book)
    result = preview(client, content)
    assert result.status_code == 200
    value = result.json()
    assert sum(bool(sheet['header_candidates']) for sheet in value['sheets']) == 2
    assert value['can_confirm'] is False
    selection = {'sheet': '第二份名单', 'header_row': 1, 'student_no_column': 1, 'name_column': 2,
                 'columns': [{'column': 1, 'kind': 'identity'}, {'column': 2, 'kind': 'identity'}]}
    chosen = preview(client, content, selection=selection)
    assert chosen.status_code == 200 and chosen.json()['student_count'] == 1
    saved = confirm(client, content, selection)
    assert saved.status_code == 201, saved.text
    assert saved.json()['active_sheet'] == '第二份名单'


def test_multiple_header_candidates_do_not_silently_select_first(client):
    content = workbook([['学号', '姓名'], ['0001', '测试甲'], ['学号', '姓名'], ['0002', '测试乙']])
    result = preview(client, content)
    assert result.status_code == 200
    value = result.json()
    assert len(value['sheets'][0]['header_candidates']) == 2
    assert value['can_confirm'] is False
    selection = {'sheet': 'Sheet', 'header_row': 3, 'student_no_column': 1, 'name_column': 2,
                 'columns': [{'column': 1, 'kind': 'identity'}, {'column': 2, 'kind': 'identity'}]}
    chosen = preview(client, content, selection=selection)
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()['student_count'] == 1
    assert chosen.json()['sample_students'][0]['student_no'] == '0002'


def test_nonstandard_identity_names_support_manual_mapping(client):
    content = workbook([['学生编号', '学生全名', '专业'], ['0007', '测试甲', '测试专业']])
    initial = preview(client, content)
    assert initial.status_code == 200 and initial.json()['can_confirm'] is False
    selection = {'sheet': 'Sheet', 'header_row': 1, 'student_no_column': 1, 'name_column': 2,
                 'columns': [{'column': 1, 'kind': 'identity'}, {'column': 2, 'kind': 'identity'},
                             {'column': 3, 'kind': 'linked_field'}]}
    shown = preview(client, content, selection=selection)
    assert shown.status_code == 200, shown.text
    assert shown.json()['sample_students'][0]['student_no'] == '0007'
    saved = confirm(client, content, selection)
    assert saved.status_code == 201, saved.text
    assert saved.json()['students'][0]['extra_fields'] == {'专业': '测试专业'}
    assert {field['key'] for field in saved.json()['fields']} >= {'no', 'name'}
    project = create_project(client, table=saved.json(), assignment='本次测试',
                             naming_tokens=['姓名', '-', '专业'])
    submitted = submit(client, project, fields={'学号': '0007', '姓名': '测试甲', '日期': '20261003'})
    assert submitted.status_code == 201, submitted.text
    book = openpyxl.load_workbook(BytesIO(client.get('/api/admin/course-tables/' + saved.json()['id'] + '/workbook').content))
    try:
        assert [cell.value for cell in book['Sheet'][1]] == ['学生编号', '学生全名', '专业', '本次测试']
        assert book['Sheet']['D2'].value == '✓'
    finally:
        book.close()


def test_automatic_header_search_is_bounded_but_manual_row_after_bound_is_allowed(client):
    content = sample_workbook(header_row=51)
    result = preview(client, content)
    assert result.status_code == 200, result.text
    assert result.json()['can_confirm'] is False
    assert result.json()['sheets'][0]['header_candidates'] == []
    selection = {'sheet': '测试名单', 'header_row': 51, 'student_no_column': 1, 'name_column': 2,
                 'columns': [{'column': 1, 'kind': 'identity'}, {'column': 2, 'kind': 'identity'},
                             {'column': 3, 'kind': 'linked_field'},
                             {'column': 4, 'kind': 'legacy_assignment'}, {'column': 5, 'kind': 'legacy_assignment'}]}
    chosen = preview(client, content, selection=selection)
    assert chosen.status_code == 200 and chosen.json()['student_count'] == 3
    assert confirm(client, content, selection).status_code == 201


@pytest.mark.parametrize('rows,invalid_row', [
    ([['学号', '姓名'], ['0001', '测试甲'], ['0001', '测试乙']], 3),
    ([['学号', '姓名'], ['0001', None]], 2),
    ([['学号', '姓名', None], ['0001', '测试甲', '无表头数据']], 1),
    ([['学号', '姓名', '班级', '班级'], ['0001', '测试甲', '测试班', '测试班']], 1),
], ids=['duplicate-number', 'empty-name', 'data-without-header', 'duplicate-header'])
def test_invalid_rows_are_visible_and_confirmation_cannot_write_partial_roster(client, rows, invalid_row):
    content = workbook(rows)
    before = whole_state(client)
    result = preview(client, content)
    assert result.status_code == 200, result.text
    value = result.json()
    assert value['can_confirm'] is False
    assert value['anomalies']
    assert any(item['row'] == invalid_row for item in value['anomalies'])
    if value['selection'] is not None:
        rejected = confirm(client, content, selected(value))
        assert rejected.status_code == 422, rejected.text
    assert whole_state(client) == before


def test_text_number_keeps_leading_zeroes_through_identity_and_excel_mark(client):
    table = imported_sample(client)
    assert [student['student_no'] for student in table['students']] == ['0001', '0002', '0003']
    project = create_project(client, table=table, assignment='本次测试')
    before = whole_state(client)
    wrong = sample_submission(client, project, fields={'学号': '1', '姓名': '测试甲', '日期': '20261003'})
    assert wrong.status_code == 422
    assert whole_state(client) == before
    assert sample_submission(client, project).status_code == 201
    book = current_book(client, table['id'])
    try:
        assert book['测试名单']['A3'].value == '0001'
        assert book['测试名单']['F3'].value == '✓'
    finally:
        book.close()


@pytest.mark.parametrize('value,number_format', [(1234567890123456, 'General'), (123456789, '0.00E+00'),
                                                 (123.5, 'General')])
def test_numeric_identity_precision_and_scientific_format_risks_do_not_silently_confirm(client, value, number_format):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(['学号', '姓名'])
    sheet.append([value, '测试甲'])
    sheet['A2'].number_format = number_format
    content = save_book(book)
    result = preview(client, content)
    assert result.status_code == 200, result.text
    shown = result.json()
    assert shown['anomalies'] or shown['warnings'], shown
    assert confirm(client, content, selected(shown)).status_code == 422
    assert client.get('/api/admin/course-tables').json() == []


def test_real_hundred_columns_and_five_thousand_students_remain_supported(client):
    rows = [['学号', '姓名'] + [f'字段{column}' for column in range(3, 101)]]
    rows += [[f'{row:06}', f'测试学生{row}'] for row in range(1, 5001)]
    result = preview(client, workbook(rows))
    assert result.status_code == 200, result.text
    assert result.json()['student_count'] == 5000
    assert len(result.json()['columns']) == 100
    assert result.json()['anomalies'] == []


@pytest.mark.parametrize('rows', [
    [['学号', '姓名'] + [f'字段{column}' for column in range(3, 102)], ['0001', '测试甲']],
    [['学号', '姓名']] + [[f'{row:06}', '测试学生'] for row in range(1, 5002)],
], ids=['101-real-columns', '5001-real-students'])
def test_actual_data_limits_reject_without_partial_storage(client, rows):
    before = whole_state(client)
    result = preview(client, workbook(rows))
    assert result.status_code == 422, result.text
    assert whole_state(client) == before


@pytest.mark.parametrize('formula_sheet', ['名单', '说明'])
def test_formula_cells_on_selected_or_unselected_sheet_are_rejected(client, formula_sheet):
    book = openpyxl.Workbook()
    book.active.title = '名单'
    book.active.append(['学号', '姓名'])
    book.active.append(['0001', '测试甲'])
    book.create_sheet('说明')['A1'] = '只读说明'
    book[formula_sheet]['A2'] = '=1+1'
    result = preview(client, save_book(book))
    assert result.status_code == 422 and '公式' in result.json()['error']['message']
    assert client.get('/api/admin/course-tables').json() == []


def test_parser_elapsed_time_limit_rejects_before_any_saved_data(client, monkeypatch):
    # Replace only the parser's clock, without slowing down the machine or HTTP runtime.
    clock = iter([0.0, 16.0])
    monkeypatch.setattr(importer, 'time', SimpleNamespace(monotonic=lambda: next(clock, 16.0)))
    before = whole_state(client)
    response = preview(client, workbook([['学号', '姓名'], ['0001', '测试甲']]))
    assert response.status_code == 422 and '15 秒' in response.json()['error']['message']
    assert whole_state(client) == before


def rewritten_zip(content, entries):
    output = BytesIO()
    with ZipFile(BytesIO(content)) as source, ZipFile(output, 'w', ZIP_DEFLATED) as target:
        for info in source.infolist():
            if info.filename not in entries:
                target.writestr(info.filename, source.read(info.filename))
        for name, value in entries.items():
            target.writestr(name, value)
    return output.getvalue()


@pytest.mark.parametrize('kind', ['zip-entry-count', 'uncompressed-size', 'xml-cell-count'])
def test_ignore_style_extent_does_not_remove_archive_and_xml_resource_limits(client, kind):
    original = workbook([['学号', '姓名'], ['0001', '测试甲']])
    if kind == 'zip-entry-count':
        content = rewritten_zip(original, {f'oversized/{index}.txt': b'x' for index in range(2001)})
    elif kind == 'uncompressed-size':
        content = rewritten_zip(original, {'oversized.txt': b'x' * (50 * 1024 * 1024)})
    else:
        cells = '<c r="A1"/>' * 250001
        xml = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
               '<sheetData><row r="1">' + cells + '</row></sheetData></worksheet>')
        content = rewritten_zip(original, {'xl/worksheets/sheet1.xml': xml.encode()})
    assert len(content) <= 5 * 1024 * 1024
    before = whole_state(client)
    response = preview(client, content)
    assert response.status_code == 422, response.text
    assert whole_state(client) == before


def test_chart_loss_risk_is_disclosed_and_requires_explicit_warning_acknowledgement(client):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(['学号', '姓名', '分组'])
    sheet.append(['0001', '测试甲', 1])
    chart = BarChart()
    chart.add_data(Reference(sheet, min_col=3, min_row=1, max_row=2), titles_from_data=True)
    sheet.add_chart(chart, 'F2')
    content = save_book(book)
    shown = preview(client, content)
    assert shown.status_code == 200, shown.text
    assert shown.json()['warnings']
    selection = selected(shown.json())
    assert confirm(client, content, selection).status_code == 422
    selection['acknowledge_warnings'] = True
    assert confirm(client, content, selection).status_code == 201
    # A legacy API caller cannot skip the same warning just by avoiding preview.
    before = whole_state(client)
    old_route = upload(client, content)
    assert old_route.status_code == 422 and whole_state(client) == before


def test_confirm_retry_returns_one_course_and_changed_retry_conflicts(client):
    content = sample_workbook()
    shown = preview(client, content).json()
    selection = selected(shown)
    request_id = uuid4().hex
    first = confirm(client, content, selection, request_id=request_id)
    assert first.status_code == 201, first.text
    before = whole_state(client)
    retry = confirm(client, content, selection, request_id=request_id)
    assert retry.status_code == 200 and retry.json() == first.json()
    assert whole_state(client) == before
    changed = confirm(client, content, selection, request_id=request_id, name='已更改课程')
    assert changed.status_code == 409
    assert whole_state(client) == before


def test_concurrent_confirmation_creates_only_one_course_and_managed_copy(client):
    content = sample_workbook()
    selection = selected(preview(client, content).json())
    request_id = uuid4().hex
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: confirm(client, content, selection, request_id=request_id), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 201]
    assert responses[0].json() == responses[1].json()
    assert len(client.get('/api/admin/course-tables').json()) == 1
    assert len(storage_state(client)) == 2


def test_confirmation_db_failure_cleans_source_managed_copy_and_can_retry(client):
    content = sample_workbook()
    selection = selected(preview(client, content).json())
    request_id = uuid4().hex
    before = whole_state(client)
    with client.app.state.db.connect() as conn:
        conn.execute("CREATE TRIGGER reject_r1_student BEFORE INSERT ON students BEGIN SELECT RAISE(ABORT, 'R1 failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='R1 failure'):
        confirm(client, content, selection, request_id=request_id)
    assert whole_state(client) == before
    with client.app.state.db.connect() as conn:
        conn.execute('DROP TRIGGER reject_r1_student')
    assert confirm(client, content, selection, request_id=request_id).status_code == 201


@pytest.mark.parametrize('failure_position', [1, 2], ids=['source-write', 'managed-excel-write'])
def test_confirmation_partial_storage_failure_cleans_every_new_object_and_can_retry(client, failure_position):
    content = sample_workbook()
    selection = selected(preview(client, content).json())
    request_id = uuid4().hex
    before = whole_state(client)
    original_storage = client.app.state.storage

    class PartialFailure(FileSystemStorage):
        calls = 0

        def put(self, key, content):
            self.calls += 1
            if self.calls == failure_position:
                super().put(key, content[:20])
                raise OSError('R1 disk failure')
            return super().put(key, content)

    client.app.state.storage = PartialFailure(original_storage.root)
    try:
        with pytest.raises(OSError, match='R1 disk failure'):
            confirm(client, content, selection, request_id=request_id)
    finally:
        client.app.state.storage = original_storage
    assert whole_state(client) == before
    assert confirm(client, content, selection, request_id=request_id).status_code == 201


def test_title_merge_original_marks_and_source_survive_draft_creation_and_submission(client):
    content = sample_workbook(styled_extent=True)
    table = imported_sample(client, content=content)
    with client.app.state.db.connect() as conn:
        source_key = conn.execute('SELECT source_storage_key FROM course_tables WHERE id=?', (table['id'],)).fetchone()[0]
        assert conn.execute('SELECT count(*) FROM submissions').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM projects').fetchone()[0] == 0
    assert source_key != current_key(client, table['id'])
    assert client.app.state.storage.read(source_key) == content
    key = current_key(client, table['id'])
    original_managed = client.app.state.storage.read(key)
    payload = new_payload(client, table, assignment='本次测试')
    client.put('/api/admin/projects/drafts/' + payload['draft_id'], json={'payload': {'step': 4}})
    assert current_key(client, table['id']) == key
    assert client.app.state.storage.read(key) == original_managed
    project_response = client.post('/api/admin/projects', json=payload)
    assert project_response.status_code == 201, project_response.text
    project = project_response.json()
    assert sample_submission(client, project).status_code == 201
    book = current_book(client, table['id'])
    try:
        sheet = book['测试名单']
        assert str(sheet.merged_cells) == 'A1:T1'
        assert sheet['A1'].value == '说明文字 1'
        assert [sheet.cell(2, column).value for column in range(1, 7)] == [
            '学号', '姓名', '班级', '第一章', '第二章', '本次测试']
        assert [[sheet.cell(row, column).value for column in (4, 5)] for row in range(3, 6)] == [
            ['√', '✓'], [None, '√'], ['✓', None]]
        assert [sheet.cell(row, 6).value for row in range(3, 6)] == ['✓', None, None]
    finally:
        book.close()
    assert sha256(client.app.state.storage.read(source_key)).hexdigest() == sha256(content).hexdigest()


@pytest.mark.parametrize('assignment', ['第一章', '第二章', ' 第一章 '])
def test_history_assignment_name_conflict_does_not_create_project_or_change_excel(client, assignment):
    table = imported_sample(client)
    payload = new_payload(client, table, assignment=assignment)
    before = whole_state(client)
    rejected = client.post('/api/admin/projects', json=payload)
    assert rejected.status_code == 409, rejected.text
    assert whole_state(client) == before


def test_linked_token_uses_roster_snapshot_and_only_custom_field_requires_student_input(client):
    table = imported_sample(client)
    assert {field['name'] for field in table['fields']} == {'学号', '姓名', '班级'}
    project = create_project(client, table=table, assignment='本次测试', naming_tokens=['姓名', '-', '班级', '-', '日期'])
    assert {field['name'] for field in project['schema_snapshot']} == {'学号', '姓名', '班级'}
    public = client.get('/api/public/projects/' + project['public_token'], headers={'Authorization': ''}).json()
    assert public['submission_fields'] == ['学号', '姓名']
    assert {field['name'] for field in public['schema_snapshot']} == {'学号', '姓名'}
    with client.app.state.db.connect() as conn:
        conn.execute("UPDATE students SET extra_fields_json='{}' WHERE course_table_id=?", (table['id'],))
    before = whole_state(client)
    missing_custom = sample_submission(client, project, fields={'学号': '0001', '姓名': '测试甲'})
    assert missing_custom.status_code == 422 and whole_state(client) == before
    response = sample_submission(client, project)
    assert response.status_code == 201, response.text
    saved = submission_rows(client, project)[0]
    assert saved['normalized_filename'] == '测试甲-测试班-20261003.py'
    metadata = json.loads(saved['metadata_json'])
    assert metadata.get('班级', '测试班') == '测试班'
    assert all(name not in response.text for name in ['第一章', '第二章', 'normalized_filename', '测试班'])


def test_history_columns_cannot_become_student_input_or_naming_token(client):
    table = imported_sample(client)
    for changes in [{'submission_fields': ['学号', '姓名', '第一章']}, {'naming_tokens': ['第一章']}]:
        payload = new_payload(client, table, assignment='本次测试')
        payload.update(changes)
        before = whole_state(client)
        response = client.post('/api/admin/projects', json=payload)
        assert response.status_code == 422, response.text
        assert whole_state(client) == before


def test_older_client_cannot_override_linked_snapshot_value_in_filename(client):
    table = imported_sample(client)
    project = create_project(client, table=table, assignment='本次测试',
                             submission_fields=['学号', '姓名', '班级'],
                             naming_tokens=['姓名', '-', '班级'])
    public = client.get('/api/public/projects/' + project['public_token'], headers={'Authorization': ''}).json()
    assert public['submission_fields'] == ['学号', '姓名']
    response = sample_submission(client, project, fields={
        '学号': '0001', '姓名': '测试甲', '日期': '20261003', '班级': '学生伪造的班级'})
    assert response.status_code == 201, response.text
    assert submission_rows(client, project)[0]['normalized_filename'] == '测试甲-测试班.py'


def test_restart_keeps_selected_sheet_header_identity_columns_and_row_locator(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as first:
        table = imported_sample(first, content=sample_workbook(header_row=6, extra_sheet=True))
        project = create_project(first, table=table, assignment='本次测试')
        before = first.get('/api/admin/course-tables/' + table['id']).json()
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as restarted:
        assert restarted.get('/api/admin/course-tables/' + table['id']).json() == before
        result = sample_submission(restarted, project)
        assert result.status_code == 201, result.text
        book = current_book(restarted, table['id'])
        try:
            assert book['测试名单']['F6'].value == '本次测试'
            assert book['测试名单']['F7'].value == '✓'
            assert book['课程说明']['A1'].value == '这是说明表，不是名单'
        finally:
            book.close()


def test_moved_student_row_relocates_by_unique_joint_identity_not_old_row_number(client):
    table = imported_sample(client)
    project = create_project(client, table=table, assignment='本次测试')

    def swap(sheet):
        first = [sheet.cell(3, column).value for column in range(1, 7)]
        second = [sheet.cell(4, column).value for column in range(1, 7)]
        for column, value in enumerate(second, 1):
            sheet.cell(3, column).value = value
        for column, value in enumerate(first, 1):
            sheet.cell(4, column).value = value

    mutate_current_book(client, table['id'], swap)
    result = sample_submission(client, project)
    assert result.status_code == 201, result.text
    book = current_book(client, table['id'])
    try:
        assert book['测试名单']['A3'].value == '0002'
        assert book['测试名单']['F3'].value is None
        assert book['测试名单']['A4'].value == '0001'
        assert book['测试名单']['F4'].value == '✓'
    finally:
        book.close()


@pytest.mark.parametrize('kind', ['missing-identity', 'ambiguous-identity', 'duplicate-at-original-row'])
def test_missing_or_ambiguous_identity_after_manual_row_edit_rolls_back_everything(client, kind):
    table = imported_sample(client)
    project = create_project(client, table=table, assignment='本次测试')

    def change(sheet):
        if kind == 'missing-identity':
            sheet['B3'] = '被改名'
        elif kind == 'ambiguous-identity':
            sheet['A3'], sheet['B3'] = '0002', '测试乙'
            for row in (4, 5):
                sheet.cell(row, 1, '0001')
                sheet.cell(row, 2, '测试甲')
        else:
            # Even when the saved locator still matches, a second match is unsafe.
            sheet.cell(4, 1, '0001')
            sheet.cell(4, 2, '测试甲')

    mutate_current_book(client, table['id'], change)
    before = whole_state(client)
    response = sample_submission(client, project)
    assert response.status_code == 409, response.text
    assert whole_state(client) == before


def test_legacy_xls_keeps_original_and_existing_first_row_create_submit_flow(client):
    content = xls_workbook()
    result = upload(client, content, '旧格式隔离测试.xls')
    assert result.status_code == 201, result.text
    table = result.json()
    assert table['students'][0]['student_no'] == '0007'
    with client.app.state.db.connect() as conn:
        source_key = conn.execute('SELECT source_storage_key FROM course_tables WHERE id=?', (table['id'],)).fetchone()[0]
    project = create_project(client, table=table, assignment='本次测试')
    response = submit(client, project, fields={'学号': '0007', '姓名': '张三', '日期': '20261003'})
    assert response.status_code == 201, response.text
    book = current_book(client, table['id'])
    try:
        assert book['名单']['D1'].value == '本次测试'
        assert book['名单']['D2'].value == '✓'
        assert book['说明']['A2'].data_type == 's'
    finally:
        book.close()
    assert client.app.state.storage.read(source_key) == content


def test_legacy_xls_preview_conversion_notice_requires_confirmation(client):
    content = xls_workbook()
    shown = preview(client, content, filename='旧格式.xls')
    assert shown.status_code == 200, shown.text
    assert any(warning['code'] == 'xls_conversion' for warning in shown.json()['warnings'])
    selection = selected(shown.json())
    assert confirm(client, content, selection, filename='旧格式.xls').status_code == 422
    selection['acknowledge_warnings'] = True
    assert confirm(client, content, selection, filename='旧格式.xls').status_code == 201


def test_numeric_zero_format_and_nonadjacent_identity_columns_use_exact_saved_mapping(client):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = '测试名单'
    sheet.append(['课程说明'])
    sheet.append(['学生全名', '小组', '第一章', '学生编号'])
    sheet.append(['测试甲', '测试组', '√', 7])
    sheet['D3'].number_format = '0000'
    content = save_book(book)
    selection = {'sheet': '测试名单', 'header_row': 2, 'student_no_column': 4, 'name_column': 1,
                 'columns': [{'column': 1, 'kind': 'identity'}, {'column': 2, 'kind': 'linked_field'},
                             {'column': 3, 'kind': 'legacy_assignment'}, {'column': 4, 'kind': 'identity'}]}
    shown = preview(client, content, selection=selection)
    assert shown.status_code == 200 and shown.json()['sample_students'][0]['student_no'] == '0007'
    table_response = confirm(client, content, selection)
    assert table_response.status_code == 201, table_response.text
    table = table_response.json()
    assert table['excel_locator']['student_no_column'] == 4
    assert table['excel_locator']['name_column'] == 1
    project = create_project(client, table=table, assignment='本次测试', naming_tokens=['小组', '-', '学号'])
    response = submit(client, project, fields={'学号': '0007', '姓名': '测试甲', '日期': '20261003'})
    assert response.status_code == 201, response.text
    assert submission_rows(client, project)[0]['normalized_filename'] == '测试组-0007.py'
    result = current_book(client, table['id'])
    try:
        assert result['测试名单']['D3'].value == 7
        assert result['测试名单']['D3'].number_format == '0000'
        assert result['测试名单']['E2'].value == '本次测试'
        assert result['测试名单']['E3'].value == '✓'
        assert result['测试名单']['C3'].value == '√'
    finally:
        result.close()


def test_preview_and_confirmation_are_private_and_validated_before_any_save(client):
    content = sample_workbook()
    selection = selected(preview(client, content).json())
    for path, data in [(PREVIEW, {'name': '课程'}), (CONFIRM, {'name': '课程',
        'selection': json.dumps(selection), 'request_id': uuid4().hex})]:
        result = client.post(path, headers={'Authorization': ''}, data=data, files={'file': ('x.xlsx', content)})
        assert result.status_code == 401
    before = whole_state(client)
    for invalid in [{**selection, 'sheet': '../absent'}, {**selection, 'header_row': 0},
                    {**selection, 'student_no_column': selection['name_column']},
                    {**selection, 'columns': selection['columns'][:-1]}]:
        result = confirm(client, content, invalid)
        assert result.status_code == 422, result.text
        assert whole_state(client) == before
