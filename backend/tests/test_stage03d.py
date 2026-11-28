"""03D 教师包回归：真实解压、完整内容、确定性、鉴权及失败原子性。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
import time
import unicodedata
from urllib.parse import unquote
from zipfile import ZipFile

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from test_foundation import TOKEN, HEADERS, client, upload, workbook
from test_stage03c import create_project, submit, submission_rows


REPORT_HEADERS = ['学号', '姓名', '提交状态', '提交时间', '是否迟交', '规范文件名', 'ZIP 内实际文件名']


def preview(client, project):
    response = client.get(f"/api/admin/projects/{project['id']}/exports/preview")
    assert response.status_code == 200, response.text
    return response.json()


def generate(client, project, snapshot=None):
    snapshot = snapshot or preview(client, project)
    return client.post(f"/api/admin/projects/{project['id']}/exports",
                       json={'snapshot_id': snapshot['snapshot_id']})


def exported(client, project, snapshot=None):
    response = generate(client, project, snapshot)
    assert response.status_code in (200, 201), response.text
    result = response.json()
    download = client.get(f"/api/admin/projects/{project['id']}/exports/{result['export_id']}/file")
    assert download.status_code == 200, download.text
    assert sha256(download.content).hexdigest() == result['sha256']
    assert len(download.content) == result['size_bytes']
    assert result['zip_name'] in unquote(download.headers['content-disposition'])
    return result, download.content


def stable_core(client):
    """打包前后课程主表、快照、全部提交版本与物理对象必须完全不变。"""
    with client.app.state.db.connect() as conn:
        db = {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
              for table in ['course_tables', 'students', 'projects', 'drafts',
                            'project_roster_snapshot', 'submissions']}
        db['file_objects'] = [tuple(row) for row in conn.execute("SELECT * FROM file_objects WHERE storage_area='files' ORDER BY rowid")]
    storage = {str(path.relative_to(client.app.state.storage.root)): path.read_bytes()
               for path in client.app.state.storage.root.rglob('*') if path.is_file()}
    return db, storage


def export_state(client):
    with client.app.state.db.connect() as conn:
        records = [tuple(row) for row in conn.execute('SELECT * FROM project_exports ORDER BY rowid')]
        objects = [tuple(row) for row in conn.execute("SELECT * FROM file_objects WHERE storage_area='exports' ORDER BY rowid")]
        tasks = [tuple(row) for row in conn.execute('SELECT * FROM workspace_tasks ORDER BY rowid')]
        usage = [tuple(row) for row in conn.execute('SELECT * FROM workspace_usage ORDER BY rowid')]
    root = client.app.state.db.path.parent / 'exports'
    return records, {str(path.relative_to(root)): path.read_bytes()
                     for path in root.rglob('*') if path.is_file()}, objects, tasks, usage


def assert_no_exports(client):
    records, files, objects, tasks, _ = export_state(client)
    assert records == [] and files == {} and objects == [] and tasks == []


def report_rows(content):
    book = openpyxl.load_workbook(BytesIO(content), data_only=False)
    try:
        assert len(book.sheetnames) == 1
        assert all(cell.data_type != 'f' for row in book.active for cell in row)
        rows = list(book.active.values)
        # 允许标签在“ZIP”两侧使用不同的排版空格，列语义及顺序固定。
        assert [str(value).replace(' ', '') for value in rows[0]] == [value.replace(' ', '') for value in REPORT_HEADERS]
        return [dict(zip(REPORT_HEADERS, values)) for values in rows[1:]]
    finally:
        book.close()


def unpack_and_check(client, project, result, content, destination):
    """真实落盘解压并逐成员比对 SHA，不能只看 ZIP 目录即判定成功。"""
    active = {row['student_id']: row for row in submission_rows(client, project) if row['active_version']}
    with ZipFile(BytesIO(content)) as archive:
        names = archive.namelist()
        assert archive.testzip() is None
        assert len(names) == len(set(names)) == len(active) + 1
        assert len({unicodedata.normalize('NFC', name).casefold() for name in names}) == len(names)
        assert result['excel_name'] in names
        for name in names:
            assert PurePosixPath(name).name == name
            assert not PurePosixPath(name).is_absolute()
            assert '..' not in PurePosixPath(name).parts and '/' not in name and '\\' not in name
            assert not any(ord(char) < 32 for char in name)
        archive.extractall(destination)
        for member in archive.infolist():
            data = archive.read(member)
            assert sha256((destination / member.filename).read_bytes()).digest() == sha256(data).digest()
        for entry in result['files']:
            expected = client.app.state.storage.read(active[entry['student_id']]['storage_path'])
            assert archive.read(entry['zip_filename']) == expected
            assert sha256((destination / entry['zip_filename']).read_bytes()).digest() == sha256(expected).digest()
        return report_rows(archive.read(result['excel_name']))


@pytest.mark.parametrize('submitted', [0, 1, 2], ids=['empty', 'partial', 'all'])
def test_real_package_summary_missing_rows_and_unchanged_source(client, tmp_path, submitted):
    project = create_project(client)
    identities = [('001', '张三'), ('002', '李四')]
    for no, name in identities[:submitted]:
        response = submit(client, project, fields={'学号': no, '姓名': name, '日期': '20260916'},
                          content=f'{no}: actual file'.encode())
        assert response.status_code == 201
    before = stable_core(client)
    current = preview(client, project)
    assert current['mode'] == 'preview' and current['as_of']
    assert (current['submitted_count'], current['missing_count'], current['late_count']) == (submitted, 2 - submitted, 0)
    assert current['file_count'] == submitted
    assert current['collision_count'] == 0
    result, content = exported(client, project, current)
    rows = unpack_and_check(client, project, result, content, tmp_path / 'unpacked')
    assert [(row['学号'], row['姓名'], row['提交状态']) for row in rows] == [
        (no, name, '已提交' if index < submitted else '未提交')
        for index, (no, name) in enumerate(identities)]
    for index, row in enumerate(rows):
        if index < submitted:
            assert row['提交时间'] and row['是否迟交'] == '否'
            assert row['规范文件名'] == row['ZIP 内实际文件名'] == f'{identities[index][0]}_{identities[index][1]}_20260916.py'
        else:
            assert row['提交时间'] is None and row['规范文件名'] is None and row['ZIP 内实际文件名'] is None
    assert stable_core(client) == before


def test_late_latest_version_only_and_history_not_mutated(client, tmp_path):
    project = create_project(client, deadline=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    assert submit(client, project, content=b'old version NEVER pack').status_code == 201
    assert submit(client, project, content=b'latest version only').status_code == 201
    before = stable_core(client)
    result, content = exported(client, project)
    assert (result['submitted_count'], result['missing_count'], result['late_count']) == (1, 1, 1)
    rows = unpack_and_check(client, project, result, content, tmp_path / 'unpacked')
    assert rows[0]['是否迟交'] == '是' and rows[0]['提交状态'] == '已提交'
    with ZipFile(BytesIO(content)) as archive:
        assert archive.read(result['files'][0]['zip_filename']) == b'latest version only'
    assert stable_core(client) == before


@pytest.mark.parametrize('names', [
    ['same', 'same'], ['Report', 'report'], ['e\u0301', 'é'],
    ['same', 'same', 'same__002'],
], ids=['identical', 'case-insensitive', 'unicode-normalization', 'suffix-hits-original'])
def test_collisions_are_stable_unique_keep_all_student_bytes(client, tmp_path, names):
    table = upload(client, workbook([['学号', '姓名']] + [[f'{n:03}', f'同学{n}'] for n in range(1, len(names) + 1)])).json()
    project = create_project(client, table=table, naming_tokens=['日期'])
    for index, name in enumerate(names, 1):
        response = submit(client, project, fields={'学号': f'{index:03}', '姓名': f'同学{index}', '日期': name},
                          content=f'student {index} distinct bytes'.encode())
        assert response.status_code == 201, response.text
    before = stable_core(client)
    first = preview(client, project)
    second = preview(client, project)
    assert first['files'] == second['files']
    assert first['collision_count'] >= 1
    if len(names) == 3:
        untouched = next(entry for entry in first['files'] if entry['student_no'] == '003')
        assert untouched['zip_filename'] == 'same__002.py'
    result, content = exported(client, project, first)
    rows = unpack_and_check(client, project, result, content, tmp_path / 'unpacked')
    assert len(rows) == len(names)
    assert [entry['zip_filename'] for entry in result['files']] == [entry['zip_filename'] for entry in first['files']]
    assert stable_core(client) == before


def test_report_filename_reserved_against_student_file_collision(client, tmp_path):
    project = create_project(client, name='测试作业', allowed_extensions=['xlsx'], naming_tokens=['日期'])
    # 学生内容不能覆盖项目级报告，即使其配置产生与报告完全同名的 .xlsx 文件。
    response = submit(client, project, fields={'学号': '001', '姓名': '张三', '日期': '测试作业_提交情况'},
                      filename='student.xlsx', content=b'student arbitrary bytes')
    assert response.status_code == 201, response.text
    result, content = exported(client, project)
    assert result['excel_name'] == '测试作业_提交情况.xlsx'
    assert result['collision_count'] == 1
    assert result['files'][0]['zip_filename'] != result['excel_name']
    unpack_and_check(client, project, result, content, tmp_path / 'unpacked')


@pytest.mark.parametrize('name', ['../../实验:一?*|<>"\\', 'CON', 'LPT9.txt', '作业' * 60,
                                 '=SUM(A1)', '  . ..  '], ids=['traversal', 'device', 'device-extension', 'long', 'formula', 'dots'])
def test_project_name_safe_cross_platform_without_changing_project(client, tmp_path, name):
    project = create_project(client, name=name)
    before = stable_core(client)
    result, content = exported(client, project)
    for filename in [result['zip_name'], result['excel_name']]:
        assert not set(filename) & set('<>:"/\\|?*')
        assert not filename.startswith((' ', '.')) and not filename.endswith((' ', '.'))
        assert filename.split('.', 1)[0].upper() not in {'CON', 'PRN', 'AUX', 'NUL', 'COM1', 'LPT9'}
        assert len(filename.encode('utf-8')) <= 240
    unpack_and_check(client, project, result, content, tmp_path / 'unpacked')
    assert stable_core(client) == before


def test_original_filename_never_controls_member_path_or_executes(client, tmp_path):
    project = create_project(client)
    content = b'raise RuntimeError("uploaded source MUST NOT execute")\n'
    response = submit(client, project, filename='../../outside.py', content=content)
    assert response.status_code == 201
    result, data = exported(client, project)
    assert result['files'][0]['zip_filename'] == '001_张三_20260916.py'
    unpack_and_check(client, project, result, data, tmp_path / 'unpacked')


@pytest.mark.parametrize('unsafe', ['../outside.py', '/absolute.py', 'C:\\outside.py', 'bad\u0001.py'])
def test_corrupt_legacy_normalized_path_cannot_escape_package(client, tmp_path, unsafe):
    project = create_project(client)
    assert submit(client, project).status_code == 201
    with client.app.state.db.connect() as conn:
        conn.execute('UPDATE submissions SET normalized_filename=? WHERE project_id=?', (unsafe, project['id']))
    before = stable_core(client)
    response = client.get(f"/api/admin/projects/{project['id']}/exports/preview")
    if response.status_code == 409:
        assert_no_exports(client)
    else:
        assert response.status_code == 200, response.text
        result, content = exported(client, project, response.json())
        unpack_and_check(client, project, result, content, tmp_path / 'unpacked')
    assert stable_core(client) == before


def test_snapshot_roster_and_literal_formula_values_exported_safely(client, tmp_path):
    # 名单导入允许以 = 开头的纯文本，导出不能将它重新解释为公式。
    book = openpyxl.Workbook()
    book.active.append(['学号', '姓名'])
    book.active.append(['001', '=HYPERLINK("https://example.test","name")'])
    book.active['B2'].data_type = 's'
    book.active.append(['002', '未提交同学'])
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    imported = upload(client, buffer.getvalue())
    assert imported.status_code == 201, imported.text
    project = create_project(client, table=imported.json(), naming_tokens=['日期'])
    response = submit(client, project, fields={'学号': '001', '姓名': '=HYPERLINK("https://example.test","name")', '日期': '=1+1'})
    assert response.status_code == 201, response.text
    with client.app.state.db.connect() as conn:
        conn.execute("UPDATE students SET name='当前名单改名',active=0 WHERE course_table_id=?", (project['course_table_id'],))
        conn.execute("INSERT INTO students(id,workspace_id,course_table_id,stable_key,student_no,name) SELECT 'later',workspace_id,id,'later','003','后来加入' FROM course_tables WHERE id=?", (project['course_table_id'],))
    before = stable_core(client)
    result, content = exported(client, project)
    rows = unpack_and_check(client, project, result, content, tmp_path / 'unpacked')
    assert [row['学号'] for row in rows] == ['001', '002']
    assert rows[0]['姓名'] == '=HYPERLINK("https://example.test","name")'
    assert rows[0]['规范文件名'] == '=1+1.py'
    assert rows[1]['姓名'] == '未提交同学' and rows[1]['提交状态'] == '未提交'
    assert stable_core(client) == before


def test_preview_then_submission_requires_refresh_without_any_export(client):
    project = create_project(client)
    original = preview(client, project)
    assert submit(client, project).status_code == 201
    before = stable_core(client)
    response = generate(client, project, original)
    assert response.status_code == 409, response.text
    assert_no_exports(client)
    current = preview(client, project)
    assert current['snapshot_id'] != original['snapshot_id'] and current['submitted_count'] == 1
    assert generate(client, project, current).status_code in (200, 201)
    assert stable_core(client) == before


def test_preview_then_close_requires_formal_preview(client):
    project = create_project(client)
    original = preview(client, project)
    assert client.patch(f"/api/admin/projects/{project['id']}", json={'status': 'closed'}).status_code == 200
    assert generate(client, project, original).status_code == 409
    closed = preview(client, project)
    assert closed['mode'] == 'formal' and closed['snapshot_id'] != original['snapshot_id']
    assert generate(client, project, closed).status_code in (200, 201)


def test_auth_project_scope_missing_routes_and_no_public_export(client):
    project = create_project(client)
    result, _ = exported(client, project)
    other = create_project(client, assignment='第三周')
    base = f"/api/admin/projects/{project['id']}/exports"
    for headers in [{'Authorization': ''}, {'Authorization': 'Bearer invalid'}]:
        assert client.get(base + '/preview', headers=headers).status_code == 401
        assert client.post(base, headers=headers, json={'snapshot_id': result['snapshot_id']}).status_code == 401
        assert client.get(base + f"/{result['export_id']}/file", headers=headers).status_code == 401
    for project_id, export_id in [('missing', result['export_id']), (project['id'], 'missing'), (other['id'], result['export_id'])]:
        assert client.get(f'/api/admin/projects/{project_id}/exports/{export_id}/file').status_code == 404
    assert client.get('/api/admin/projects/missing/exports/preview').status_code == 404
    assert client.post('/api/admin/projects/missing/exports', json={'snapshot_id': result['snapshot_id']}).status_code == 404
    for suffix in ['/exports/preview', f"/exports/{result['export_id']}/file"]:
        assert client.get('/api/public/projects/' + project['public_token'] + suffix, headers={'Authorization': ''}).status_code == 404
    assert 'storage_name' not in result and 'storage_path' not in result


def test_concurrent_generation_reuses_one_record_and_complete_zip(client, tmp_path):
    project = create_project(client)
    assert submit(client, project).status_code == 201
    current = preview(client, project)
    before = stable_core(client)
    with ThreadPoolExecutor(max_workers=3) as pool:
        responses = list(pool.map(lambda _: generate(client, project, current), range(3)))
    assert all(response.status_code in (200, 201) for response in responses)
    assert len({response.json()['export_id'] for response in responses}) == 1
    records, files, objects, tasks, _ = export_state(client)
    assert len(records) == len(files) == 1
    assert len(objects) == len(tasks) == 1
    result, content = exported(client, project, current)
    unpack_and_check(client, project, result, content, tmp_path / 'unpacked')
    assert stable_core(client) == before


def test_closed_regeneration_is_byte_identical_even_without_cached_record(client, tmp_path):
    project = create_project(client)
    assert submit(client, project).status_code == 201
    assert client.patch(f"/api/admin/projects/{project['id']}", json={'status': 'closed'}).status_code == 200
    current = preview(client, project)
    before = stable_core(client)
    first, first_content = exported(client, project, current)
    assert first['mode'] == 'formal'
    with client.app.state.db.connect() as conn:
        conn.execute('DELETE FROM project_exports WHERE project_id=?', (project['id'],))
    # 强制重新构建，避免幂等缓存掩盖 ZIP/XLSX 时间戳导致的非确定性。
    time.sleep(2.1)
    second, second_content = exported(client, project, current)
    assert first['export_id'] != second['export_id']
    assert first['sha256'] == second['sha256'] and first_content == second_content
    unpack_and_check(client, project, second, second_content, tmp_path / 'unpacked')
    assert stable_core(client) == before


def test_restart_keeps_export_download_and_same_snapshot(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as first:
        project = create_project(first)
        result, content = exported(first, project)
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as restarted:
        repeated, data = exported(restarted, project)
        assert repeated['export_id'] == result['export_id'] and data == content


def test_missing_student_object_does_not_leave_record_or_partial_package(client):
    project = create_project(client)
    assert submit(client, project).status_code == 201
    assert submit(client, project, fields={'学号': '002', '姓名': '李四', '日期': '20260916'}, content=b'second file').status_code == 201
    current = preview(client, project)
    student_id = next(row['student_id'] for row in project['roster_snapshot'] if row['student_no'] == '002')
    row = next(row for row in submission_rows(client, project) if row['student_id'] == student_id)
    client.app.state.storage.delete(row['storage_path'])
    before = stable_core(client), export_state(client)
    without_raising = TestClient(client.app, headers=HEADERS, raise_server_exceptions=False)
    try:
        response = generate(without_raising, project, current)
        assert response.status_code == 404, response.text
    finally:
        without_raising.close()
    assert (stable_core(client), export_state(client)) == before


def test_excel_generation_failure_leaves_all_data_and_export_state_unchanged(client, monkeypatch):
    from app import exporter
    project = create_project(client)
    current = preview(client, project)
    before = stable_core(client), export_state(client)

    def fail_report(*args, **kwargs):
        raise OSError('injected report generation failure')

    monkeypatch.setattr(exporter, 'build_report_workbook', fail_report)
    without_raising = TestClient(client.app, headers=HEADERS, raise_server_exceptions=False)
    try:
        assert generate(without_raising, project, current).status_code == 500
    finally:
        without_raising.close()
    assert (stable_core(client), export_state(client)) == before


def test_export_sqlite_insert_failure_rolls_back_completed_file(client):
    project = create_project(client)
    assert submit(client, project).status_code == 201
    current = preview(client, project)
    before = stable_core(client), export_state(client)
    with client.app.state.db.connect() as conn:
        conn.execute("CREATE TRIGGER reject_export BEFORE INSERT ON project_exports BEGIN SELECT RAISE(ABORT, 'injected export failure'); END")
    without_raising = TestClient(client.app, headers=HEADERS, raise_server_exceptions=False)
    try:
        assert generate(without_raising, project, current).status_code == 500
    finally:
        without_raising.close()
    assert (stable_core(client), export_state(client)) == before


def test_export_sqlite_commit_failure_rolls_back_record_and_completed_file(client):
    project = create_project(client)
    current = preview(client, project)
    before = stable_core(client), export_state(client)
    with client.app.state.db.connect() as conn:
        # 延迟外键让 INSERT 成功而 COMMIT 失败，覆盖事务退出阶段的真实 SQLite 故障。
        conn.execute('CREATE TABLE commit_fault(project_id TEXT REFERENCES projects(id) DEFERRABLE INITIALLY DEFERRED)')
        conn.execute("CREATE TRIGGER fail_export_commit AFTER INSERT ON project_exports BEGIN INSERT INTO commit_fault VALUES ('missing-project'); END")
    without_raising = TestClient(client.app, headers=HEADERS, raise_server_exceptions=False)
    try:
        assert generate(without_raising, project, current).status_code == 500
    finally:
        without_raising.close()
    assert (stable_core(client), export_state(client)) == before
    with client.app.state.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM commit_fault').fetchone()[0] == 0


@pytest.mark.parametrize('point', ['partial-write', 'rename'])
@pytest.mark.parametrize('with_previous', [False, True], ids=['first-package', 'keep-previous-package'])
def test_export_disk_failure_cleans_new_files_and_preserves_previous_package(client, monkeypatch, point, with_previous):
    from app import exporter
    project = create_project(client)
    assert submit(client, project, content=b'first accepted file').status_code == 201
    if with_previous:
        exported(client, project)
        assert submit(client, project, content=b'latest accepted file').status_code == 201
    current = preview(client, project)
    before = stable_core(client), export_state(client)
    if point == 'partial-write':
        def fail_write(path, *args, **kwargs):
            path.write_bytes(b'PK partial archive bytes')
            raise OSError('injected partial export disk failure')
        monkeypatch.setattr(exporter, 'write_archive', fail_write)
    else:
        def fail_rename(*args, **kwargs):
            raise OSError('injected export rename failure')
        monkeypatch.setattr(exporter.os, 'replace', fail_rename)
    without_raising = TestClient(client.app, headers=HEADERS, raise_server_exceptions=False)
    try:
        assert generate(without_raising, project, current).status_code == 500
    finally:
        without_raising.close()
    assert (stable_core(client), export_state(client)) == before
