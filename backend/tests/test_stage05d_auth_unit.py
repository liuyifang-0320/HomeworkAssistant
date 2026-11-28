"""认证 schema 准备和故障发布边界；全部使用全新合成数据库。"""
from hashlib import sha256
from pathlib import Path
import sqlite3
import os
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.auth import AuthError, PasswordManager, csrf_for, normalize_email
from app.auth_schema import prepare_auth_database
from app.db import Database
from test_stage05d_security import (CONSENT, PASSWORD, environment, request_registration,
                                    last_mail, register, login, require)


def source_database(tmp_path):
    source = tmp_path / 'source' / 'app.sqlite3'
    Database(source).initialize()
    return source


def test_auth_schema_only_prepares_new_offline_copy_without_claiming_legacy(tmp_path):
    source = source_database(tmp_path)
    before = sha256(source.read_bytes()).hexdigest()
    target = tmp_path / 'candidate' / 'app.sqlite3'
    result = prepare_auth_database(source, target, stopped=True, isolated_copy=True)
    assert result['legacy_claimed'] is False and result['schema_version'] == 8
    assert sha256(source.read_bytes()).hexdigest() == before
    Database(source).initialize()
    Database(target, auth_method='email', auth_enabled=True).initialize()
    with Database(target, auth_method='email', auth_enabled=True).connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_accounts').fetchone()[0] == 0
        assert conn.execute('SELECT owner_user_id FROM workspaces').fetchone()[0] == 'legacy-admin'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    with pytest.raises(RuntimeError):
        Database(target).initialize()


@pytest.mark.parametrize('flags', [{}, {'stopped': True}, {'isolated_copy': True}])
def test_auth_prepare_requires_both_explicit_offline_flags(tmp_path, flags):
    source = source_database(tmp_path)
    target = tmp_path / 'candidate' / 'app.sqlite3'
    with pytest.raises(ValueError):
        prepare_auth_database(source, target, **flags)
    assert not target.exists()


@pytest.mark.parametrize('target_kind', ['source', 'same-directory', 'inside-source', 'existing'])
def test_auth_prepare_rejects_overlap_and_overwrite(tmp_path, target_kind):
    source = source_database(tmp_path)
    target = {'source': source, 'same-directory': source.parent / 'other.sqlite3',
              'inside-source': source.parent / 'nested' / 'app.sqlite3',
              'existing': tmp_path / 'candidate' / 'app.sqlite3'}[target_kind]
    if target_kind == 'existing':
        target.parent.mkdir()
        target.write_bytes(b'controlled existing file')
    before = sha256(source.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        prepare_auth_database(source, target, stopped=True, isolated_copy=True)
    assert sha256(source.read_bytes()).hexdigest() == before


@pytest.mark.parametrize('sidecar', ['-wal', '-shm', '-journal'])
def test_auth_prepare_rejects_all_sidecars_even_empty(tmp_path, sidecar):
    source = source_database(tmp_path)
    Path(str(source) + sidecar).write_bytes(b'')
    target = tmp_path / 'candidate' / 'app.sqlite3'
    with pytest.raises(ValueError):
        prepare_auth_database(source, target, stopped=True, isolated_copy=True)
    assert not target.exists()


def test_auth_prepare_rejects_unknown_source_schema_before_target_publication(tmp_path):
    source = source_database(tmp_path)
    with sqlite3.connect(source) as conn:
        conn.execute('CREATE TABLE unknown_auth_claim(value TEXT)')
    target = tmp_path / 'candidate' / 'app.sqlite3'
    with pytest.raises(ValueError):
        prepare_auth_database(source, target, stopped=True, isolated_copy=True)
    assert not target.exists()


def test_auth_prepare_rejects_missing_version_row_without_changing_source(tmp_path):
    source = source_database(tmp_path)
    with closing(sqlite3.connect(source)) as conn:
        conn.execute('DELETE FROM schema_version')
        conn.commit()
    before = source.read_bytes()
    target = tmp_path / 'candidate' / 'app.sqlite3'
    with pytest.raises(ValueError):
        prepare_auth_database(source, target, stopped=True, isolated_copy=True)
    assert source.read_bytes() == before and not target.exists()


def test_auth_prepare_rejects_hardlinked_source_before_publication(tmp_path):
    source = source_database(tmp_path)
    alias = tmp_path / 'source-alias.sqlite3'
    os.link(source, alias)
    target = tmp_path / 'candidate' / 'app.sqlite3'
    with pytest.raises(ValueError):
        prepare_auth_database(alias, target, stopped=True, isolated_copy=True)
    assert not target.exists()


def test_auth_prepare_failed_shadow_does_not_publish_or_change_source(tmp_path, monkeypatch):
    source = source_database(tmp_path)
    before = source.read_bytes()
    original = Database.initialize
    def fail_shadow(self):
        if self.auth_enabled:
            raise RuntimeError('synthetic target validation failure')
        return original(self)
    monkeypatch.setattr(Database, 'initialize', fail_shadow)
    target = tmp_path / 'candidate' / 'app.sqlite3'
    with pytest.raises(RuntimeError):
        prepare_auth_database(source, target, stopped=True, isolated_copy=True)
    assert source.read_bytes() == before
    assert not target.exists()
    assert not list(target.parent.glob('.auth-stage-*'))


def test_existing_v7_cannot_be_implicitly_upgraded_by_auth_startup(tmp_path):
    source = source_database(tmp_path)
    before = source.read_bytes()
    with pytest.raises(RuntimeError):
        Database(source, auth_method='email', auth_enabled=True).initialize()
    assert source.read_bytes() == before


def test_argon2id_parameters_and_password_salt_are_explicit():
    passwords = PasswordManager()
    first, second = passwords.hash(PASSWORD), passwords.hash(PASSWORD)
    assert '$argon2id$v=19$m=19456,t=2,p=1$' in first
    assert first != second and passwords.verify(first, PASSWORD)
    assert not passwords.verify(first, PASSWORD + 'a')


def test_malformed_cookie_and_surrogate_password_fail_closed_without_500():
    with pytest.raises(AuthError) as error:
        csrf_for('é' * 43)
    assert error.value.status == 403
    with pytest.raises(AuthError) as error:
        PasswordManager.validate('otherwise long password ' + '\ud800')
    assert error.value.status == 422


def test_idna_domain_preserves_local_case_and_aliases():
    display, normalized = normalize_email('  Case.Local+tag@例子.中国  ')
    assert normalized == 'Case.Local+tag@xn--fsqu00a.xn--fiqs8s'
    assert display.startswith('Case.Local+tag@')


@pytest.mark.parametrize('kind', ['login', 'password-reset'])
def test_invalid_session_cookie_still_requires_preauth_and_can_recover(tmp_path, kind):
    with environment(tmp_path) as env:
        email = 'expired-cookie@example.test'
        register(env, email)
        token = None
        if kind == 'password-reset':
            require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)
            token = last_mail(env, 'password_reset', email)['token']
        # 无效会话不能取得管理权；独立 preauth 则允许登录/找回流程恢复，而不是永久 401 循环。
        env.client.cookies.set('__Host-szy_session', 'malformed-expired-cookie', domain='127.0.0.1', path='/')
        assert env.browser.get('/api/admin/projects').status_code == 401
        if kind == 'login':
            require(login(env, email), 200)
            require(env.browser.get('/api/auth/me'), 200)
        else:
            require(env.browser.post('/api/auth/password/reset', json={'token': token, 'new_password': PASSWORD + ' changed'}), 204)
            assert env.browser.get('/api/auth/me').status_code == 401


def test_invalid_session_cookie_without_independent_preauth_cannot_login(tmp_path):
    with environment(tmp_path) as env:
        email = 'invalid-cookie-no-csrf@example.test'
        register(env, email)
        env.client.cookies.clear()
        env.client.cookies.set('__Host-szy_session', 'malformed-expired-cookie', domain='127.0.0.1', path='/')
        assert login(env, email).status_code == 403
        env.browser.refresh()
        require(login(env, email), 200)


@pytest.mark.parametrize('path', ['/auth/verify-email', '/auth/reset-password'])
def test_secret_landing_pages_are_not_cached_and_do_not_send_referrers(tmp_path, path):
    with environment(tmp_path) as env:
        response = env.client.get(path)
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['referrer-policy'] == 'no-referrer'


def request_waiting_on_real_sqlite_lock(env, monkeypatch, operation, *, advance, crypto='hash'):
    """密码运算照常执行；仅在其结束后持真实独立写锁，trace 确认目标 BEGIN 已开始等待。"""
    armed, waiting = Event(), Event()
    blocker = sqlite3.connect(env.db.path, check_same_thread=False)
    original_crypto = getattr(env.app.state.auth.passwords, crypto)
    original_connect = env.db.connect

    def password_operation(*args, **kwargs):
        result = original_crypto(*args, **kwargs)
        blocker.execute('BEGIN IMMEDIATE')
        armed.set()
        return result

    def trace(statement):
        if armed.is_set() and statement.strip().upper() == 'BEGIN IMMEDIATE':
            waiting.set()

    @contextmanager
    def observed_connect():
        with original_connect() as conn:
            conn.set_trace_callback(trace)
            yield conn

    monkeypatch.setattr(env.app.state.auth.passwords, crypto, password_operation)
    monkeypatch.setattr(env.db, 'connect', observed_connect)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(operation)
            try:
                assert waiting.wait(5), '请求没有进入真实 SQLite 写锁等待'
                assert not future.done()
                env.clock.advance(advance)
            finally:
                blocker.rollback()
            return future.result(timeout=5)
    finally:
        blocker.close()


@pytest.mark.parametrize('kind', ['verify_email', 'password_reset'])
def test_token_expiring_while_waiting_for_sqlite_lock_is_not_consumed(tmp_path, monkeypatch, kind):
    with environment(tmp_path, settings={'verification_seconds': 60, 'reset_seconds': 60}) as env:
        email = 'lock-expiry@example.test'
        if kind == 'verify_email':
            require(request_registration(env, email), 202)
            table, path = 'email_verification_tokens', '/api/auth/verify-email'
            expected_workspaces = 0
        else:
            register(env, email)
            require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)
            table, path = 'password_reset_tokens', '/api/auth/password/reset'
            expected_workspaces = 1
        token = last_mail(env, kind, email)['token']
        with env.db.connect() as conn:
            before = tuple(conn.execute('SELECT password_hash,auth_epoch FROM auth_accounts WHERE email_normalized=?', (email,)).fetchone())
        payload = {'token': token, 'new_password': PASSWORD + ' after lock'}
        if kind == 'verify_email':
            payload.update(CONSENT)
        response = request_waiting_on_real_sqlite_lock(env, monkeypatch,
                    lambda: env.browser.post(path, json=payload), advance=61)
        assert response.status_code == 400 and response.json()['error']['code'] == 'token_invalid_or_expired'
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == expected_workspaces
            assert conn.execute('SELECT used_at FROM ' + table).fetchone()[0] is None
            assert tuple(conn.execute('SELECT password_hash,auth_epoch FROM auth_accounts WHERE email_normalized=?', (email,)).fetchone()) == before
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_session_lifetime_starts_after_sqlite_lock_is_acquired(tmp_path, monkeypatch):
    with environment(tmp_path) as env:
        email = 'login-lock@example.test'
        register(env, email)
        response = request_waiting_on_real_sqlite_lock(env, monkeypatch,
                    lambda: login(env, email), advance=61, crypto='verify')
        require(response, 200)
        timestamp = env.clock.value.timestamp()
        with env.db.connect() as conn:
            row = conn.execute('SELECT created_at,last_seen_at,absolute_expires_at FROM auth_sessions').fetchone()
            assert row['created_at'] == row['last_seen_at'] == timestamp
            assert row['absolute_expires_at'] == timestamp + env.app.state.auth.settings['session_absolute_seconds']


def test_login_rechecks_preauth_expired_during_sqlite_lock_wait(tmp_path, monkeypatch):
    with environment(tmp_path, settings={'preauth_seconds': 60}) as env:
        email = 'preauth-lock@example.test'
        register(env, email)
        response = request_waiting_on_real_sqlite_lock(env, monkeypatch,
                    lambda: login(env, email), advance=61, crypto='verify')
        assert response.status_code == 403 and response.json()['error']['code'] == 'csrf_failed'
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM auth_sessions').fetchone()[0] == 0


@pytest.mark.parametrize('kind', ['verify_email', 'password_reset'])
def test_delivered_token_is_unusable_if_outbox_completion_write_fails(tmp_path, kind):
    with environment(tmp_path) as env:
        email = 'outbox-fault@example.test'
        if kind == 'password_reset':
            register(env, email)
        with env.db.connect() as conn:
            conn.execute("CREATE TRIGGER auth_outbox_fault BEFORE UPDATE OF status ON auth_mail_tasks "
                         "WHEN NEW.status='sent' BEGIN SELECT RAISE(ABORT,'synthetic sent write failure'); END")
        if kind == 'verify_email':
            require(request_registration(env, email), 202)
        else:
            require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)
        token = last_mail(env, kind, email)['token']
        payload = {'token': token, 'new_password': PASSWORD + ' replacement'}
        if kind == 'verify_email':
            payload.update(CONSENT)
        path = '/api/auth/verify-email' if kind == 'verify_email' else '/api/auth/password/reset'
        assert env.browser.post(path, json=payload).status_code == 400
        with env.db.connect() as conn:
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
