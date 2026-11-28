"""独立用户名/一次性恢复码审查；真实 Cookie、CSRF、SQLite，不替换授权依赖。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import threading
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.main import create_app
from app.account_lifecycle import set_workspace_status

ORIGIN = 'https://127.0.0.1'
PASSWORD = '仅用于本地合成独立审查 Alpha 6294'
NEW_PASSWORD = '仅用于本地合成独立审查 Beta 7318'


class NoMail:
    def __init__(self):
        self.calls = 0

    def send(self, message):
        self.calls += 1
        raise AssertionError('轻量用户名流程不得投递任何邮件')


class Browser:
    def __init__(self, client):
        self.client, self.csrf = client, None

    def refresh(self):
        response = self.client.get('/api/auth/csrf', headers={'Origin': ORIGIN})
        assert response.status_code == 200
        self.csrf = response.json()['csrf_token']

    def post(self, path, payload, *, headers=None):
        if self.csrf is None:
            self.refresh()
        response = self.client.post(path, json=payload, headers={'Origin': ORIGIN, 'X-CSRF-Token': self.csrf, **(headers or {})})
        if response.status_code in {200, 201} and isinstance(response.json(), dict) and 'csrf_token' in response.json():
            self.csrf = response.json()['csrf_token']
        return response

    def get(self, path):
        return self.client.get(path, headers={'Origin': ORIGIN})


@contextmanager
def environment(tmp_path, *, registration=True, settings=None):
    data, dist = tmp_path / ('data-' + uuid4().hex), tmp_path / ('dist-' + uuid4().hex)
    dist.mkdir()
    (dist / 'index.html').write_text('<html>合成测试</html>', encoding='utf-8')
    sink = NoMail()
    app = create_app(data, frontend_dist=dist, auth_enabled=True, auth_method='username',
                     operations_enabled=True, registration_enabled=registration,
                     auth_origin=ORIGIN, mail_sink=sink,
                     auth_settings={'rate_ip_limit': 10000, 'rate_email_limit': 10000, **(settings or {})})
    clients = []
    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as client:
        env = SimpleNamespace(app=app, data=data, db=app.state.db, mail=sink, clients=clients)
        env.browser = Browser(client)
        env.new_browser = lambda: _another(env)
        try:
            yield env
        finally:
            for item in clients:
                item.close()


def _another(env):
    client = TestClient(env.app, base_url=ORIGIN, raise_server_exceptions=False)
    env.clients.append(client)
    return Browser(client)


@pytest.fixture
def env(tmp_path):
    with environment(tmp_path) as item:
        yield item


def register(browser, username):
    response = browser.post('/api/auth/register', {'username': username, 'password': PASSWORD, 'confirm_password': PASSWORD})
    assert response.status_code == 201
    return response.json()


def reset(browser, username, code, password=NEW_PASSWORD):
    return browser.post('/api/auth/recovery/reset', {'username': username, 'recovery_code': code,
                                                    'new_password': password, 'confirm_password': password})


def login(browser, username, password=PASSWORD):
    return browser.post('/api/auth/login', {'username': username, 'password': password})


def test_registration_direct_session_one_workspace_no_fake_email_or_mail_metadata(env, caplog, capsys):
    result = register(env.browser, 'review_teacher_a')
    code = result['recovery_code']
    assert isinstance(code, str) and len(code) >= 32
    assert env.browser.get('/api/auth/me').status_code == 200
    assert env.browser.get('/api/admin/projects').status_code == 200
    with env.db.connect() as conn:
        assert conn.execute('SELECT version FROM schema_version').fetchone()[0] == 10
        assert conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
        row = conn.execute('SELECT email_display,email_normalized,verified_at,identity_method FROM auth_accounts').fetchone()
        assert row['email_display'] is None and row['email_normalized'] is None and row['verified_at'] is None
        assert row['identity_method'] == 'username'
        assert conn.execute('SELECT COUNT(*) FROM auth_mail_tasks').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM email_verification_tokens').fetchone()[0] == 0
        stored = conn.execute('SELECT code_hash FROM auth_recovery_codes').fetchone()[0]
        assert len(stored) == 64 and stored != code
        assert code not in '\n'.join(conn.iterdump()) and PASSWORD not in '\n'.join(conn.iterdump())
    assert env.mail.calls == 0
    output = capsys.readouterr()
    assert code not in output.out + output.err + caplog.text
    assert 'recovery_code' not in env.browser.get('/api/auth/me').json()


def test_reset_one_time_rotates_code_revokes_all_sessions_and_never_autologins(env):
    initial = register(env.browser, 'review_teacher_a')
    second = env.new_browser()
    assert login(second, 'review_teacher_a').status_code == 200
    old_cookie = env.browser.client.cookies.get('__Host-szy_session')
    recovery = env.new_browser()
    response = reset(recovery, 'review_teacher_a', initial['recovery_code'])
    assert response.status_code == 200
    fresh = response.json()['recovery_code']
    assert fresh != initial['recovery_code'] and len(fresh) >= 32
    assert response.headers.get('cache-control') == 'no-store'
    assert recovery.get('/api/auth/me').status_code == 401
    assert env.browser.get('/api/auth/me').status_code == 401 and second.get('/api/auth/me').status_code == 401
    replay = env.new_browser()
    assert reset(replay, 'review_teacher_a', initial['recovery_code'], PASSWORD).status_code == 401
    current = env.new_browser()
    assert login(current, 'review_teacher_a').status_code == 401
    assert login(current, 'review_teacher_a', NEW_PASSWORD).status_code == 200
    assert current.client.cookies.get('__Host-szy_session') != old_cookie
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NOT NULL').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NULL AND revoked_at IS NULL').fetchone()[0] == 1
        assert fresh not in '\n'.join(conn.iterdump())
    assert env.mail.calls == 0


def test_concurrent_same_recovery_code_has_exactly_one_winner_and_single_new_code(env):
    initial = register(env.browser, 'review_teacher_a')
    peers = [env.new_browser(), env.new_browser()]
    for browser in peers:
        browser.refresh()
    barrier = threading.Barrier(2)
    def attempt(browser):
        barrier.wait(timeout=5)
        return reset(browser, 'review_teacher_a', initial['recovery_code'])
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(attempt, peers))
    assert sorted(response.status_code for response in responses) == [200, 401]
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NOT NULL').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NULL AND revoked_at IS NULL').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1


def test_wrong_account_cannot_consume_another_accounts_recovery_code(env):
    a = register(env.browser, 'review_teacher_a')
    b_browser = env.new_browser()
    b = register(b_browser, 'review_teacher_b')
    attacker = env.new_browser()
    assert reset(attacker, 'review_teacher_b', a['recovery_code']).status_code == 401
    assert reset(attacker, 'review_teacher_missing', a['recovery_code']).status_code == 401
    assert reset(attacker, 'review_teacher_a', b['recovery_code']).status_code == 401
    legitimate = env.new_browser()
    assert reset(legitimate, 'review_teacher_a', a['recovery_code']).status_code == 200
    assert b_browser.get('/api/auth/me').status_code == 200
    assert env.browser.get('/api/auth/me').status_code == 401


def test_code_rotation_needs_current_password_csrf_and_invalidates_previous_code(env):
    initial = register(env.browser, 'review_teacher_a')
    bad = env.browser.post('/api/auth/recovery/rotate', {'password': NEW_PASSWORD})
    assert bad.status_code == 401
    assert env.browser.get('/api/auth/me').status_code == 200
    other_origin = env.browser.post('/api/auth/recovery/rotate', {'password': PASSWORD}, headers={'Origin': 'https://attacker.example'})
    assert other_origin.status_code == 403
    good = env.browser.post('/api/auth/recovery/rotate', {'password': PASSWORD})
    assert good.status_code == 200
    current = good.json()['recovery_code']
    assert current != initial['recovery_code']
    assert env.browser.get('/api/auth/me').status_code == 200
    recovery = env.new_browser()
    assert reset(recovery, 'review_teacher_a', initial['recovery_code']).status_code == 401
    assert reset(recovery, 'review_teacher_a', current).status_code == 200


@pytest.mark.parametrize('status', ['suspended', 'deletion_pending'])
def test_frozen_account_cannot_login_or_recover_even_with_correct_code(env, status):
    initial = register(env.browser, 'review_teacher_a')
    workspace = initial['workspace']['id']
    set_workspace_status(env.db, workspace, status, actor='synthetic-review', reason='合成冻结恢复边界')
    stranger = env.new_browser()
    assert reset(stranger, 'review_teacher_a', initial['recovery_code']).status_code == 401
    assert login(stranger, 'review_teacher_a').status_code == 401
    assert env.browser.get('/api/auth/me').status_code == 401
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1


def test_closed_registration_still_allows_existing_recovery_without_new_workspace(env):
    initial = register(env.browser, 'review_teacher_a')
    env.app.state.auth.registration_enabled = False
    newcomer = env.new_browser()
    response = newcomer.post('/api/auth/register', {'username': 'review_teacher_new', 'password': PASSWORD, 'confirm_password': PASSWORD})
    assert response.status_code == 403
    assert reset(newcomer, 'review_teacher_a', initial['recovery_code']).status_code == 200
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM auth_accounts').fetchone()[0] == 1


def test_duplicate_concurrent_registration_cannot_create_extra_workspace(env):
    peers = [env.new_browser(), env.new_browser()]
    for browser in peers:
        browser.refresh()
    barrier = threading.Barrier(2)
    def attempt(browser):
        barrier.wait(timeout=5)
        return browser.post('/api/auth/register', {'username': 'review_same_teacher', 'password': PASSWORD, 'confirm_password': PASSWORD})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(attempt, peers))
    assert sum(item.status_code == 201 for item in responses) == 1
    assert all(item.status_code in {201, 409} for item in responses)
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes').fetchone()[0] == 1


def test_anonymous_recovery_requires_same_origin_and_synchronizer_csrf(env):
    initial = register(env.browser, 'review_teacher_a')
    peer = env.new_browser()
    peer.refresh()
    payload = {'username': 'review_teacher_a', 'recovery_code': initial['recovery_code'],
               'new_password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD}
    assert peer.client.post('/api/auth/recovery/reset', json=payload, headers={'Origin': ORIGIN}).status_code == 403
    assert peer.post('/api/auth/recovery/reset', payload, headers={'Origin': 'https://attacker.example'}).status_code == 403
    assert env.browser.get('/api/auth/me').status_code == 200


def test_recovery_attempt_limit_is_persistent_and_does_not_consume_real_code(tmp_path):
    with environment(tmp_path, settings={'rate_email_limit': 2}) as env:
        initial = register(env.browser, 'review_teacher_a')
        peer = env.new_browser()
        assert reset(peer, 'review_teacher_a', 'x' * 43).status_code == 401
        assert reset(peer, 'review_teacher_a', 'y' * 43).status_code == 401
        peer = env.new_browser()
        assert reset(peer, 'review_teacher_a', initial['recovery_code']).status_code == 429
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NOT NULL').fetchone()[0] == 0
        assert env.browser.get('/api/auth/me').status_code == 200


def test_registration_gate_is_rechecked_after_password_hashing(env, monkeypatch):
    original = env.app.state.auth.passwords.hash
    def close_after_hash(password):
        result = original(password)
        env.app.state.auth.registration_enabled = False
        return result
    monkeypatch.setattr(env.app.state.auth.passwords, 'hash', close_after_hash)
    response = env.browser.post('/api/auth/register', {'username': 'review_teacher_a', 'password': PASSWORD, 'confirm_password': PASSWORD})
    assert response.status_code == 403
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes').fetchone()[0] == 0


def test_registration_failure_after_workspace_provision_rolls_back_everything(env, monkeypatch):
    from app import username_auth
    def fail_code(*args):
        raise OSError('synthetic entropy subsystem failure')
    monkeypatch.setattr(username_auth, 'new_recovery', fail_code)
    response = env.browser.post('/api/auth/register', {'username': 'review_teacher_a', 'password': PASSWORD, 'confirm_password': PASSWORD})
    assert response.status_code == 500
    with env.db.connect() as conn:
        for table in ('users', 'workspaces', 'workspace_usage', 'auth_accounts', 'auth_recovery_codes', 'auth_sessions'):
            assert conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0


def test_recovery_expiry_is_checked_after_real_writer_lock_wait(env, monkeypatch):
    import time
    current = [time.time()]
    env.app.state.auth.clock = lambda: current[0]
    initial = register(env.browser, 'review_teacher_a')
    with env.db.connect() as conn:
        conn.execute('UPDATE auth_recovery_codes SET expires_at=?', (current[0] + 1,))
    peer = env.new_browser()
    peer.refresh()
    hashed, release, attempted_write = threading.Event(), threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    original_connect = env.db.connect
    @contextmanager
    def traced_connect():
        with original_connect() as conn:
            def trace(statement):
                if statement.strip().upper() == 'BEGIN IMMEDIATE' and hashed.is_set() and threading.get_ident() != main_thread:
                    attempted_write.set()
            conn.set_trace_callback(trace)
            yield conn
    monkeypatch.setattr(env.db, 'connect', traced_connect)
    original = env.app.state.auth.passwords.hash
    def pause_after_hash(password):
        result = original(password)
        hashed.set()
        assert release.wait(5)
        return result
    monkeypatch.setattr(env.app.state.auth.passwords, 'hash', pause_after_hash)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(reset, peer, 'review_teacher_a', initial['recovery_code'])
        assert hashed.wait(5)
        with env.db.connect() as writer:
            writer.execute('BEGIN IMMEDIATE')
            release.set()
            assert attempted_write.wait(5)
            current[0] += 2
        response = future.result(timeout=10)
    assert response.status_code == 401
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NOT NULL').fetchone()[0] == 0


def test_registration_rotates_preauth_and_preexisting_session_cannot_be_reused(env):
    env.browser.refresh()
    old_preauth = env.browser.client.cookies.get('__Host-szy_preauth')
    old_csrf = env.browser.csrf
    register(env.browser, 'review_teacher_a')
    assert env.browser.client.cookies.get('__Host-szy_preauth') is None
    fresh_session = env.browser.client.cookies.get('__Host-szy_session')
    assert fresh_session and fresh_session != old_preauth
    attacker = env.new_browser()
    attacker.client.cookies.set('__Host-szy_preauth', old_preauth, domain='127.0.0.1', path='/')
    attacker.csrf = old_csrf
    assert attacker.post('/api/auth/register', {'username': 'review_teacher_b', 'password': PASSWORD, 'confirm_password': PASSWORD}).status_code == 403
    assert attacker.get('/api/auth/me').status_code == 401
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1


def test_confirmation_mismatch_and_optional_email_routes_cannot_create_state(env):
    mismatch = env.browser.post('/api/auth/register', {'username': 'review_teacher_a', 'password': PASSWORD, 'confirm_password': NEW_PASSWORD})
    assert mismatch.status_code == 422
    for path in ('/api/auth/password/forgot', '/api/auth/password/reset', '/api/auth/verify-email', '/api/auth/verification/resend'):
        assert env.browser.post(path, {'email': 'synthetic@example.test'}).status_code == 404
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM auth_mail_tasks').fetchone()[0] == 0
    assert env.mail.calls == 0


def test_normalized_username_collision_cannot_claim_existing_workspace(env):
    initial = register(env.browser, 'Review_Teacher_A')
    peer = env.new_browser()
    response = peer.post('/api/auth/register', {'username': 'ｒｅｖｉｅｗ＿ｔｅａｃｈｅｒ＿ａ', 'password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD})
    assert response.status_code == 409
    assert peer.get('/api/auth/me').status_code == 401
    assert login(peer, 'review_teacher_a', NEW_PASSWORD).status_code == 401
    correct = login(peer, 'review_teacher_a', PASSWORD)
    assert correct.status_code == 200
    assert correct.json()['workspace']['id'] == initial['workspace']['id']
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
