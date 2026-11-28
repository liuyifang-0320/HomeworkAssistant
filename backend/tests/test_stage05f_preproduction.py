"""Stage05F 显式本机预生产边界；所有对象均为独立临时合成数据。"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import ssl
import sys
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import pytest

from app.main import create_app
from app.auth import digest
from app.preproduction import (prepare_profile, load_profile, validate_profile, worker_lock,
                               single_worker_settings, MARKER, PreproductionBoundaryMiddleware)
from app.runtime import client_ip, trusted_proxy_networks
from app.storage import FileSystemStorage

ORIGIN = 'https://127.0.0.1'


@pytest.fixture(autouse=True)
def clean_runtime_environment(monkeypatch):
    for name in ('APP_ENV', 'APP_STORAGE_DIR', 'PUBLIC_BASE_URL', 'TRUSTED_PROXY_CIDRS',
                 'WEB_CONCURRENCY', 'UVICORN_WORKERS', 'GUNICORN_CMD_ARGS', 'PUBLIC_RATE_LIMIT'):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def profile(tmp_path):
    return prepare_profile(tmp_path / 'stage05f-boundary', origin=ORIGIN)


def factory(profile, **kwargs):
    options = dict(app_env='preproduction', auth_enabled=True, operations_enabled=True,
                   registration_enabled=False, auth_origin=profile['origin'], auth_cookie_secure=True,
                   public_base_url=profile['origin'], preproduction_profile=profile)
    return create_app(Path(profile['data_root']), **{**options, **kwargs})


def browser(app, *, origin=ORIGIN, peer='127.0.0.1'):
    return TestClient(app, base_url=origin, client=(peer, 50123))


def test_profile_explicit_gate_secure_cookie_and_no_legacy_workspace(profile):
    app = factory(profile)
    with browser(app) as client:
        config = client.get('/api/config')
        assert config.status_code == 200
        assert config.json()['registration_enabled'] is False
        assert config.json()['auth_enabled'] is True
        response = client.get('/api/auth/csrf')
        cookie = response.headers['set-cookie']
        assert response.status_code == 200
        assert '__Host-szy_preauth=' in cookie
        assert 'Secure' in cookie and 'HttpOnly' in cookie and 'SameSite=lax' in cookie and 'Path=/' in cookie
        assert 'Domain=' not in cookie
        assert response.headers['strict-transport-security'] == 'max-age=300'
        with app.state.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
            assert conn.execute('SELECT version FROM schema_version').fetchone()[0] == 10


@pytest.mark.parametrize('overrides', [
    {'registration_enabled': True}, {'auth_enabled': False}, {'operations_enabled': False},
    {'auth_cookie_secure': False}, {'auth_origin': 'http://127.0.0.1'},
    {'public_base_url': 'https://example.test'}, {'trusted_proxy_cidrs': '127.0.0.0/8'},
    {'admin_credentials': {'x': object()}}, {'storage': object()}, {'preproduction_profile': None},
])
def test_profile_rejects_unsafe_launch_settings(profile, overrides):
    with pytest.raises((RuntimeError, ValueError)):
        factory(profile, **overrides)
    assert not (Path(profile['data_root']) / 'app.sqlite3').exists()


def test_profile_cannot_be_applied_to_development_or_production(profile):
    for environment in ('development', 'production'):
        with pytest.raises(RuntimeError, match='profile'):
            factory(profile, app_env=environment)


def test_production_auth_still_refuses_before_database_creation(tmp_path):
    root = tmp_path / 'production-refusal'
    app = create_app(root, auth_enabled=True, operations_enabled=True, app_env='production',
                     auth_origin=ORIGIN, public_base_url='https://example.test')
    with pytest.raises(RuntimeError, match='禁止生产启用'):
        with browser(app):
            pass
    assert not (root / 'app.sqlite3').exists()


@pytest.mark.parametrize('origin', ['http://127.0.0.1:18443', 'https://localhost:18443',
                                  'https://example.test', 'https://127.0.0.1/path',
                                  'https://127.0.0.1:443', 'https://[::1]:18443'])
def test_profile_requires_fixed_canonical_numeric_https_loopback(tmp_path, origin):
    with pytest.raises(RuntimeError):
        prepare_profile(tmp_path / 'stage05f-origin', origin=origin)
    assert not (tmp_path / 'stage05f-origin').exists()


def test_marker_is_not_a_way_to_label_existing_runtime_as_synthetic(tmp_path):
    existing = tmp_path / 'stage05f-existing'
    existing.mkdir()
    with pytest.raises(FileExistsError):
        prepare_profile(existing)
    with pytest.raises(RuntimeError):
        prepare_profile(tmp_path / 'old-production')
    assert not (existing / MARKER).exists()


def test_marker_changed_or_outside_storage_is_rejected_before_start(profile, monkeypatch):
    root = Path(profile['root'])
    monkeypatch.setenv('APP_STORAGE_DIR', str(root.parent / 'old-files'))
    with pytest.raises(RuntimeError, match='文件目录'):
        factory(profile)
    monkeypatch.delenv('APP_STORAGE_DIR')
    marker = json.loads((root / MARKER).read_text(encoding='utf-8'))
    marker['production'] = True
    (root / MARKER).write_text(json.dumps(marker), encoding='utf-8')
    with pytest.raises(RuntimeError, match='标记内容'):
        factory(profile)


def test_database_hardlink_rejected_before_any_sqlite_write(profile, tmp_path):
    source = tmp_path / 'do-not-touch.sqlite3'
    source.write_bytes(b'not a synthetic database')
    root = Path(profile['data_root'])
    root.mkdir()
    os.link(source, root / 'app.sqlite3')
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    with pytest.raises(RuntimeError, match='单链接'):
        factory(profile)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before


def test_two_apps_cannot_share_one_process_quota_or_worker_lock(profile):
    first, second = factory(profile), factory(profile)
    with browser(first):
        with pytest.raises(RuntimeError, match='已有 worker'):
            with browser(second):
                pass
    # 无需删锁文件：退出或崩溃释放 OS 锁，允许后续正常重启。
    with browser(second) as client:
        assert client.get('/api/config').status_code == 200


@pytest.mark.parametrize('environ,argv', [
    ({'WEB_CONCURRENCY': '2'}, []), ({'UVICORN_WORKERS': '4'}, []),
    ({'GUNICORN_CMD_ARGS': '--workers 1'}, []), ({}, ['uvicorn', '--workers', '2']),
    ({}, ['uvicorn', '--workers=2']), ({}, ['uvicorn', '-w4']), ({}, ['uvicorn', '--reload']),
])
def test_all_obvious_multiworker_entry_paths_refuse(environ, argv):
    with pytest.raises(RuntimeError):
        single_worker_settings(environ, argv)


def test_single_worker_flags_are_explicitly_allowed():
    single_worker_settings({'WEB_CONCURRENCY': '1', 'UVICORN_WORKERS': '1'}, ['uvicorn', '--workers', '1'])


@pytest.mark.parametrize('peer,origin,headers,status', [
    ('203.0.113.7', ORIGIN, {'X-Forwarded-For': '127.0.0.1'}, 403),
    ('127.0.0.1', 'http://127.0.0.1', {'X-Forwarded-Proto': 'https'}, 400),
    ('127.0.0.1', ORIGIN, {'Host': 'evil.example'}, 421),
])
def test_socket_scheme_and_host_cannot_be_forged_with_forwarding_headers(profile, peer, origin, headers, status):
    app = factory(profile)
    with browser(app, origin=origin, peer=peer) as client:
        response = client.get('/api/auth/csrf', headers=headers)
        assert response.status_code == status
        assert 'set-cookie' not in response.headers


def test_duplicated_host_rejected_before_reading_a_body(profile):
    read = []
    sent = []
    async def downstream(scope, receive, send):
        raise AssertionError('must not enter parser')
    async def receive():
        read.append(True)
        raise AssertionError('must not read body')
    async def send(message):
        sent.append(message)
    middleware = PreproductionBoundaryMiddleware(downstream, profile=profile)
    asyncio.run(middleware({'type':'http', 'scheme':'https', 'client':('127.0.0.1', 1),
                           'headers':[(b'host',b'127.0.0.1'),(b'host',b'127.0.0.1')]}, receive, send))
    assert sent[0]['status'] == 421 and not read


def test_forged_xff_cannot_reset_local_rate_bucket(profile):
    app = factory(profile, public_get_rate_limit=1)
    with browser(app) as client:
        path = '/api/public/projects/nonexistent'
        assert client.get(path, headers={'X-Forwarded-For': '198.51.100.1'}).status_code == 404
        response = client.get(path, headers={'X-Forwarded-For': '198.51.100.2'})
        assert response.status_code == 429
        assert response.headers['retry-after']


def test_preauth_fixation_and_forged_session_rejected(profile):
    app = factory(profile)
    attacker = 'A' * 43
    with browser(app) as client:
        client.cookies.set('__Host-szy_preauth', attacker, domain='127.0.0.1', path='/')
        response = client.get('/api/auth/csrf')
        assert response.status_code == 200
        issued = client.cookies.get('__Host-szy_preauth')
        assert issued != attacker and len(issued) == 43
        with app.state.db.connect() as conn:
            assert not conn.execute('SELECT 1 FROM auth_preauth WHERE token_hash=?', (digest(attacker),)).fetchone()
            assert conn.execute('SELECT 1 FROM auth_preauth WHERE token_hash=?', (digest(issued),)).fetchone()
        client.cookies.set('__Host-szy_session', attacker, domain='127.0.0.1', path='/')
        assert client.get('/api/auth/me').status_code == 401
        assert client.post('/api/auth/logout', headers={'Origin': 'https://evil.example',
                           'X-CSRF-Token': response.json()['csrf_token']}).status_code == 403


@pytest.mark.parametrize('key', ['../private.bin', 'workspaces/A/../../private.bin',
                                'workspaces/A/C:/private.bin', '/absolute.bin',
                                'workspaces/A/' + 'a'*32 + '.bin/../x'])
def test_managed_object_keys_reject_zip_style_traversal(tmp_path, key):
    storage = FileSystemStorage(tmp_path / 'files')
    with pytest.raises(ValueError):
        storage.put(key, b'synthetic')
    assert list(storage.root.rglob('*')) == []


def test_trusted_proxy_chain_stops_at_first_untrusted_and_malformed_falls_back():
    networks = trusted_proxy_networks('127.0.0.1/32,::1/128')
    scope = {'client': ('127.0.0.1', 123), 'headers': [(b'x-forwarded-for', b'1.2.3.4, 203.0.113.9')]}
    assert client_ip(scope, networks) == '203.0.113.9'
    scope['headers'] = [(b'x-forwarded-for', b'1.2.3.4, malformed')]
    assert client_ip(scope, networks) == '127.0.0.1'
    scope['client'] = ('203.0.113.9', 123)
    scope['headers'] = [(b'x-forwarded-for', b'127.0.0.1')]
    assert client_ip(scope, networks) == '203.0.113.9'


def test_local_certificate_generated_to_files_without_system_trust(profile):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    from run_stage05f import create_local_certificate, build_app
    result = create_local_certificate(profile)
    certificate, key = Path(result['certificate']), Path(result['private_key'])
    assert result['system_trust_modified'] is False
    assert certificate.is_file() and key.is_file()
    assert ssl._ssl._test_decode_cert(str(certificate))['subjectAltName'] == (('IP Address', '127.0.0.1'),)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(certificate), str(key))
    with pytest.raises(FileExistsError):
        create_local_certificate(profile)
    with pytest.raises(RuntimeError):
        build_app(profile['root'], registration_enabled=True)
