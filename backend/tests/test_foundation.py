from io import BytesIO
import sqlite3
from uuid import uuid4

import openpyxl
import pytest
import xlwt
from fastapi.testclient import TestClient

from app.main import create_app
from app.storage import FileSystemStorage
from app.db import LEGACY_USER_ID, LEGACY_WORKSPACE_ID
from app.tenancy import TenantContext
from app import file_objects

TOKEN = 'test-admin-secret-' + 'x' * 32
HEADERS = {'Authorization': f'Bearer {TOKEN}'}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as client:
        yield client


def workbook(rows=None):
    book = openpyxl.Workbook()
    for row in rows or [['学号', '姓名', '班级', '第一周'], ['001', '张三', '人工2', '✓'], ['002', '李四', '人工2', None]]:
        book.active.append(row)
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


def upload(client, content=None, filename='名单.xlsx'):
    return client.post('/api/admin/course-tables/import', data={'name': '数据结构'},
                       files={'file': (filename, content if content is not None else workbook())})


def test_health_and_authentication(client):
    assert client.get('/api/health', headers={'Authorization': ''}).json()['status'] == 'ok'
    for path in ['/api/admin/projects', '/api/admin/course-tables']:
        result = client.get(path, headers={'Authorization': 'Bearer invalid'})
        assert result.status_code == 401
        assert result.json()['error']['code'] == 'unauthorized'
    assert client.post('/api/admin/projects/drafts', headers={'Authorization': ''}).status_code == 401
    assert upload_unauthorized(client).status_code == 401


def upload_unauthorized(client):
    return client.post('/api/admin/course-tables/import', headers={'Authorization': ''},
                       data={'name': '课程'}, files={'file': ('x.xlsx', workbook())})


def test_draft_is_empty_private_and_persistent(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as client:
        result = client.post('/api/admin/projects/drafts')
        assert result.status_code == 201
        draft = result.json()
        assert draft['name'] == '' and draft['status'] == 'draft'
        assert 'public_token' not in draft
        with client.app.state.db.connect() as conn:
            project = conn.execute('SELECT * FROM projects').fetchone()
            assert len(project['public_token']) >= 43
            assert conn.execute('SELECT count(*) FROM drafts').fetchone()[0] == 1
        assert client.get('/api/public/projects/' + project['public_token']).status_code == 404
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as client:
        assert client.get('/api/admin/projects/drafts/' + draft['id']).json() == draft


def test_empty_table_and_validation(client):
    result = client.post('/api/admin/course-tables', json={'name': '  数据结构  '})
    assert result.status_code == 201
    assert result.json()['name'] == '数据结构'
    assert result.json()['students'] == []
    for payload in [{'name': '  '}, {'name': 'x' * 121}, {'name': '课程', 'extra': True}, {}]:
        assert client.post('/api/admin/course-tables', json=payload).status_code == 422


def test_import_preserves_source_and_identifiers(client):
    original = workbook()
    result = upload(client, original, '../../名单.xlsx')
    assert result.status_code == 201
    data = result.json()
    assert data['source_filename'] == '名单.xlsx'
    assert data['student_count'] == 2
    assert data['students'][0]['student_no'] == '001'
    assert data['students'][0]['extra_fields']['第一周'] == '✓'
    assert 'storage_key' not in data
    assert client.get('/api/admin/course-tables/' + data['id']).json() == data
    with client.app.state.db.connect() as conn:
        key = conn.execute('SELECT storage_key FROM course_tables').fetchone()[0]
    client.post('/api/admin/projects/drafts')
    assert client.app.state.storage.read(key) == original


def test_legacy_xls_import(client):
    book = xlwt.Workbook()
    sheet = book.add_sheet('名单')
    for r, row in enumerate([['学号', '姓名'], ['0007', '张三']]):
        for c, value in enumerate(row):
            sheet.write(r, c, value)
    stream = BytesIO()
    book.save(stream)
    result = upload(client, stream.getvalue(), '名单.xls')
    assert result.status_code == 201
    assert result.json()['students'][0]['student_no'] == '0007'


def test_row_limit(client):
    rows = [['学号', '姓名']] + [[str(i), '学生'] for i in range(5001)]
    assert upload(client, workbook(rows)).status_code == 422


def test_schema_restricts_submission_versions(client):
    table = upload(client).json()
    student_id = table['students'][0]['id']
    project_id = client.post('/api/admin/projects/drafts').json()['id']
    context = TenantContext(LEGACY_USER_ID, LEGACY_WORKSPACE_ID)
    timestamp = '2026-09-10T00:00:00+00:00'
    with client.app.state.db.connect() as conn:
        conn.execute('UPDATE projects SET course_table_id=? WHERE id=? AND workspace_id=?',
                     (table['id'], project_id, context.workspace_id))
        conn.execute('INSERT INTO project_roster_snapshot(workspace_id,project_id,course_table_id,student_id,student_no_snapshot,name_snapshot) VALUES (?,?,?,?,?,?)',
                     (context.workspace_id, project_id, table['id'], student_id, '001', '张三'))
        objects = []
        for content in [b'first version', b'second version']:
            key = file_objects.new_key(context, '.bin')
            client.app.state.storage.put(key, content)
            objects.append((key, file_objects.register(conn, context, key, content, 'submission', timestamp), len(content)))
        sql = 'INSERT INTO submissions(id,workspace_id,project_id,student_id,original_filename,normalized_filename,storage_path,file_object_id,size_bytes,submitted_at,version_no) VALUES (?,?,?,?,?,?,?,?,?,?,?)'
        first = ('v1', context.workspace_id, project_id, student_id, 'x.py', '001张三.py', *objects[0], timestamp, 1)
        second = ('v2', context.workspace_id, project_id, student_id, 'x.py', '001张三.py', *objects[1], timestamp, 2)
        conn.execute(sql, first)
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE constraint failed: submissions.workspace_id, submissions.project_id, submissions.student_id'):
            conn.execute(sql, second)
        # 两条记录的归属与对象外键都有效；撤下旧 active 后同一新版本能成功插入。
        conn.execute('UPDATE submissions SET active_version=0 WHERE id=?', ('v1',))
        conn.execute(sql, second)
        assert conn.execute('SELECT count(*) FROM submissions WHERE active_version=1').fetchone()[0] == 1


@pytest.mark.parametrize('rows', [
    [['姓名'], ['张三']], [['学号','姓名'], ['001','张三'], ['001','李四']],
    [['学号','姓名'], ['001',None]], [['学号','姓名','姓名'], ['001','张三','张三']],
    [['学号','姓名'], ['=1+1','张三']], [['学号','姓名'], ['1','x' * 101]],
], ids=['bad_header','duplicate_number','missing_name','duplicate_header','formula','long_name'])
def test_invalid_roster_has_no_partial_data(client, rows):
    assert upload(client, workbook(rows)).status_code == 422
    assert client.get('/api/admin/course-tables').json() == []
    assert [path for path in client.app.state.storage.root.rglob('*') if path.is_file()] == []


@pytest.mark.parametrize('content,filename,status', [
    (b'not excel','x.xlsx',422), (b'print(1)','x.py',422),
    (b'x' * (5 * 1024 * 1024 + 1),'x.xlsx',413), (b'bad','x.xls',422),
], ids=['corrupt_xlsx','forbidden_extension','oversize','corrupt_xls'])
def test_file_rejection(client, content, filename, status):
    assert upload(client, content, filename).status_code == status
    assert client.get('/api/admin/course-tables').json() == []


def test_import_db_failure_cleans_storage(client):
    with client.app.state.db.connect() as conn:
        conn.execute("CREATE TRIGGER reject_student BEFORE INSERT ON students BEGIN SELECT RAISE(ABORT, 'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        upload(client)
    assert client.get('/api/admin/course-tables').json() == []
    assert [path for path in client.app.state.storage.root.rglob('*') if path.is_file()] == []
    with client.app.state.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM file_objects').fetchone()[0] == 0
        assert conn.execute('SELECT used_bytes FROM workspace_usage WHERE workspace_id=?', (LEGACY_WORKSPACE_ID,)).fetchone()[0] == 0


def test_storage_failure_does_not_commit(tmp_path):
    class FailingStorage(FileSystemStorage):
        def put(self, key, content):
            raise OSError('test unavailable')
    with TestClient(create_app(tmp_path, TOKEN, FailingStorage(tmp_path / 'files')),
                    headers=HEADERS, raise_server_exceptions=False) as client:
        result = upload(client)
        assert result.status_code == 500
        assert result.json() == {'error': {'code': 'internal_error', 'message': '服务暂时不可用，请稍后重试'}}
        assert client.get('/api/admin/course-tables').json() == []


def test_storage_is_binary_only_and_blocks_traversal(tmp_path):
    storage = FileSystemStorage(tmp_path)
    key = uuid4().hex + '.bin'
    content = b'raise RuntimeError("NEVER EXECUTE")'
    storage.put(key, content)
    assert storage.read(key) == content
    with pytest.raises(FileExistsError):
        storage.put(key, b'overwrite')
    assert storage.read(key) == content
    for key_bad in ['../a.bin', 'C:\\Windows\\x', '/etc/passwd', 'a.py', 'abc.bin']:
        with pytest.raises(ValueError):
            storage.put(key_bad, b'')
    storage.delete(key)
    assert not storage.path(key).exists()


def test_foreign_keys_and_stage_boundaries(client):
    with client.app.state.db.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO students(id,workspace_id,course_table_id,stable_key,student_no,name) VALUES ('s',?,'missing','s','1','学生')", (LEGACY_WORKSPACE_ID,))
    # 03B 开放管理员创建与保存草稿；学生真实提交继续保持关闭。
    assert client.post('/api/admin/projects').status_code == 422
    assert client.put('/api/admin/projects/drafts/missing', json={'payload': {}}).status_code == 404
    assert client.post('/api/public/projects/test/submit').status_code in {404,405}
    assert client.get('/api/admin/course-tables/missing').json()['error']['code'] == 'not_found'


def test_startup_requires_secret(tmp_path):
    with pytest.raises(RuntimeError, match='ADMIN_TOKEN'):
        with TestClient(create_app(tmp_path, '')):
            pass
