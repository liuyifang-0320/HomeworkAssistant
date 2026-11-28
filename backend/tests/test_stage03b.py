from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import sqlite3
from uuid import uuid4

import openpyxl
import pytest
import xlwt
from fastapi.testclient import TestClient

from app.db import SCHEMA
from app.main import create_app
from app.storage import FileSystemStorage
from test_foundation import TOKEN, HEADERS, client, upload, workbook


def new_payload(client, table=None, assignment='第二周'):
    table = table or upload(client).json()
    draft = client.post('/api/admin/projects/drafts').json()
    return {'draft_id': draft['id'], 'name': '第二周 · 数据结构作业', 'course_table_id': table['id'],
            'assignment_column_name': assignment, 'note': '提交 Python 源文件。\n请写出思路。',
            'deadline': '2026-12-20T23:59:00+08:00', 'allow_resubmit': False,
            'allowed_extensions': ['py', 'pdf'], 'naming_tokens': ['学号', '_', '姓名', '日期'],
            'export_path': '下载文件夹', 'submission_fields': ['学号', '姓名'],
            'custom_fields': [{'id': 'date-field', 'name': '日期'}]}


def current_key(client, table_id):
    with client.app.state.db.connect() as conn:
        return conn.execute('SELECT storage_key FROM course_tables WHERE id=?', (table_id,)).fetchone()[0]


def workbook_rows(content):
    book = openpyxl.load_workbook(BytesIO(content))
    try:
        return [list(row) for row in book.active.values]
    finally:
        book.close()


def test_actual_ordered_schema_keeps_empty_additional_columns(client):
    table = upload(client, workbook([['姓名', '学号', '空白附加列'], ['张三', '0001', None]])).json()
    assert table['fields'] == [{'name': '姓名', 'key': 'name'}, {'name': '学号', 'key': 'no'}, {'name': '空白附加列', 'key': '空白附加列'}]
    assert table['students'][0]['extra_fields'] == {'空白附加列': ''}
    assert table['assignment_columns'] == []
    assert client.get('/api/admin/course-tables').json() == [table]


def test_two_column_schema_does_not_invent_class_name(client):
    table = upload(client, workbook([['学号', '姓名'], ['0001', '张三']])).json()
    assert [field['name'] for field in table['fields']] == ['学号', '姓名']
    assert table['students'][0]['extra_fields'] == {}


def test_draft_roundtrip_and_delete_never_change_excel(client):
    table = upload(client).json()
    key = current_key(client, table['id'])
    original = client.app.state.storage.read(key)
    assert client.get('/api/admin/projects/drafts/current').json() is None
    partial = {'name': '', 'courseId': table['id'], 'assignment': '第二周', 'step': 3,
               'tokens': ['尚未配置'], 'customFields': [{'id': '自由', 'name': ''}]}
    draft = client.post('/api/admin/projects/drafts', json={'payload': partial}).json()
    assert draft['payload'] == partial
    partial['step'] = 5
    assert client.put('/api/admin/projects/drafts/' + draft['id'], json={'payload': partial}).json()['payload'] == partial
    assert client.get('/api/admin/projects/drafts/current').json()['payload'] == partial
    assert client.get('/api/admin/projects').json() == []
    assert client.app.state.storage.read(key) == original
    assert client.delete('/api/admin/projects/drafts/' + draft['id']).status_code == 204
    assert client.get('/api/admin/projects/drafts/current').json() is None
    assert current_key(client, table['id']) == key
    assert client.app.state.storage.read(key) == original


def test_concurrent_draft_clients_conflict_without_overwriting_winner(client):
    table = upload(client).json()
    key = current_key(client, table['id'])
    content = client.app.state.storage.read(key)
    draft = client.post('/api/admin/projects/drafts', json={'payload': {'step': 1}}).json()
    url = '/api/admin/projects/drafts/' + draft['id']
    second_client = TestClient(client.app, headers=HEADERS)
    try:
        assert second_client.get(url).json()['updated_at'] == draft['updated_at']
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(browser.put, url, json={
                'payload': {'name': name}, 'expected_updated_at': draft['updated_at']
            }) for browser, name in [(client, '窗口一'), (second_client, '窗口二')]]
            responses = [future.result() for future in futures]
        assert sorted(response.status_code for response in responses) == [200, 409]
        saved = next(response.json() for response in responses if response.status_code == 200)
        conflict = next(response.json() for response in responses if response.status_code == 409)
        assert '其他窗口' in conflict['error']['message']
        assert saved['updated_at'] != draft['updated_at']
        assert client.get(url).json() == saved
        assert second_client.put(url, json={'payload': {'name': '过期重试'},
                                          'expected_updated_at': draft['updated_at']}).status_code == 409
        assert client.get(url).json() == saved
        next_saved = client.put(url, json={'payload': {'name': '下一次保存'},
                                          'expected_updated_at': saved['updated_at']})
        assert next_saved.status_code == 200
        assert next_saved.json()['payload'] == {'name': '下一次保存'}
        assert client.get('/api/admin/projects/drafts/current').json() == next_saved.json()
    finally:
        second_client.close()
    assert current_key(client, table['id']) == key
    assert client.app.state.storage.read(key) == content


def test_final_create_persists_configuration_snapshot_and_one_blank_column(client):
    table = upload(client).json()
    key = current_key(client, table['id'])
    original = client.app.state.storage.read(key)
    payload = new_payload(client, table)
    response = client.post('/api/admin/projects', json=payload)
    assert response.status_code == 201, response.text
    project = response.json()
    assert project['id'] == payload['draft_id']
    assert project['status'] == 'active'
    for field in ['name', 'note', 'deadline', 'allow_resubmit', 'allowed_extensions', 'naming_tokens', 'export_path', 'submission_fields', 'custom_fields']:
        assert project[field] == payload[field]
    assert project['schema_snapshot'] == table['fields']
    assert len(project['roster_snapshot']) == 2
    assert project['roster_snapshot'][0]['student_no'] == '001'
    assert project['roster_snapshot'][0]['extra_fields']['第一周'] == '✓'
    assert client.get('/api/admin/projects/drafts/current').json() is None
    assert client.get('/api/admin/projects/drafts/' + project['id']).status_code == 404
    assert client.get('/api/admin/projects').json() == [project]
    new_key = current_key(client, table['id'])
    assert new_key != key and new_key.endswith('.xlsx')
    assert client.app.state.storage.read(key) == original
    rows = workbook_rows(client.app.state.storage.read(new_key))
    assert rows[0] == ['学号', '姓名', '班级', '第一周', '第二周']
    assert rows[1] == ['001', '张三', '人工2', '✓', None]
    assert client.get('/api/admin/course-tables/' + table['id']).json()['assignment_columns'] == ['第二周']
    # 03C 开放已创建项目的安全提交元数据，仍不开放旧版 /submit 路径。
    public = client.get('/api/public/projects/' + project['public_token'])
    assert public.status_code == 200
    assert 'roster_snapshot' not in public.json()
    assert client.post('/api/public/projects/' + project['public_token'] + '/submit').status_code == 404


def test_same_draft_retry_is_idempotent_and_changed_payload_is_conflict(client):
    payload = new_payload(client)
    first = client.post('/api/admin/projects', json=payload)
    keys = set(client.app.state.storage.root.iterdir())
    repeated = client.post('/api/admin/projects', json=payload)
    assert first.status_code == 201 and repeated.status_code == 200
    assert repeated.json() == first.json()
    assert set(client.app.state.storage.root.iterdir()) == keys
    payload['note'] = '不同配置'
    assert client.post('/api/admin/projects', json=payload).status_code == 409
    assert len(client.get('/api/admin/projects').json()) == 1


@pytest.mark.parametrize('column', ['学号', '姓名', '班级', '第一周', '  第一周  '])
def test_duplicate_imported_headers_block_without_mutation(client, column):
    payload = new_payload(client, assignment=column)
    key = current_key(client, payload['course_table_id'])
    content = client.app.state.storage.read(key)
    assert client.post('/api/admin/projects', json=payload).status_code == 409
    assert current_key(client, payload['course_table_id']) == key
    assert client.app.state.storage.read(key) == content
    assert client.get('/api/admin/projects').json() == []


@pytest.mark.parametrize('change', [
    {'submission_fields': ['学号']}, {'submission_fields': ['学号', '姓名', '不存在']},
    {'submission_fields': ['学号', '姓名', '姓名']}, {'naming_tokens': ['_']},
    {'naming_tokens': ['第二周']}, {'naming_tokens': ['任意值']},
    {'custom_fields': [{'id': '1', 'name': '班级'}]}, {'custom_fields': [{'id': '1', 'name': '第二周'}]},
    {'custom_fields': [{'id': '1', 'name': '日期'}, {'id': '2', 'name': '日期'}]},
    {'custom_fields': [{'id': '1', 'name': '日期'}, {'id': '1', 'name': '组别'}]},
    {'custom_fields': [{'id': '1', 'name': '空格'}]}, {'allowed_extensions': []},
    {'allowed_extensions': ['../py']}, {'allowed_extensions': ['PY', '.py']},
    {'deadline': '2026-12-20T23:59'}, {'deadline': 123456789}, {'assignment_column_name': '=SUM(A1)'},
])
def test_creation_validation_is_authoritative_and_has_no_side_effects(client, change):
    payload = new_payload(client)
    payload.update(change)
    keys = set(client.app.state.storage.root.iterdir())
    response = client.post('/api/admin/projects', json=payload)
    assert response.status_code == 422, response.text
    assert client.get('/api/admin/projects').json() == []
    assert set(client.app.state.storage.root.iterdir()) == keys


def test_snapshot_is_immutable_and_project_status_is_only_edit(client):
    payload = new_payload(client)
    project = client.post('/api/admin/projects', json=payload).json()
    with client.app.state.db.connect() as conn:
        conn.execute("UPDATE students SET name='已改名',extra_fields_json='{}' WHERE course_table_id=?", (payload['course_table_id'],))
        conn.execute("UPDATE course_tables SET fields_json='[]' WHERE id=?", (payload['course_table_id'],))
    detail = client.get('/api/admin/projects/' + project['id']).json()
    assert detail['roster_snapshot'] == project['roster_snapshot']
    assert detail['schema_snapshot'] == project['schema_snapshot']
    assert client.patch('/api/admin/projects/' + project['id'], json={'status': 'closed'}).json()['status'] == 'closed'
    assert client.patch('/api/admin/projects/' + project['id'], json={'status': 'active'}).json()['status'] == 'active'
    assert client.patch('/api/admin/projects/' + project['id'], json={'status': 'closed', 'name': '改名'}).status_code == 422
    assert client.delete('/api/admin/projects/drafts/' + project['id']).status_code == 409


def test_workbook_download_is_real_and_requires_auth(client):
    table = upload(client).json()
    response = client.get('/api/admin/course-tables/' + table['id'] + '/workbook')
    assert response.status_code == 200
    assert "filename*=UTF-8''" in response.headers['Content-Disposition']
    assert workbook_rows(response.content)[0] == ['学号', '姓名', '班级', '第一周']
    assert client.get('/api/admin/course-tables/' + table['id'] + '/workbook', headers={'Authorization': ''}).status_code == 401


def test_final_create_db_failure_rolls_back_excel_project_and_snapshot(client):
    payload = new_payload(client)
    key = current_key(client, payload['course_table_id'])
    content = client.app.state.storage.read(key)
    keys = set(client.app.state.storage.root.iterdir())
    with client.app.state.db.connect() as conn:
        conn.execute("CREATE TRIGGER reject_snapshot BEFORE INSERT ON project_roster_snapshot BEGIN SELECT RAISE(ABORT, 'test snapshot failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        client.post('/api/admin/projects', json=payload)
    assert current_key(client, payload['course_table_id']) == key
    assert client.app.state.storage.read(key) == content
    assert set(client.app.state.storage.root.iterdir()) == keys
    assert client.get('/api/admin/projects').json() == []
    assert client.get('/api/admin/projects/drafts/' + payload['draft_id']).status_code == 200
    with client.app.state.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM project_roster_snapshot').fetchone()[0] == 0


def test_final_create_partial_storage_failure_rolls_back_and_cleans(client):
    payload = new_payload(client)
    original_storage = client.app.state.storage
    key = current_key(client, payload['course_table_id'])
    keys = set(original_storage.root.iterdir())

    class PartialFailure(FileSystemStorage):
        def put(self, key, content):
            super().put(key, content[:50])
            raise OSError('test disk full')

    client.app.state.storage = PartialFailure(original_storage.root)
    with pytest.raises(OSError):
        client.post('/api/admin/projects', json=payload)
    assert current_key(client, payload['course_table_id']) == key
    assert set(original_storage.root.iterdir()) == keys
    assert client.get('/api/admin/projects').json() == []


@pytest.mark.parametrize('same_name', [True, False])
def test_concurrent_final_create_serializes_whole_workbook_transaction(client, same_name):
    table = upload(client).json()
    first = new_payload(client, table, '第二周')
    second = new_payload(client, table, '第二周' if same_name else '第三周')
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.post, '/api/admin/projects', json=payload) for payload in [first, second]]
        responses = [future.result() for future in futures]
    assert sorted(response.status_code for response in responses) == ([201, 409] if same_name else [201, 201])
    rows = workbook_rows(client.app.state.storage.read(current_key(client, table['id'])))
    assert len(rows[0]) == (5 if same_name else 6)
    assert rows[0].count('第二周') == 1
    if not same_name:
        assert rows[0].count('第三周') == 1


def test_concurrent_same_draft_returns_single_project(client):
    payload = new_payload(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.post, '/api/admin/projects', json=payload) for _ in range(2)]
        responses = [future.result() for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 201]
    assert responses[0].json()['id'] == responses[1].json()['id']
    assert len(client.get('/api/admin/projects').json()) == 1


def test_restart_keeps_draft_and_created_project(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as client:
        payload = new_payload(client)
        project = client.post('/api/admin/projects', json=payload).json()
        draft = client.post('/api/admin/projects/drafts', json={'payload': {'step': 4, 'name': '下次'}}).json()
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as client:
        assert client.get('/api/admin/projects/' + project['id']).json() == project
        assert client.get('/api/admin/projects/drafts/current').json() == draft
        assert client.get('/api/admin/course-tables/' + payload['course_table_id']).json()['assignment_columns'] == ['第二周']


def test_v1_migration_reads_real_headers_including_empty_column(tmp_path):
    from app.db import LEGACY_SCHEMA, LEGACY_USER_ID, LEGACY_WORKSPACE_ID, LegacyMigrationRequired
    from app.migration import preflight, make_binding, migrate
    source = tmp_path / 'legacy-source'
    storage = FileSystemStorage(source / 'files')
    exports = source / 'exports'
    exports.mkdir()
    key = uuid4().hex + '.xlsx'
    content = workbook([['姓名', '学号', '空附加列'], ['张三', '001', None]])
    storage.put(key, content)
    conn = sqlite3.connect(source / 'app.sqlite3')
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO course_tables(id,name,active_sheet,storage_key,created_at,updated_at) VALUES ('old','旧表','Sheet',?,'t','t')", (key,))
    conn.execute("INSERT INTO students(id,course_table_id,stable_key,student_no,name) VALUES ('s','old','s','001','张三')")
    conn.commit()
    conn.close()
    original_db = (source / 'app.sqlite3').read_bytes()
    with pytest.raises(LegacyMigrationRequired):
        with TestClient(create_app(source, TOKEN), headers=HEADERS):
            pass
    flags = {'stopped': True, 'isolated_copy': True}
    report = preflight(source / 'app.sqlite3', storage.root, exports, **flags)
    binding = make_binding(report, LEGACY_USER_ID, LEGACY_WORKSPACE_ID, 'synthetic-v1-headers-review')
    migrated = tmp_path / 'migration'
    migrate(source / 'app.sqlite3', storage.root, exports, migrated, binding, **flags)
    candidate = migrated / 'candidate'
    assert (source / 'app.sqlite3').read_bytes() == original_db
    assert storage.read(key) == content
    with TestClient(create_app(candidate, TOKEN), headers=HEADERS) as client:
        table = client.get('/api/admin/course-tables/old').json()
        assert [field['name'] for field in table['fields']] == ['姓名', '学号', '空附加列']
        assert client.app.state.storage.read(key) == content
        with client.app.state.db.connect() as conn:
            assert conn.execute('SELECT version FROM schema_version').fetchone()[0] == 7
            assert conn.execute('SELECT source_storage_key FROM course_tables').fetchone()[0] == key


@pytest.mark.parametrize('bad_header', ['name', 'no', '__proto__', '空格', '_', '-', '=1+1', '列\n标题', '列\u200b标题', '列' * 121])
def test_illegal_headers_are_rejected(client, bad_header):
    assert upload(client, workbook([['学号', '姓名', bad_header], ['001', '张三', None]])).status_code == 422
    assert client.get('/api/admin/course-tables').json() == []


def test_real_excel_headers_with_punctuation_survive_schema_creation_and_snapshot(client):
    extra_headers = ['联系电话（家长）', '邮箱/Email', '班级/组别', 'id', '较长真实表头' * 6]
    values = ['000-0000-0000', 'student@example.test', 'A/1', 'student-original-id', '保留原值']
    imported = upload(client, workbook([['学号', '姓名'] + extra_headers, ['001', '张三'] + values]))
    assert imported.status_code == 201, imported.text
    table = imported.json()
    assert [field['name'] for field in table['fields']] == ['学号', '姓名'] + extra_headers
    assert table['students'][0]['extra_fields'] == dict(zip(extra_headers, values))
    payload = new_payload(client, table)
    payload['submission_fields'] += extra_headers
    payload['naming_tokens'] = ['学号', '_', '邮箱/Email']
    response = client.post('/api/admin/projects', json=payload)
    assert response.status_code == 201, response.text
    assert response.json()['schema_snapshot'] == table['fields']
    assert response.json()['roster_snapshot'][0]['extra_fields'] == dict(zip(extra_headers, values))
    assert workbook_rows(client.get('/api/admin/course-tables/' + table['id'] + '/workbook').content)[0] == ['学号', '姓名'] + extra_headers + ['第二周']


@pytest.mark.parametrize('name', ['联系电话（家长）', '邮箱/Email', '字段' * 16])
def test_custom_fields_keep_the_existing_ui_naming_restrictions(client, name):
    payload = new_payload(client)
    payload['custom_fields'] = [{'id': 'custom', 'name': name}]
    assert client.post('/api/admin/projects', json=payload).status_code == 422


def xls_workbook(formula=False):
    book = xlwt.Workbook()
    for sheet_name, rows in [('名单', [['学号', '姓名', '空附加列'], ['0007', '张三', '']]),
                             ('说明', [['说明'], [xlwt.Formula('1+1') if formula else '=文本保持为文本']])]:
        sheet = book.add_sheet(sheet_name)
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                sheet.write(r, c, value)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def test_xls_conversion_keeps_all_sheet_values_original_and_supports_create(client):
    original = xls_workbook()
    table = upload(client, original, '旧名单.xls').json()
    assert '.xlsx' in table['import_notice']
    assert [field['name'] for field in table['fields']] == ['学号', '姓名', '空附加列']
    with client.app.state.db.connect() as conn:
        source_key = conn.execute('SELECT source_storage_key FROM course_tables').fetchone()[0]
    assert client.app.state.storage.read(source_key) == original
    payload = new_payload(client, table)
    assert client.post('/api/admin/projects', json=payload).status_code == 201
    content = client.get('/api/admin/course-tables/' + table['id'] + '/workbook').content
    book = openpyxl.load_workbook(BytesIO(content))
    assert book.sheetnames == ['名单', '说明']
    assert book['说明']['A2'].value == '=文本保持为文本'
    assert book['说明']['A2'].data_type == 's'
    assert book['名单']['D1'].value == '第二周'
    book.close()


def test_xls_formula_even_on_another_sheet_is_rejected(client):
    response = upload(client, xls_workbook(formula=True), '含公式.xls')
    assert response.status_code == 422
    assert '公式' in response.json()['error']['message']
