"""03E RC 回归：生产托管、公开配置、安全、限流、持久化配额和真实磁盘容量。"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.runtime import PublicRateLimiter, SECURITY_HEADERS
from app.storage import FileSystemStorage
from app import file_objects
from app.db import LEGACY_USER_ID, LEGACY_WORKSPACE_ID
from app.tenancy import TenantContext
from test_foundation import TOKEN, HEADERS, client
from test_stage03c import create_project, submit, submission_rows, persisted_state
from test_stage03d import exported


@pytest.mark.parametrize('configured,expected', [
    (None, None), ('', None), ('https://School.Example/', 'https://school.example'),
    ('http://localhost:8088/', 'http://localhost:8088'),
    ('https://school.example:443', 'https://school.example'),
    ('HTTP://127.0.0.1:80/', 'http://127.0.0.1'),
    ('http://[2001:0db8::1]:8088/', 'http://[2001:db8::1]:8088'),
    ('https://学校.中国/', 'https://xn--48s290a.xn--fiqs8s'),
])
def test_public_base_url_environment_and_normalization(tmp_path, monkeypatch, configured, expected):
    monkeypatch.delenv('PUBLIC_BASE_URL', raising=False)
    if configured is not None:
        monkeypatch.setenv('PUBLIC_BASE_URL', configured)
    with TestClient(create_app(tmp_path, TOKEN)) as app_client:
        response = app_client.get('/api/config')
        assert response.status_code == 200
        assert response.json() == {'public_base_url': expected, 'auth_enabled': False,
                                   'registration_enabled': False}
        assert response.headers['cache-control'] == 'no-store'
        assert app_client.get('/api/health').json() == {
            'status': 'ok', 'stage': '04A', 'checks': {'database': True, 'storage': True, 'frontend': True}}


@pytest.mark.parametrize('configured', [
    'school.example', '//school.example', 'ftp://school.example',
    'https://user:password@school.example', 'https://school.example/path',
    'https://school.example//', 'https://school.example?token=private',
    'https://school.example?', 'https://school.example#',
    ' https://school.example', 'https://school.example\n',
    'https://school.example\\evil', 'https://school.example:0',
    'https://school.example:65536', 'https://school.example:',
    'https://[::1]evil', 'https://%65xample.com', 'https://-bad.example',
])
def test_invalid_public_base_url_stops_startup_without_echoing_value(tmp_path, configured):
    with pytest.raises(RuntimeError, match='PUBLIC_BASE_URL 配置无效') as caught:
        with TestClient(create_app(tmp_path, TOKEN, public_base_url=configured)):
            pass
    assert configured not in str(caught.value)
    assert not (tmp_path / 'app.sqlite3').exists()


@pytest.mark.parametrize('name,value', [
    ('PUBLIC_RATE_LIMIT', '0'), ('PUBLIC_RATE_WINDOW_SECONDS', '-1'),
    ('PROJECT_UPLOAD_LIMIT_BYTES', 'abc'), ('PUBLIC_RATE_LIMIT', '1.5'),
    ('PUBLIC_RATE_WINDOW_SECONDS', '9' * 100), ('PROJECT_UPLOAD_LIMIT_BYTES', ''),
])
def test_invalid_numeric_configuration_is_chinese_startup_error(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name + ' 配置无效'):
        with TestClient(create_app(tmp_path, TOKEN)):
            pass


def test_settings_defaults_and_explicit_overrides(tmp_path, monkeypatch):
    for name in ['PUBLIC_RATE_LIMIT', 'PUBLIC_RATE_WINDOW_SECONDS', 'PROJECT_UPLOAD_LIMIT_BYTES', 'PUBLIC_BASE_URL']:
        monkeypatch.delenv(name, raising=False)
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as app_client:
        assert app_client.app.state.public_get_rate_limiter.limit == 240
        assert app_client.app.state.public_post_rate_limiter.limit == 120
        assert app_client.app.state.public_rate_limiter.window_seconds == 60
        assert app_client.get('/api/admin/storage').json()['project_upload_limit_bytes'] == 1073741824
    monkeypatch.setenv('PUBLIC_BASE_URL', 'invalid')
    with TestClient(create_app(tmp_path, TOKEN, public_base_url='https://school.example/',
                               public_rate_limit=3, public_rate_window_seconds=12,
                               project_upload_limit_bytes=10), headers=HEADERS) as app_client:
        assert app_client.get('/api/config').json() == {'public_base_url': 'https://school.example',
            'auth_enabled': False, 'registration_enabled': False}
        assert app_client.app.state.public_rate_limiter.limit == 3
        assert app_client.app.state.public_rate_limiter.window_seconds == 12
        assert app_client.get('/api/admin/storage').json()['project_upload_limit_bytes'] == 10


@pytest.fixture
def frontend_build(tmp_path):
    dist = tmp_path / 'frontend' / 'dist'
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('<!DOCTYPE html><html><body>RC production</body></html>', encoding='utf-8')
    (dist / 'assets' / 'app-123.js').write_text('window.production=true;', encoding='utf-8')
    (dist / '.env').write_text('PRIVATE_SECRET=must-not-leak', encoding='utf-8')
    (dist.parent / 'private.txt').write_text('OUTSIDE_SECRET', encoding='utf-8')
    return dist


def test_production_spa_assets_and_api_404_are_distinct(tmp_path, frontend_build, monkeypatch):
    monkeypatch.setenv('APP_FRONTEND_DIST', str(frontend_build))
    with TestClient(create_app(tmp_path / 'data', TOKEN)) as app_client:
        for path in ['/', '/admin', '/admin/tables', '/admin/projects/new',
                     '/admin/projects/abc123', '/admin/projects/abc123/share', '/s/public_token-123']:
            response = app_client.get(path)
            assert response.status_code == 200, (path, response.text)
            assert response.content == (frontend_build / 'index.html').read_bytes()
            assert response.headers['content-type'].startswith('text/html')
        assert app_client.head('/admin').content == b''
        assert app_client.get('/assets/app-123.js').content == b'window.production=true;'
        for method in ['GET', 'POST', 'PUT', 'DELETE', 'PATCH']:
            response = app_client.request(method, '/api/unknown')
            assert response.status_code == 404
            assert response.json()['error']['code'] == 'not_found'
        assert app_client.post('/api/config').status_code == 405
        assert app_client.get('/api/admin/storage').status_code == 401


@pytest.mark.parametrize('path', [
    '/.env', '/assets/missing.js', '/assets/missing', '/unknown',
    '/%2e%2e/private.txt', '/admin/%2e%2e/%2e%2e/private.txt',
    '/assets/%5c..%5cprivate.txt', '/C:%5cWindows%5csystem.ini', '/runtime/app.sqlite3',
])
def test_static_path_escape_and_missing_assets_are_not_served(tmp_path, frontend_build, path):
    with TestClient(create_app(tmp_path / 'data', TOKEN, frontend_dist=frontend_build)) as app_client:
        response = app_client.get(path)
        assert response.status_code == 404
        assert 'PRIVATE_SECRET' not in response.text and 'OUTSIDE_SECRET' not in response.text
        assert str(tmp_path) not in response.text


def test_configured_frontend_without_build_fails_clearly(tmp_path):
    with pytest.raises(RuntimeError, match='APP_FRONTEND_DIST 配置无效'):
        with TestClient(create_app(tmp_path / 'data', TOKEN, frontend_dist=tmp_path / 'missing')):
            pass


def test_static_symlink_cannot_escape_dist(tmp_path, frontend_build):
    link = frontend_build / 'assets' / 'leak.txt'
    try:
        link.symlink_to(frontend_build.parent / 'private.txt')
    except OSError:
        pytest.skip('当前 Windows 用户无创建符号链接权限')
    with TestClient(create_app(tmp_path / 'data', TOKEN, frontend_dist=frontend_build)) as app_client:
        assert app_client.get('/assets/leak.txt').status_code == 404


def test_rate_limit_is_shared_across_public_endpoints_and_ignores_forwarded_ips(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN, public_rate_limit=2,
                               public_rate_window_seconds=10), headers=HEADERS) as app_client:
        timer = [100.0]
        app_client.app.state.public_rate_limiter.clock = lambda: timer[0]
        assert app_client.get('/api/public/projects/unknown', headers={'X-Forwarded-For': '1.1.1.1'}).status_code == 404
        assert app_client.get('/api/public/projects/unknown/receipts/none', headers={'X-Forwarded-For': '2.2.2.2'}).status_code == 404
        rejected = app_client.post('/api/public/projects/unknown/submissions', headers={'X-Forwarded-For': '3.3.3.3'})
        assert rejected.status_code == 429
        assert rejected.json()['error']['code'] == 'rate_limited'
        assert rejected.headers['retry-after'] == '10'
        for path in ['/api/health', '/api/config', '/api/admin/projects', '/api/admin/storage']:
            assert app_client.get(path).status_code == 200
        timer[0] = 109.1
        assert app_client.get('/api/public/unknown').headers['retry-after'] == '1'
        timer[0] = 110.0
        assert app_client.get('/api/public/unknown').status_code == 404


def test_limiter_bounded_memory_expiry_and_overflow_does_not_reset_known_ips():
    timer = [100.0]
    limiter = PublicRateLimiter(2, 10, max_clients=3, clock=lambda: timer[0])
    assert limiter.check('known') is None and limiter.check('known') is None
    for peer in ['two', 'three', 'overflow-one', 'overflow-two']:
        assert limiter.check(peer) is None
    for index in range(1000):
        assert limiter.check('spoof-' + str(index)) == 10
    assert len(limiter.clients) == 3
    assert limiter.check('known') == 10
    timer[0] = 111
    assert limiter.check('fresh') is None
    assert len(limiter.clients) == 1


def test_limiter_concurrent_calls_preserve_exact_limit():
    limiter = PublicRateLimiter(7, 60)
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda _: limiter.check('same-peer'), range(50)))
    assert sum(result is None for result in results) == 7
    assert len(limiter.clients) == 1


def test_project_quota_counts_history_accepts_boundary_and_retry_after_restart(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN, project_upload_limit_bytes=6), headers=HEADERS) as app_client:
        project = create_project(app_client)
        first_id = uuid4().hex
        first = submit(app_client, project, content=b'abc', request_id=first_id)
        assert first.status_code == 201
        assert submit(app_client, project, content=b'def').status_code == 201
        assert [row['size_bytes'] for row in submission_rows(app_client, project)] == [3, 3]
        before = persisted_state(app_client, project)
        rejected = submit(app_client, project, content=b'g')
        assert rejected.status_code == 413 and '累计提交容量' in rejected.json()['error']['message']
        assert persisted_state(app_client, project) == before
        assert submit(app_client, project, content=b'abc', request_id=first_id).json() == first.json()
        assert persisted_state(app_client, project) == before
        independent = create_project(app_client, assignment='独立项目')
        assert submit(app_client, independent, content=b'123456').status_code == 201
    with TestClient(create_app(tmp_path, TOKEN, project_upload_limit_bytes=6), headers=HEADERS) as restarted:
        assert submit(restarted, project, content=b'g').status_code == 413
        retry = submit(restarted, project, content=b'abc', request_id=first_id)
        assert retry.status_code == 200 and retry.json() == first.json()
        assert len(submission_rows(restarted, project)) == 2


def test_project_quota_is_checked_inside_serialized_transaction(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN, project_upload_limit_bytes=5), headers=HEADERS) as app_client:
        project = create_project(app_client)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, app_client, project, content=value) for value in [b'aaa', b'bbb']]
            responses = [future.result() for future in futures]
        assert sorted(response.status_code for response in responses) == [201, 413]
        assert len(submission_rows(app_client, project)) == 1
        assert app_client.get('/api/admin/storage').json()['student_upload_bytes'] == 3


def test_failed_submission_does_not_consume_quota(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN, project_upload_limit_bytes=3), headers=HEADERS) as app_client:
        project = create_project(app_client)
        with app_client.app.state.db.connect() as conn:
            conn.execute("CREATE TRIGGER reject_submission BEFORE INSERT ON submissions BEGIN SELECT RAISE(ABORT, 'injected'); END")
        before = persisted_state(app_client, project)
        with pytest.raises(sqlite3.IntegrityError):
            submit(app_client, project, content=b'abc')
        assert persisted_state(app_client, project) == before
        with app_client.app.state.db.connect() as conn:
            conn.execute('DROP TRIGGER reject_submission')
        assert submit(app_client, project, content=b'abc').status_code == 201


def test_size_migration_restores_all_historical_versions_without_deleting_files(tmp_path):
    from app.db import LEGACY_SCHEMA, LEGACY_ADDITIONS, LEGACY_USER_ID, LEGACY_WORKSPACE_ID, LegacyMigrationRequired
    from app.migration import preflight, make_binding, migrate
    from test_foundation import workbook
    source = tmp_path / 'legacy-source'
    storage = FileSystemStorage(source / 'files')
    exports = source / 'exports'
    exports.mkdir()
    excel_key, old_key, latest_key = [uuid4().hex + suffix for suffix in ['.xlsx', '.bin', '.bin']]
    storage.put(excel_key, workbook())
    storage.put(old_key, b'old')
    storage.put(latest_key, b'latest')
    project = {'id': 'legacy-project', 'public_token': 'legacy-project-public-token-preserved'}
    with sqlite3.connect(source / 'app.sqlite3') as conn:
        conn.executescript(LEGACY_SCHEMA)
        for table, columns in LEGACY_ADDITIONS.items():
            for column, declaration in columns.items():
                if column != 'size_bytes':
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')
        conn.execute('UPDATE schema_version SET version=4')
        conn.execute("INSERT INTO course_tables(id,name,active_sheet,storage_key,source_storage_key,created_at,updated_at) VALUES('course','旧课程','Sheet',?,?,'before','before')", (excel_key, excel_key))
        conn.execute("INSERT INTO students(id,course_table_id,stable_key,student_no,name) VALUES('student','course','student','001','张三')")
        conn.execute("INSERT INTO projects(id,name,status,course_table_id,assignment_column_name,deadline,allow_resubmit,allowed_extensions_json,public_token,created_at,updated_at) VALUES(?,'旧作业','active','course','第二周','2026-12-31',1,'[\"py\"]',?,'before','before')", (project['id'], project['public_token']))
        conn.execute("INSERT INTO project_roster_snapshot(project_id,student_id,student_no_snapshot,name_snapshot) VALUES(?,'student','001','张三')", (project['id'],))
        for number, key in [(1, old_key), (2, latest_key)]:
            conn.execute("INSERT INTO submissions(id,project_id,student_id,original_filename,normalized_filename,storage_path,submitted_at,active_version,version_no) VALUES(?,?,'student','x.py','001_张三.py',?,'before',?,?)", ('version-' + str(number), project['id'], key, int(number == 2), number))
    files = {path.name: path.read_bytes() for path in storage.root.iterdir()}
    original_db = (source / 'app.sqlite3').read_bytes()
    with pytest.raises(LegacyMigrationRequired):
        with TestClient(create_app(source, TOKEN)):
            pass
    flags = {'stopped': True, 'isolated_copy': True}
    report = preflight(source / 'app.sqlite3', storage.root, exports, **flags)
    binding = make_binding(report, LEGACY_USER_ID, LEGACY_WORKSPACE_ID, 'synthetic-v4-size-review')
    migration_root = tmp_path / 'migration'
    migrate(source / 'app.sqlite3', storage.root, exports, migration_root, binding, **flags)
    candidate = migration_root / 'candidate'
    assert (source / 'app.sqlite3').read_bytes() == original_db
    assert {path.name: path.read_bytes() for path in storage.root.iterdir()} == files
    with TestClient(create_app(candidate, TOKEN, project_upload_limit_bytes=9), headers=HEADERS) as restarted:
        assert [row['size_bytes'] for row in submission_rows(restarted, project)] == [3, 6]
        assert submit(restarted, project, fields={'学号': '001', '姓名': '张三'}, content=b'x').status_code == 413
        assert {path.name: path.read_bytes() for path in (candidate / 'files').iterdir()} == files
        with restarted.app.state.db.connect() as conn:
            assert conn.execute('SELECT version FROM schema_version').fetchone()[0] == 7


def test_missing_legacy_object_fails_closed_without_private_path_in_error(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS) as app_client:
        project = create_project(app_client)
        assert submit(app_client, project, content=b'old').status_code == 201
        row = submission_rows(app_client, project)[0]
        with app_client.app.state.db.connect() as conn:
            conn.execute('UPDATE submissions SET size_bytes=NULL')
        (tmp_path / 'files' / row['storage_path']).rename(tmp_path / 'preserved-original.bin')
    with pytest.raises(RuntimeError, match='历史提交文件无法读取') as caught:
        with TestClient(create_app(tmp_path, TOKEN)):
            pass
    assert str(tmp_path) not in str(caught.value)
    assert (tmp_path / 'preserved-original.bin').read_bytes() == b'old'


def test_twenty_mb_limit_remains_even_when_project_quota_is_larger(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN, project_upload_limit_bytes=50 * 1024 * 1024), headers=HEADERS) as app_client:
        project = create_project(app_client)
        assert app_client.get('/api/public/projects/' + project['public_token']).json()['max_file_size'] == 20 * 1024 * 1024
        result = submit(app_client, project, content=b'x' * (20 * 1024 * 1024 + 1))
        assert result.status_code == 413 and result.json()['error']['message'] == '文件不能超过 20 MB'
        assert submission_rows(app_client, project) == []


def test_storage_statistics_include_history_orphans_exports_and_external_storage(tmp_path):
    root, object_root = tmp_path / 'data', tmp_path / 'outside-files'
    with TestClient(create_app(root, TOKEN, storage=FileSystemStorage(object_root)), headers=HEADERS) as app_client:
        assert app_client.get('/api/admin/storage', headers={'Authorization': ''}).status_code == 401
        assert app_client.get('/api/admin/storage').json() == {
            'total_bytes': 0, 'student_upload_bytes': 0, 'excel_bytes': 0,
            'export_bytes': 0, 'other_bytes': 0, 'project_upload_limit_bytes': 1073741824}
        project = create_project(app_client)
        assert submit(app_client, project, content=b'old').status_code == 201
        assert submit(app_client, project, content=b'newer').status_code == 201
        result, package = exported(app_client, project)
        context = TenantContext(LEGACY_USER_ID, LEGACY_WORKSPACE_ID)
        # 已归属但不再被业务行引用的对象仍计量；未知物理文件不得混入任意 Workspace。
        with app_client.app.state.db.connect() as conn:
            for extension, kind, content in [('.xlsx', 'managed_excel', b'orphan-excel'),
                                              ('.bin', 'submission', b'orphan-student'),
                                              ('.bin', 'legacy_unclassified', b'pending')]:
                key = file_objects.new_key(context, extension)
                app_client.app.state.storage.put(key, content)
                object_id = file_objects.register(conn, context, key, content, kind, 't')
                if kind == 'legacy_unclassified':
                    conn.execute("UPDATE file_objects SET state='quarantined' WHERE id=?", (object_id,))
        (object_root / 'leftover.tmp').write_bytes(b'pending')
        (root / 'exports' / 'leftover.tmp').write_bytes(b'partial-export')
        (root / 'ignored.log').write_bytes(b'not-managed-file-total')
        before = {str(path): path.read_bytes() for folder in [object_root, root / 'exports']
                  for path in folder.rglob('*') if path.is_file()}
        stats = app_client.get('/api/admin/storage').json()
        assert stats['student_upload_bytes'] == 3 + 5 + len(b'orphan-student')
        assert stats['excel_bytes'] == sum(path.stat().st_size for path in object_root.rglob('*') if path.suffix in {'.xls', '.xlsx'})
        assert stats['export_bytes'] == len(package)
        assert stats['other_bytes'] == len(b'pending')
        assert stats['total_bytes'] == sum(stats[name] for name in ['student_upload_bytes', 'excel_bytes', 'export_bytes', 'other_bytes'])
        assert stats['total_bytes'] == sum(len(content) for content in before.values()) - len(b'pending') - len(b'partial-export')
        assert {str(path): path.read_bytes() for folder in [object_root, root / 'exports']
                for path in folder.rglob('*') if path.is_file()} == before
        assert result['size_bytes'] == len(package)


def test_storage_statistics_do_not_double_count_default_nested_paths(client):
    project = create_project(client)
    assert submit(client, project, content=b'abc').status_code == 201
    exported(client, project)
    root = client.app.state.db.path.parent
    expected = sum(path.stat().st_size for folder in [root / 'files', root / 'exports'] for path in folder.rglob('*') if path.is_file())
    assert client.get('/api/admin/storage').json()['total_bytes'] == expected


def test_security_headers_cover_success_errors_static_and_rate_limit(tmp_path, frontend_build):
    with TestClient(create_app(tmp_path / 'data', TOKEN, frontend_dist=frontend_build,
                               public_rate_limit=1)) as app_client:
        paths = ['/admin', '/assets/app-123.js', '/api/health', '/api/config',
                 '/api/admin/storage', '/api/does-not-exist', '/api/public/none', '/api/public/none']
        for path in paths:
            response = app_client.get(path)
            for name, value in SECURITY_HEADERS.items():
                assert response.headers[name] == value
        assert response.status_code == 429
        assert "img-src 'self' data: blob:" in response.headers['content-security-policy']


def test_public_internal_failure_hides_absolute_paths_and_sqlite_stack(tmp_path, monkeypatch):
    with TestClient(create_app(tmp_path, TOKEN), headers=HEADERS, raise_server_exceptions=False) as app_client:
        project = create_project(app_client)
        def fail_read(key):
            raise sqlite3.OperationalError(str(tmp_path / 'private.sqlite3') + ': secret SQL traceback')
        monkeypatch.setattr(app_client.app.state.storage, 'read', fail_read)
        response = submit(app_client, project)
        assert response.status_code == 500
        assert response.json() == {'error': {'code': 'internal_error', 'message': '服务暂时不可用，请稍后重试'}}
        for private in ['private.sqlite3', 'traceback', 'OperationalError', str(tmp_path), TOKEN]:
            assert private not in response.text
        for name, value in SECURITY_HEADERS.items():
            assert response.headers[name] == value
        assert submission_rows(app_client, project) == []
