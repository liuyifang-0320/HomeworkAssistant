"""03C 真实学生提交回归：身份、物理文件、Excel、事务与公开数据边界。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import sqlite3
from urllib.parse import unquote
from uuid import uuid4

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.storage import FileSystemStorage
from test_foundation import TOKEN, HEADERS, client, upload, workbook
from test_stage03b import current_key, new_payload, workbook_rows


def create_project(client, *, table=None, assignment='第二周', **changes):
    payload = new_payload(client, table, assignment)
    payload.update(allow_resubmit=True,
                   deadline=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                   naming_tokens=['学号', '_', '姓名', '_', '日期'])
    payload.update(changes)
    response = client.post('/api/admin/projects', json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def submit(client, project, *, fields=None, content=b'print("real submission")\n',
           filename='my-homework.py', request_id=None):
    return client.post('/api/public/projects/' + project['public_token'] + '/submissions',
                       headers={'Authorization': ''},
                       data={'fields': json.dumps(fields if fields is not None else {
                           '学号': '001', '姓名': '张三', '日期': '20260916'}, ensure_ascii=False),
                             'request_id': request_id or uuid4().hex},
                       files={'file': (filename, content, 'application/octet-stream')})


def submission_rows(client, project):
    with client.app.state.db.connect() as conn:
        return [dict(row) for row in conn.execute(
            'SELECT * FROM submissions WHERE project_id=? ORDER BY student_id,version_no',
            (project['id'],))]


def storage_state(client):
    root = client.app.state.storage.root
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}


def persisted_state(client, project):
    return (current_key(client, project['course_table_id']), submission_rows(client, project),
            storage_state(client))


def receipt(client, project, result):
    return client.get('/api/public/projects/' + project['public_token'] +
                      '/receipts/' + result['receipt_token'], headers={'Authorization': ''})


def all_keys(value):
    if isinstance(value, dict):
        return set(value).union(*(all_keys(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(all_keys(item) for item in value))
    return set()


def assert_public_safe(value):
    assert not all_keys(value) & {
        'roster_snapshot', 'students', 'student_id', 'student_no_snapshot', 'name_snapshot',
        'naming_tokens', 'naming_tokens_json', 'normalized_filename', 'storage_path',
        'storage_key', 'source_storage_key', 'export_path', 'creation_payload_json',
        'request_fingerprint', 'admin_token'}


def test_public_project_exposes_form_config_without_roster_or_naming(client):
    project = create_project(client)
    response = client.get('/api/public/projects/' + project['public_token'], headers={'Authorization': ''})
    assert response.status_code == 200
    public = response.json()
    assert public['name'] == project['name']
    assert public['note'] == project['note']
    assert public['deadline'] == project['deadline']
    assert public['allowed_extensions'] == ['py', 'pdf']
    assert public['allow_resubmit'] is True
    assert public['max_file_size'] == 20 * 1024 * 1024
    assert public['submission_fields'] == ['学号', '姓名']
    assert public['custom_fields'] == [{'id': 'date-field', 'name': '日期'}]
    assert_public_safe(public)
    assert '张三' not in response.text and '李四' not in response.text


def test_real_submission_stores_bytes_names_and_marks_only_target_cell(client):
    project = create_project(client)
    old_key = current_key(client, project['course_table_id'])
    old_excel = client.app.state.storage.read(old_key)
    content = b'print("stored without execution")\n'
    response = submit(client, project, content=content, filename='some-local-name.PY')
    assert response.status_code == 201, response.text
    result = response.json()
    assert result['version_no'] == 1 and result['late'] is False
    assert len(result['receipt_token']) >= 32
    assert datetime.fromisoformat(result['submitted_at']).tzinfo is not None
    assert_public_safe(result)
    saved = submission_rows(client, project)
    assert len(saved) == 1 and saved[0]['active_version'] == 1
    assert saved[0]['student_id'] == project['roster_snapshot'][0]['student_id']
    assert saved[0]['original_filename'] == 'some-local-name.PY'
    assert saved[0]['normalized_filename'] == '001_张三_20260916.py'
    assert json.loads(saved[0]['metadata_json']) == {'学号': '001', '姓名': '张三', '日期': '20260916'}
    assert client.app.state.storage.read(saved[0]['storage_path']) == content
    new_key = current_key(client, project['course_table_id'])
    assert new_key != old_key
    assert client.app.state.storage.read(old_key) == old_excel
    assert workbook_rows(client.app.state.storage.read(new_key)) == [
        ['学号', '姓名', '班级', '第一周', '第二周'],
        ['001', '张三', '人工2', '✓', '✓'], ['002', '李四', '人工2', None, None]]
    fetched = receipt(client, project, result)
    assert fetched.status_code == 200
    assert fetched.json() == {**result, 'active_version': True}
    assert_public_safe(fetched.json())
    detail = client.get('/api/admin/projects/' + project['id']).json()
    assert len(detail['submissions']) == 1
    assert detail['submissions'][0]['student_id'] == saved[0]['student_id']
    assert detail['submissions'][0]['metadata'] == json.loads(saved[0]['metadata_json'])
    assert len(detail['roster_snapshot']) - len(detail['submissions']) == 1
    assert not all_keys(detail['submissions']) & {'storage_path', 'receipt_token', 'request_fingerprint'}


@pytest.mark.parametrize('fields', [
    {'学号': '001', '姓名': '李四', '日期': '20260916'},
    {'学号': '002', '姓名': '张三', '日期': '20260916'},
    {'学号': '1', '姓名': '张三', '日期': '20260916'},
    {'学号': '999', '姓名': '张三', '日期': '20260916'},
])
def test_identity_requires_exact_number_and_name_pair_not_filename(client, fields):
    project = create_project(client, naming_tokens=['日期'])
    before = persisted_state(client, project)
    response = submit(client, project, fields=fields, filename='001张三.py')
    assert response.status_code == 422, response.text
    assert '张三' not in response.text and '李四' not in response.text
    assert persisted_state(client, project) == before


def test_custom_is_required_and_linked_uses_snapshot_without_identity_checks(client):
    project = create_project(client, submission_fields=['学号', '姓名', '班级'],
                             naming_tokens=['班级', '_', '日期'])
    fields = {'学号': '001', '姓名': '张三', '班级': '学生填写的组别', '日期': '20270101'}
    response = submit(client, project, fields=fields)
    assert response.status_code == 201, response.text
    row = submission_rows(client, project)[0]
    assert row['normalized_filename'] == '人工2_20270101.py'
    assert json.loads(row['metadata_json'])['班级'] == '人工2'
    assert row['student_id'] == project['roster_snapshot'][0]['student_id']
    assert project['roster_snapshot'][0]['extra_fields']['班级'] == '人工2'
    response = submit(client, project, fields={'学号': '001', '姓名': '张三', '日期': '20270102'})
    assert response.status_code == 201
    assert submission_rows(client, project)[-1]['normalized_filename'] == '人工2_20270102.py'


def test_same_generated_name_does_not_mix_students_or_storage(client):
    project = create_project(client, naming_tokens=['日期'])
    first = submit(client, project, content=b'first student')
    second = submit(client, project, fields={'学号': '002', '姓名': '李四', '日期': '20260916'}, content=b'second student')
    assert first.status_code == second.status_code == 201
    rows = submission_rows(client, project)
    assert len(rows) == 2
    assert {row['normalized_filename'] for row in rows} == {'20260916.py'}
    assert len({row['storage_path'] for row in rows}) == 2
    assert {client.app.state.storage.read(row['storage_path']) for row in rows} == {b'first student', b'second student'}
    assert workbook_rows(client.app.state.storage.read(current_key(client, project['course_table_id'])))[1:] == [
        ['001', '张三', '人工2', '✓', '✓'], ['002', '李四', '人工2', None, '✓']]


def test_identity_and_excel_use_project_snapshot_after_current_student_edit(client):
    project = create_project(client)
    with client.app.state.db.connect() as conn:
        conn.execute("UPDATE students SET student_no='new001',name='已改名',active=0 WHERE id=?",
                     (project['roster_snapshot'][0]['student_id'],))
    before = persisted_state(client, project)
    assert submit(client, project, fields={'学号': 'new001', '姓名': '已改名', '日期': '20260916'}).status_code == 422
    assert persisted_state(client, project) == before
    response = submit(client, project)
    assert response.status_code == 201, response.text
    assert submission_rows(client, project)[0]['student_id'] == project['roster_snapshot'][0]['student_id']
    assert workbook_rows(client.app.state.storage.read(current_key(client, project['course_table_id'])))[1][-1] == '✓'


def test_identity_trims_outer_unicode_whitespace_but_preserves_leading_zeroes(client):
    project = create_project(client, naming_tokens=['学号', '姓名'])
    response = submit(client, project, fields={
        '学号': '\u3000 001\u3000', '姓名': '\u3000张三\t', '日期': '\u300020260916 '})
    assert response.status_code == 201, response.text
    row = submission_rows(client, project)[0]
    assert json.loads(row['metadata_json']) == {'学号': '001', '姓名': '张三', '日期': '20260916'}
    assert row['normalized_filename'] == '001张三.py'
    assert row['student_id'] == project['roster_snapshot'][0]['student_id']


@pytest.mark.parametrize('fields', [
    {'姓名': '张三', '日期': '20260916'}, {'学号': '001', '日期': '20260916'},
    {'学号': '001', '姓名': '张三'}, {'学号': '001', '姓名': '', '日期': '20260916'},
    {'学号': '001', '姓名': '张三', '日期': '  '},
    {'学号': 1, '姓名': '张三', '日期': '20260916'},
    {'学号': '001', '姓名': '张三', '日期': ['20260916']},
    {'学号': '001', '姓名': '张三', '日期': '20260916', 'unexpected': 'bad'},
])
def test_missing_wrong_type_or_extra_fields_reject_without_writes(client, fields):
    project = create_project(client)
    before = persisted_state(client, project)
    assert submit(client, project, fields=fields).status_code == 422
    assert persisted_state(client, project) == before


@pytest.mark.parametrize('raw_fields', ['not json', '[]', 'null', '"text"', '{"学号":"001","学号":"002","姓名":"张三","日期":"20260916"}'])
def test_malformed_or_duplicate_json_fields_do_not_silently_change_identity(client, raw_fields):
    project = create_project(client)
    before = persisted_state(client, project)
    response = client.post('/api/public/projects/' + project['public_token'] + '/submissions',
                           data={'fields': raw_fields, 'request_id': uuid4().hex},
                           files={'file': ('x.py', b'file')})
    assert response.status_code == 422, response.text
    assert persisted_state(client, project) == before


@pytest.mark.parametrize('filename,content,status', [
    ('empty.py', b'', 422), ('script.exe', b'x', 422), ('no-extension', b'x', 422),
    ('double.py.exe', b'x', 422), ('huge.py', b'x' * (20 * 1024 * 1024 + 1), 413),
], ids=['empty', 'forbidden-extension', 'missing-extension', 'double-extension', 'oversize'])
def test_upload_validation_is_authoritative_without_any_persisted_side_effect(client, filename, content, status):
    project = create_project(client)
    before = persisted_state(client, project)
    response = submit(client, project, filename=filename, content=content)
    assert response.status_code == status, response.text
    assert persisted_state(client, project) == before


def test_maximum_file_size_is_inclusive_and_file_is_never_executed(client):
    project = create_project(client)
    content = b'raise RuntimeError("DO NOT EXECUTE")\n'.ljust(20 * 1024 * 1024, b' ')
    response = submit(client, project, content=content)
    assert response.status_code == 201, response.text
    assert client.app.state.storage.read(submission_rows(client, project)[0]['storage_path']) == content


def test_active_deadline_passed_marks_late_but_closed_rejects(client):
    project = create_project(client, deadline=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    late = submit(client, project)
    assert late.status_code == 201 and late.json()['late'] is True
    assert receipt(client, project, late.json()).json()['late'] is True
    assert submission_rows(client, project)[0]['late'] == 1
    assert client.get('/api/admin/projects/' + project['id']).json()['submissions'][0]['late'] is True
    assert client.patch('/api/admin/projects/' + project['id'], json={'status': 'closed'}).status_code == 200
    before = persisted_state(client, project)
    assert submit(client, project, content=b'closed upload').status_code == 409
    assert persisted_state(client, project) == before


def test_overwrite_preserves_old_version_and_updates_active_admin_receipt(client):
    project = create_project(client)
    first = submit(client, project, content=b'version one').json()
    old_row = submission_rows(client, project)[0]
    second_response = submit(client, project, content=b'version two', filename='revised.py')
    assert second_response.status_code == 201
    second = second_response.json()
    assert second['version_no'] == 2 and second['receipt_token'] != first['receipt_token']
    rows = submission_rows(client, project)
    assert [(row['version_no'], row['active_version']) for row in rows] == [(1, 0), (2, 1)]
    assert client.app.state.storage.read(old_row['storage_path']) == b'version one'
    assert client.app.state.storage.read(rows[1]['storage_path']) == b'version two'
    assert receipt(client, project, first).json()['active_version'] is False
    assert receipt(client, project, second).json()['active_version'] is True
    active = client.get('/api/admin/projects/' + project['id']).json()['submissions']
    assert len(active) == 1 and active[0]['version_no'] == 2 and active[0]['original_filename'] == 'revised.py'
    assert workbook_rows(client.app.state.storage.read(current_key(client, project['course_table_id'])))[1][-1] == '✓'


def test_disabled_resubmit_rejects_but_exact_retry_is_idempotent(client):
    project = create_project(client, allow_resubmit=False)
    request_id = uuid4().hex
    first = submit(client, project, request_id=request_id)
    assert first.status_code == 201
    before = persisted_state(client, project)
    retry = submit(client, project, request_id=request_id)
    assert retry.status_code == 200 and retry.json() == first.json()
    assert persisted_state(client, project) == before
    assert submit(client, project, content=b'a new request').status_code == 409
    assert persisted_state(client, project) == before


@pytest.mark.parametrize('change', [{'content': b'different'}, {'filename': 'another.py'},
                                  {'fields': {'学号': '002', '姓名': '李四', '日期': '20260916'}},
                                  {'fields': {'学号': '001', '姓名': '张三', '日期': 'changed'}}])
def test_reusing_request_id_for_changed_payload_is_conflict(client, change):
    project = create_project(client)
    request_id = uuid4().hex
    assert submit(client, project, request_id=request_id).status_code == 201
    before = persisted_state(client, project)
    response = submit(client, project, request_id=request_id, **change)
    assert response.status_code == 409, response.text
    assert persisted_state(client, project) == before


def test_receipts_are_scoped_to_project_and_admin_endpoints_require_auth(client):
    project = create_project(client)
    first = submit(client, project).json()
    other = create_project(client, assignment='第三周')
    assert receipt(client, other, first).status_code == 404
    assert receipt(client, project, {'receipt_token': 'not-a-real-receipt'}).status_code == 404
    assert client.get('/api/public/projects/not-a-project', headers={'Authorization': ''}).status_code == 404
    assert submit(client, {'public_token': 'not-a-project'}).status_code == 404
    for path in ['/api/admin/projects', '/api/admin/projects/' + project['id'],
                 '/api/admin/course-tables/' + project['course_table_id'] + '/workbook']:
        assert client.get(path, headers={'Authorization': ''}).status_code == 401


def test_individual_file_download_requires_admin_and_correct_project_and_version(client):
    project = create_project(client)
    assert submit(client, project, content=b'first version').status_code == 201
    assert submit(client, project, content=b'second version').status_code == 201
    other = create_project(client, assignment='第三周')
    rows = submission_rows(client, project)
    for row, content in zip(rows, [b'first version', b'second version']):
        path = f"/api/admin/projects/{project['id']}/submissions/{row['id']}/file"
        assert client.get(path, headers={'Authorization': ''}).status_code == 401
        assert client.get(path, headers={'Authorization': 'Bearer invalid'}).status_code == 401
        response = client.get(path)
        assert response.status_code == 200 and response.content == content
        disposition = unquote(response.headers['content-disposition'])
        assert disposition.startswith('attachment;') and '001_张三_20260916.py' in disposition
        assert row['storage_path'] not in disposition
        assert client.get(f"/api/admin/projects/{other['id']}/submissions/{row['id']}/file").status_code == 404
    assert client.get(f"/api/admin/projects/{project['id']}/submissions/missing/file").status_code == 404


@pytest.mark.parametrize('date', ['../../实验:一?*|<>"\\\u0001', 'CON', '实验' * 250],
                         ids=['unsafe-characters', 'reserved-device-name', 'long-unicode-name'])
def test_generated_filename_is_cross_platform_safe_without_altering_metadata(client, date):
    project = create_project(client, naming_tokens=['日期'])
    response = submit(client, project, fields={'学号': '001', '姓名': '张三', '日期': date})
    assert response.status_code == 201, response.text
    row = submission_rows(client, project)[0]
    name = row['normalized_filename']
    assert name.endswith('.py') and len(name.encode('utf-8')) <= 240
    assert not set(name) & set('<>:"/\\|?*\u0001')
    assert not name.startswith((' ', '.')) and not name.removesuffix('.py').endswith((' ', '.'))
    assert name.split('.', 1)[0].upper() != 'CON'
    assert json.loads(row['metadata_json'])['日期'] == date
    assert_public_safe(response.json())


@pytest.mark.parametrize('with_existing', [False, True], ids=['first-upload', 'overwrite'])
@pytest.mark.parametrize('change', ['header', 'identity', 'duplicate-identity', 'sheet', 'corrupt'])
def test_changed_excel_cannot_silently_mark_another_student_or_commit_submission(client, change, with_existing):
    project = create_project(client)
    if with_existing:
        assert submit(client, project, content=b'previous accepted file').status_code == 201
    key = current_key(client, project['course_table_id'])
    book = openpyxl.load_workbook(BytesIO(client.app.state.storage.read(key)))
    sheet = book.active
    if change == 'header':
        sheet.cell(1, sheet.max_column, '已被改动的作业列')
    elif change == 'identity':
        sheet.cell(2, 2, '被手工改名')
    elif change == 'duplicate-identity':
        sheet.append(['001', '张三', '人工2', None, None])
    elif change == 'sheet':
        sheet.title = '已被改动的工作表'
    stream = BytesIO()
    book.save(stream)
    book.close()
    # 模拟管理员在应用之外编辑/损坏当前工作簿；此状态必须由接口拒绝并完整保留。
    client.app.state.storage.path(key).write_bytes(b'corrupt xlsx' if change == 'corrupt' else stream.getvalue())
    before = persisted_state(client, project)
    response = submit(client, project, content=b'must not be accepted')
    assert response.status_code == 404, response.text
    assert persisted_state(client, project) == before


@pytest.mark.parametrize('with_existing', [False, True])
@pytest.mark.parametrize('failure_position', [1, 2], ids=['file-put', 'excel-put'])
def test_partial_file_or_excel_storage_failure_rolls_back_and_cleans(client, with_existing, failure_position):
    project = create_project(client)
    if with_existing:
        assert submit(client, project, content=b'old valid file').status_code == 201
    before = persisted_state(client, project)
    original_storage = client.app.state.storage

    class PartialFailure(FileSystemStorage):
        calls = 0

        def put(self, key, content):
            self.calls += 1
            if self.calls == failure_position:
                super().put(key, content[:20])
                raise OSError('injected partial disk failure')
            return super().put(key, content)

    client.app.state.storage = PartialFailure(original_storage.root)
    public = TestClient(client.app, raise_server_exceptions=False)
    try:
        # 复用 fixture 已启动的 lifespan，避免再次启动时替换故障注入 storage。
        response = submit(public, project, content=b'new file must roll back')
        assert response.status_code == 500
        assert response.json() == {'error': {'code': 'internal_error', 'message': '服务暂时不可用，请稍后重试'}}
    finally:
        public.close()
        client.app.state.storage = original_storage
    assert persisted_state(client, project) == before


@pytest.mark.parametrize('with_existing', [False, True])
def test_sqlite_insert_failure_rolls_back_file_excel_and_old_active_version(client, with_existing):
    project = create_project(client)
    if with_existing:
        assert submit(client, project, content=b'old valid file').status_code == 201
    before = persisted_state(client, project)
    with client.app.state.db.connect() as conn:
        conn.execute("CREATE TRIGGER reject_submission BEFORE INSERT ON submissions BEGIN SELECT RAISE(ABORT, 'injected submission failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='injected submission failure'):
        submit(client, project, content=b'new file must roll back')
    assert persisted_state(client, project) == before


def test_concurrent_overwrites_have_serial_versions_and_exactly_one_active(client):
    project = create_project(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda content: submit(client, project, content=content), [b'one', b'two']))
    assert [response.status_code for response in responses] == [201, 201]
    assert {response.json()['version_no'] for response in responses} == {1, 2}
    rows = submission_rows(client, project)
    assert len(rows) == 2 and sum(row['active_version'] for row in rows) == 1
    assert rows[-1]['active_version'] == 1
    assert {client.app.state.storage.read(row['storage_path']) for row in rows} == {b'one', b'two'}
    assert workbook_rows(client.app.state.storage.read(current_key(client, project['course_table_id'])))[1][-1] == '✓'


def test_concurrent_two_students_do_not_lose_either_excel_mark(client):
    project = create_project(client)
    fields = [{'学号': '001', '姓名': '张三', '日期': '20260916'}, {'学号': '002', '姓名': '李四', '日期': '20260916'}]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda value: submit(client, project, fields=value), fields))
    assert [response.status_code for response in responses] == [201, 201]
    assert len(submission_rows(client, project)) == 2
    assert [row[-1] for row in workbook_rows(client.app.state.storage.read(current_key(client, project['course_table_id'])))[1:]] == ['✓', '✓']


def test_concurrent_same_request_id_creates_only_one_version_and_excel_object(client):
    project = create_project(client)
    request_id = uuid4().hex
    old_objects = set(storage_state(client))
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: submit(client, project, request_id=request_id), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 201]
    assert responses[0].json() == responses[1].json()
    assert len(submission_rows(client, project)) == 1
    assert len(set(storage_state(client)) - old_objects) == 2


def test_restart_preserves_receipts_versions_files_and_excel(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as first:
        project = create_project(first)
        result = submit(first, project).json()
        before = persisted_state(first, project)
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as restarted:
        assert persisted_state(restarted, project) == before
        assert receipt(restarted, project, result).json() == {**result, 'active_version': True}
        assert restarted.get('/api/admin/projects/' + project['id']).json()['submissions'][0]['version_no'] == 1
        with restarted.app.state.db.connect() as conn:
            assert conn.execute('SELECT version FROM schema_version').fetchone()[0] == 7
