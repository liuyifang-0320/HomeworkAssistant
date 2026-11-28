"""04A 部署前硬化：可信代理、班级 NAT 并发、配置与只读健康检查。"""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.runtime import client_ip, trusted_proxy_networks
from test_foundation import TOKEN, HEADERS, workbook, upload
from test_stage03b import current_key, workbook_rows
from test_stage03c import create_project, submit, submission_rows
from test_stage03e import frontend_build


@pytest.fixture(autouse=True)
def isolated_deployment_environment(monkeypatch):
    for key in ['APP_ENV', 'PUBLIC_BASE_URL', 'TRUSTED_PROXY_CIDRS',
                'PUBLIC_RATE_LIMIT', 'PUBLIC_GET_RATE_LIMIT', 'PUBLIC_POST_RATE_LIMIT',
                'PUBLIC_RATE_WINDOW_SECONDS']:
        monkeypatch.delenv(key, raising=False)


def scope(peer, forwarded=None, extra=()):
    return {'client': (peer, 1234) if peer else None,
            'headers': ([] if forwarded is None else [(b'x-forwarded-for', forwarded.encode('ascii'))]) + list(extra)}


@pytest.mark.parametrize('peer,forwarded,trusted,expected', [
    ('203.0.113.9', '198.51.100.1', '', '203.0.113.9'),
    ('203.0.113.9', '198.51.100.1', '127.0.0.1/32', '203.0.113.9'),
    ('127.0.0.1', '198.51.100.1', '127.0.0.1/32', '198.51.100.1'),
    ('127.0.0.1', '192.0.2.66, 198.51.100.1', '127.0.0.1/32', '198.51.100.1'),
    ('127.0.0.1', '192.0.2.66, 198.51.100.1, 10.10.0.4', '127.0.0.1/32,10.10.0.0/24', '198.51.100.1'),
    ('::1', '2001:db8::45', '::1/128', '2001:db8::45'),
    ('::ffff:127.0.0.1', '198.51.100.1', '127.0.0.1/32', '198.51.100.1'),
    ('127.0.0.1', None, '127.0.0.1/32', '127.0.0.1'),
    ('127.0.0.1', 'unknown, 198.51.100.1', '127.0.0.1/32', '127.0.0.1'),
    ('127.0.0.1', '198.51.100.1:999', '127.0.0.1/32', '127.0.0.1'),
    ('127.0.0.1', 'fe80::1%eth0', '127.0.0.1/32', '127.0.0.1'),
    ('127.0.0.1', '198.51.100.1,', '127.0.0.1/32', '127.0.0.1'),
    (None, '198.51.100.1', '127.0.0.1/32', 'unknown'),
])
def test_client_ip_trust_boundary(peer, forwarded, trusted, expected):
    assert client_ip(scope(peer, forwarded), trusted_proxy_networks(trusted)) == expected


def test_duplicate_header_order_and_forwarded_header_limit():
    networks = trusted_proxy_networks('127.0.0.1/32')
    assert client_ip(scope('127.0.0.1', '192.0.2.10', [(b'x-forwarded-for', b'198.51.100.1')]), networks) == '198.51.100.1'
    assert client_ip(scope('127.0.0.1', extra=[(b'x-real-ip', b'192.0.2.10'), (b'forwarded', b'for=192.0.2.10')]), networks) == '127.0.0.1'
    for header in ['198.51.100.1,' * 33 + '198.51.100.1', '1' * 2049]:
        assert client_ip(scope('127.0.0.1', header), networks) == '127.0.0.1'


@pytest.mark.parametrize('value', ['bad-hostname', '10.0.0.0/99', '127.0.0.1,', ',127.0.0.1', '1.2.3.4:8000'])
def test_invalid_proxy_configuration_stops_before_database_write(tmp_path, value):
    with pytest.raises(RuntimeError, match='TRUSTED_PROXY_CIDRS 配置无效') as error:
        with TestClient(create_app(tmp_path, TOKEN, trusted_proxy_cidrs=value)):
            pass
    assert value not in str(error.value)
    assert not (tmp_path / 'app.sqlite3').exists()


@pytest.mark.parametrize('peer,trusted,expected', [
    ('203.0.113.1', '127.0.0.1/32', [404, 404, 429]),
    ('127.0.0.1', '', [404, 404, 429]),
    ('127.0.0.1', '127.0.0.1/32', [404, 404, 404]),
])
def test_real_requests_use_only_trusted_forwarded_ips(tmp_path, peer, trusted, expected):
    with TestClient(create_app(tmp_path, TOKEN, trusted_proxy_cidrs=trusted,
                               public_get_rate_limit=2), client=(peer, 1234)) as client:
        statuses = [client.get('/api/public/projects/unknown', headers={'X-Forwarded-For': f'198.51.100.{index}'}).status_code
                    for index in range(1, 4)]
        assert statuses == expected


def test_read_write_and_project_buckets_are_independent_and_abuse_rejected(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN, public_get_rate_limit=2,
                               public_post_rate_limit=3), client=('198.51.100.1', 1)) as client:
        first = '/api/public/projects/project-A'
        assert [client.get(first).status_code for _ in range(3)] == [404, 404, 429]
        responses = [client.post(first + '/submissions') for _ in range(4)]
        assert [response.status_code for response in responses] == [422, 422, 422, 429]
        assert responses[-1].headers['retry-after'] == '60'
        assert client.get(first + '/receipts/changed-id').status_code == 429
        assert client.get('/api/public/projects/project-B').status_code == 404
        assert client.post('/api/public/projects/project-B/submissions').status_code == 422
        assert client.get('/api/health').status_code == 200


@pytest.mark.parametrize('name', ['PUBLIC_GET_RATE_LIMIT', 'PUBLIC_POST_RATE_LIMIT'])
def test_invalid_new_rate_configuration_fails_fast(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, '0')
    with pytest.raises(RuntimeError, match=name):
        with TestClient(create_app(tmp_path, TOKEN)):
            pass


def test_sixty_students_behind_one_nat_open_and_submit_real_excel(tmp_path):
    roster = [['学号', '姓名', '班级', '第一周']] + [
        [f'{index:03}', f'学生{index:02}', '共享校园 NAT', '✓' if index == 1 else None] for index in range(1, 61)]
    original = workbook(roster)
    with TestClient(create_app(tmp_path, TOKEN, trusted_proxy_cidrs='127.0.0.1/32'),
                    headers={**HEADERS, 'X-Forwarded-For': '198.51.100.60'}, client=('127.0.0.1', 54321)) as client:
        imported = upload(client, original).json()
        project = create_project(client, table=imported, assignment='并发作业')
        first_excel = client.app.state.storage.read(current_key(client, imported['id']))
        barrier = threading.Barrier(60)
        started = time.monotonic()

        def student(index):
            barrier.wait(timeout=30)
            opened = client.get('/api/public/projects/' + project['public_token'])
            response = submit(client, project, fields={'学号': f'{index:03}', '姓名': f'学生{index:02}', '日期': '20260925'},
                              content=f'print("student {index}")\n'.encode())
            receipt = client.get('/api/public/projects/' + project['public_token'] + '/receipts/' + response.json().get('receipt_token', 'missing'))
            return opened.status_code, response.status_code, receipt.status_code

        with ThreadPoolExecutor(max_workers=60) as pool:
            responses = list(pool.map(student, range(1, 61)))
        assert responses == [(200, 201, 200)] * 60, responses
        rows = submission_rows(client, project)
        assert len(rows) == 60 and len({row['student_id'] for row in rows}) == 60
        assert all(row['version_no'] == 1 and row['active_version'] == 1 for row in rows)
        for row in rows:
            index = int(json.loads(row['metadata_json'])['学号'])
            assert client.app.state.storage.read(row['storage_path']) == f'print("student {index}")\n'.encode()
        final_excel = client.app.state.storage.read(current_key(client, imported['id']))
        final_rows = workbook_rows(final_excel)
        assert final_rows == [roster[0] + ['并发作业']] + [row + ['✓'] for row in roster[1:]]
        assert sha256(final_excel).digest() != sha256(first_excel).digest()
        assert len(client.get('/api/admin/projects/' + project['id']).json()['submissions']) == 60
        stats = client.get('/api/admin/storage').json()
        assert stats['student_upload_bytes'] == sum(len(f'print("student {index}")\n'.encode()) for index in range(1, 61))
        # 同一项目+NAT 的剩余 POST 预算也有上限，无效提交仍计数，攻击不能免费绕过。
        abuse = [client.post('/api/public/projects/' + project['public_token'] + '/submissions').status_code for _ in range(61)]
        assert abuse == [422] * 60 + [429]
        print(json.dumps({'stage04a_nat': {'students': 60, 'same_nat_ip': True, 'get_200': 120,
                          'post_201': 60, 'normal_429': 0, 'abuse_429': 1, 'excel_marks': 60,
                          'active_submissions': len(rows), 'seconds': round(time.monotonic() - started, 3),
                          'final_excel_sha256': sha256(final_excel).hexdigest()}}, ensure_ascii=False))


@pytest.mark.parametrize('origin', [None, '', 'http://localhost:8000', 'http://school.example'])
def test_production_requires_https_before_writing_data(tmp_path, frontend_build, origin):
    root = tmp_path / 'data'
    with pytest.raises(RuntimeError, match='正式环境 PUBLIC_BASE_URL'):
        with TestClient(create_app(root, TOKEN, app_env='production', public_base_url=origin, frontend_dist=frontend_build)):
            pass
    assert not root.exists()


def test_production_requires_frontend_and_preserves_admin_strength(tmp_path):
    for token in ['', 'x' * 31]:
        with pytest.raises(RuntimeError, match='ADMIN_TOKEN'):
            with TestClient(create_app(tmp_path, token, app_env='production', public_base_url='https://school.example')):
                pass
    with pytest.raises(RuntimeError, match='APP_FRONTEND_DIST 配置无效'):
        with TestClient(create_app(tmp_path, TOKEN, app_env='production', public_base_url='https://school.example', frontend_dist=tmp_path / 'missing')):
            pass


def test_production_health_checks_are_read_only_and_do_not_expose_secrets(tmp_path, frontend_build):
    with TestClient(create_app(tmp_path / 'data', TOKEN, app_env='production',
                               public_base_url='https://school.example', frontend_dist=frontend_build)) as client:
        def persistent_files():
            # SQLite 的 mode=ro 读取仍可能创建 WAL/SHM 锁协调文件；它们不属于业务数据写入。
            return {str(path): path.read_bytes() for path in (tmp_path / 'data').rglob('*')
                    if path.is_file() and path.name not in {'app.sqlite3-wal', 'app.sqlite3-shm'}}

        before = persistent_files()
        response = client.get('/api/health')
        assert response.status_code == 200
        assert response.json() == {'status': 'ok', 'stage': '04A', 'checks': {'database': True, 'storage': True, 'frontend': True}}
        for private in [TOKEN, str(tmp_path), 'school.example', 'app.sqlite3']:
            assert private not in response.text
        assert persistent_files() == before
        assert list(client.app.state.storage.root.iterdir()) == []
        assert list((tmp_path / 'data' / 'exports').iterdir()) == []


def test_health_frontend_disappearance_and_database_failure_return_503(tmp_path, frontend_build):
    with TestClient(create_app(tmp_path / 'data', TOKEN, frontend_dist=frontend_build)) as client:
        (frontend_build / 'index.html').unlink()
        response = client.get('/api/health')
        assert response.status_code == 503 and response.json()['checks']['frontend'] is False
        original_db = client.app.state.db.path
        client.app.state.db.path = tmp_path / 'not-created.sqlite3'
        response = client.get('/api/health')
        assert response.status_code == 503 and response.json()['checks']['database'] is False
        assert not client.app.state.db.path.exists()
        assert original_db.exists()
        client.app.state.storage.root.rmdir()
        assert client.get('/api/health').json()['checks']['storage'] is False


def test_failed_storage_write_probe_stops_startup_without_echoing_path(tmp_path, monkeypatch):
    def fail_probe(_):
        raise PermissionError(str(tmp_path / 'secret-dir'))
    monkeypatch.setattr('app.main.storage_write_probe', fail_probe)
    with pytest.raises(RuntimeError, match='目录无法写入') as error:
        with TestClient(create_app(tmp_path, TOKEN)):
            pass
    assert str(tmp_path) not in str(error.value)
