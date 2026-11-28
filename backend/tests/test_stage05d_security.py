"""Stage05D 安全合同：全新临时目录、真实 Cookie/CSRF/SQLite，不替换授权依赖。

内存邮件的 secret 只供断言使用；不将明文令牌或密码写入报告。
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from test_stage05c_isolation import (
    ADMIN_ROUTES, workbook, require, import_table, draft, project_payload,
    create_project, submit, export,
)


ORIGIN = 'https://127.0.0.1'
CONSENT = {'privacy_version': 'local-review-v1', 'terms_version': 'local-review-v1'}
PASSWORD = '合成测试使用的独立长密码 2026 Alpha'
NEXT_PASSWORD = '合成测试重置后的独立长密码 2026 Beta'
BUSINESS_TABLES = ('users', 'workspaces', 'workspace_usage', 'file_objects', 'course_tables',
                   'students', 'projects', 'project_roster_snapshot', 'submissions', 'drafts',
                   'project_exports', 'workspace_tasks')


class Clock:
    def __init__(self):
        self.value = datetime.now(timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class MailSink:
    def __init__(self):
        self.messages = []
        self.fail = False

    def send(self, message):
        if self.fail:
            raise OSError('synthetic mail delivery failure')
        self.messages.append(dict(message))


class Browser:
    def __init__(self, client):
        self.client = client
        self.csrf = None

    def refresh(self):
        response = self.client.get('/api/auth/csrf')
        self.csrf = require(response, 200)['csrf_token']
        return response

    def request(self, method, path, **kwargs):
        headers = {'Origin': ORIGIN}
        if method.upper() not in {'GET', 'HEAD', 'OPTIONS'}:
            if self.csrf is None:
                self.refresh()
            headers['X-CSRF-Token'] = self.csrf
        headers.update(kwargs.pop('headers', {}))
        result = self.client.request(method, path, headers=headers, **kwargs)
        if result.status_code == 200 and path == '/api/auth/login':
            self.csrf = result.json()['csrf_token']
        return result

    def get(self, path, **kwargs):
        return self.request('GET', path, **kwargs)

    def post(self, path, **kwargs):
        return self.request('POST', path, **kwargs)

    def put(self, path, **kwargs):
        return self.request('PUT', path, **kwargs)

    def patch(self, path, **kwargs):
        return self.request('PATCH', path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request('DELETE', path, **kwargs)


@contextmanager
def environment(tmp_path, *, settings=None, registration=True, sink=None, secure=True):
    root = tmp_path / uuid4().hex
    dist = tmp_path / ('dist-' + uuid4().hex)
    dist.mkdir()
    (dist / 'index.html').write_text('<!doctype html><html><body>本地合成认证测试</body></html>', encoding='utf-8')
    clock, mail = Clock(), sink or MailSink()
    config = {'rate_ip_limit': 10000, 'rate_email_limit': 10000, **(settings or {})}
    origin = ORIGIN if secure else 'http://127.0.0.1'
    app = create_app(root, frontend_dist=dist, auth_method='email', auth_enabled=True, registration_enabled=registration,
                     auth_origin=origin, auth_cookie_secure=secure, auth_clock=clock,
                     auth_settings=config, mail_sink=mail,
                     public_get_rate_limit=10000, public_post_rate_limit=10000)
    with TestClient(app, base_url=origin, raise_server_exceptions=False) as client:
        env = SimpleNamespace(app=app, root=root, dist=dist, db=app.state.db, client=client, mail=mail,
                              clock=clock, browsers=[], origin=origin)
        env.browser = Browser(client)
        env.browsers.append(env.browser)
        try:
            yield env
        finally:
            for browser in env.browsers[1:]:
                browser.client.close()


def another_browser(env):
    browser = Browser(TestClient(env.app, base_url=env.origin, raise_server_exceptions=False))
    env.browsers.append(browser)
    return browser


def last_mail(env, kind, email):
    found = [message for message in env.mail.messages if message['kind'] == kind and message['to'] == email]
    assert found, '合成内存邮件未产生'
    return found[-1]


def request_registration(env, email, browser=None):
    browser = browser or env.browser
    return browser.post('/api/auth/register', json={'email': email, **CONSENT})


def register(env, email, browser=None, password=PASSWORD):
    browser = browser or env.browser
    require(request_registration(env, email, browser), 202)
    message = last_mail(env, 'verify_email', email)
    require(browser.post('/api/auth/verify-email', json={'token': message['token'],
                         'new_password': password, **CONSENT}), 200)
    assert browser.get('/api/auth/me').status_code == 401
    return message


def login(env, email, browser=None, password=PASSWORD):
    browser = browser or env.browser
    return browser.post('/api/auth/login', json={'email': email, 'password': password})


def business_state(env):
    with env.db.connect() as conn:
        rows = {name: sorted((tuple(row) for row in conn.execute('SELECT * FROM "' + name + '"')), key=repr)
                for name in BUSINESS_TABLES}
    files = {path.relative_to(env.root).as_posix(): sha256(path.read_bytes()).hexdigest()
             for folder in [env.root / 'files', env.root / 'exports'] if folder.exists()
             for path in folder.rglob('*') if path.is_file()}
    return rows, files


def reject(env, browser, method, path, *, statuses=(404,), **kwargs):
    before = business_state(env)
    response = browser.request(method, path, **kwargs)
    assert response.status_code in statuses, (method, path, response.status_code, response.text)
    assert business_state(env) == before, '拒绝后业务数据或文件发生变化'
    assert 'no-store' in response.headers.get('cache-control', '')
    return response


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    for name in ['APP_ENV', 'APP_STORAGE_DIR', 'ADMIN_TOKEN', 'PUBLIC_RATE_LIMIT', 'PUBLIC_BASE_URL',
                 'AUTH_ENABLED', 'REGISTRATION_ENABLED', 'AUTH_ORIGIN']:
        monkeypatch.delenv(name, raising=False)
    with environment(tmp_path) as env:
        yield env


@pytest.fixture
def tenants(auth_env):
    env = auth_env
    env.sides, env.owners = {}, {}
    env.by_side = {'A': env.browser, 'B': another_browser(env)}
    for side in ['A', 'B']:
        email, browser = 'synthetic-' + side + '@example.test', env.by_side[side]
        register(env, email, browser)
        identity = require(login(env, email, browser), 200)
        env.owners[side] = identity
        table = require(import_table(browser), 201)
        project, payload = create_project(browser, table)
        receipt = require(submit(env.client, project, ('only-' + side).encode()), 201)
        with env.db.connect() as conn:
            row = dict(conn.execute('SELECT * FROM submissions WHERE project_id=?', (project['id'],)).fetchone())
        exported, package = export(browser, project)
        pending = draft(browser, {'courseId': table['id'], 'name': '同名草稿'})
        env.sides[side] = SimpleNamespace(table=table, project=project, payload=payload, receipt=receipt,
                                          submission=row, export=exported, package=package, draft=pending)
    return env


def test_two_step_registration_has_no_business_authority_until_verified(auth_env):
    env, email = auth_env, 'pending@example.test'
    before = business_state(env)
    require(request_registration(env, email), 202)
    with env.db.connect() as conn:
        assert list(conn.execute('SELECT * FROM workspaces')) == []
        assert conn.execute('SELECT COUNT(*) FROM file_objects').fetchone()[0] == 0
    assert env.browser.get('/api/admin/projects').status_code == 401
    assert login(env, email).status_code == 401
    message = last_mail(env, 'verify_email', email)
    page = env.client.get(message['link'])
    assert page.status_code == 200
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
    require(env.browser.post('/api/auth/verify-email', json={'token': message['token'],
                             'new_password': PASSWORD, **CONSENT}), 200)
    assert env.browser.get('/api/admin/projects').status_code == 401
    identity = require(login(env, email), 200)
    assert identity['workspace']['id'] != 'legacy-workspace'
    assert identity['user']['id'] != 'legacy-admin'
    assert require(env.browser.get('/api/admin/projects'), 200) == []
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


@pytest.mark.parametrize('side', ['A', 'B'])
def test_registered_account_owns_excel_submission_and_teacher_zip(tenants, side):
    env, mine, browser = tenants, tenants.sides[side], tenants.by_side[side]
    assert [value['id'] for value in require(browser.get('/api/admin/projects'), 200)] == [mine.project['id']]
    assert require(browser.get('/api/admin/projects/' + mine.project['id']), 200)['id'] == mine.project['id']
    assert [value['id'] for value in require(browser.get('/api/admin/course-tables'), 200)] == [mine.table['id']]
    assert require(browser.get('/api/admin/course-tables/' + mine.table['id']), 200)['id'] == mine.table['id']
    assert require(browser.get('/api/admin/projects/drafts/current'), 200)['id'] == mine.draft['id']
    assert require(browser.get('/api/admin/projects/drafts/' + mine.draft['id']), 200)['id'] == mine.draft['id']
    book = openpyxl.load_workbook(BytesIO(browser.get('/api/admin/course-tables/' + mine.table['id'] + '/workbook').content))
    try:
        assert list(book.active.values)[1][-1] == '✓'
    finally:
        book.close()
    with ZipFile(BytesIO(mine.package)) as archive:
        texts = [name for name in archive.namelist() if name.endswith('.txt')]
        assert len(texts) == 1 and archive.read(texts[0]) == ('only-' + side).encode()
    ownfile = '/api/admin/projects/' + mine.project['id'] + '/submissions/' + mine.submission['id'] + '/file'
    assert browser.get(ownfile).content == ('only-' + side).encode()
    assert require(browser.get('/api/admin/storage'), 200)['student_upload_bytes'] == len(('only-' + side).encode())
    require(browser.put('/api/admin/projects/drafts/' + mine.draft['id'], json={'payload': {'courseId': mine.table['id']}}), 200)
    assert require(browser.patch('/api/admin/projects/' + mine.project['id'], json={'status': 'closed'}), 200)['status'] == 'closed'
    require(browser.patch('/api/admin/projects/' + mine.project['id'], json={'status': 'active'}), 200)
    require(browser.post('/api/admin/course-tables', json={'name': '本域空表'}), 201)
    require(import_table(browser, legacy=True), 201)
    empty = draft(browser)
    assert browser.delete('/api/admin/projects/drafts/' + empty['id']).status_code == 204


def test_all_21_existing_management_entries_require_session_and_reject_bearer(tenants):
    env, other = tenants, tenants.sides['B']
    actual = {(method, route.path) for route in env.app.routes if getattr(route, 'path', '').startswith('/api/admin/')
              for method in route.methods}
    assert actual == ADMIN_ROUTES and len(actual) == 21
    values = {'project_id': other.project['id'], 'table_id': other.table['id'],
              'submission_id': other.submission['id'], 'export_id': other.export['export_id']}
    anonymous = another_browser(env)
    for method, template in sorted(ADMIN_ROUTES):
        for forged in [{}, {'Authorization': 'Bearer ' + 'legacy-synthetic-' + 'x' * 40},
                       {'X-Workspace-ID': env.owners['B']['workspace']['id'], 'X-User-ID': env.owners['B']['user']['id']}]:
            reject(env, anonymous, method, template.format(**values), statuses=(401,), headers=forged)


@pytest.mark.parametrize('side', ['A', 'B'])
def test_cookie_authenticated_cross_workspace_route_matrix(tenants, side):
    env, browser = tenants, tenants.by_side[side]
    mine, other = env.sides[side], env.sides['B' if side == 'A' else 'A']
    pid, did, tid = other.project['id'], other.draft['id'], other.table['id']
    cases = [
        ('GET', '/api/admin/projects/drafts/' + did, {}),
        ('PUT', '/api/admin/projects/drafts/' + did, {'json': {'payload': {'name': '越权覆盖'}}}),
        ('DELETE', '/api/admin/projects/drafts/' + did, {}),
        ('GET', '/api/admin/projects/' + pid, {}),
        ('GET', '/api/admin/projects/' + pid + '/submissions/' + other.submission['id'] + '/file', {}),
        ('GET', '/api/admin/projects/' + pid + '/exports/preview', {}),
        ('POST', '/api/admin/projects/' + pid + '/exports', {'json': {'snapshot_id': other.export['snapshot_id']}}),
        ('GET', '/api/admin/projects/' + pid + '/exports/' + other.export['export_id'] + '/file', {}),
        ('PATCH', '/api/admin/projects/' + pid, {'json': {'status': 'closed'}}),
        ('POST', '/api/admin/projects', {'json': other.payload}),
        ('GET', '/api/admin/course-tables/' + tid + '/workbook', {}),
        ('GET', '/api/admin/course-tables/' + tid, {}),
    ]
    for method, path, kwargs in cases:
        response = reject(env, browser, method, path, **kwargs)
        assert response.json()['error']['code'] == 'not_found'
    for payload in [project_payload(mine.draft['id'], other.table['id']),
                    project_payload(other.draft['id'], mine.table['id'])]:
        reject(env, browser, 'POST', '/api/admin/projects', json=payload)
    for payload in [{'courseId': tid}, {'nested': [{'course_table_id': tid}]}]:
        reject(env, browser, 'POST', '/api/admin/projects/drafts', json={'payload': payload}, statuses=(404, 422))
    for child in ['/submissions/' + other.submission['id'] + '/file', '/exports/' + other.export['export_id'] + '/file']:
        reject(env, browser, 'GET', '/api/admin/projects/' + mine.project['id'] + child)


def test_client_owner_claims_never_change_cookie_authority(tenants):
    env, mine, other, browser = tenants, tenants.sides['A'], tenants.sides['B'], tenants.by_side['A']
    forged = {'X-Workspace-ID': env.owners['B']['workspace']['id'], 'X-User-ID': env.owners['B']['user']['id'],
              'X-Role': 'superadmin'}
    assert require(browser.get('/api/admin/projects/' + mine.project['id'], headers=forged), 200)['id'] == mine.project['id']
    reject(env, browser, 'GET', '/api/admin/projects/' + other.project['id'], headers=forged,
           params={'workspace_id': forged['X-Workspace-ID'], 'owner_user_id': forged['X-User-ID']})
    for field in ['workspace_id', 'user_id', 'owner_id', 'owner_user_id', 'role', 'is_superuser']:
        reject(env, browser, 'POST', '/api/admin/course-tables',
               json={'name': '伪造归属', field: forged['X-Workspace-ID']}, statuses=(422,))


@pytest.mark.parametrize('table', ['users', 'workspaces'])
def test_suspended_account_or_workspace_rejects_existing_cookie_and_public_entry(tenants, table):
    env, mine = tenants, tenants.sides['A']
    identifier = env.owners['A']['user']['id'] if table == 'users' else env.owners['A']['workspace']['id']
    with env.db.connect() as conn:
        conn.execute('UPDATE ' + table + ' SET status=? WHERE id=?', ('suspended', identifier))
    reject(env, env.by_side['A'], 'GET', '/api/admin/projects', statuses=(401, 403))
    reject(env, env.by_side['A'], 'PATCH', '/api/admin/projects/' + mine.project['id'],
           json={'status': 'closed'}, statuses=(401, 403))
    assert env.client.get('/api/public/projects/' + mine.project['public_token']).status_code == 404
    before = business_state(env)
    assert submit(env.client, mine.project, b'denied').status_code == 404
    assert business_state(env) == before
    assert env.by_side['B'].get('/api/admin/projects/' + env.sides['B'].project['id']).status_code == 200


@pytest.mark.parametrize('password', ['short', 'passwordpassword', '123456789012345', 'x' * 129, '界' * 128 + 'a'])
def test_password_policy_rejects_weak_or_oversize_without_consuming_token(auth_env, password):
    env, email = auth_env, 'password-policy@example.test'
    require(request_registration(env, email), 202)
    token = last_mail(env, 'verify_email', email)['token']
    before = business_state(env)
    response = env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': password, **CONSENT})
    assert response.status_code == 422
    assert business_state(env) == before
    require(env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT}), 200)


def test_registration_does_not_accept_attacker_preset_password_or_legacy_ownership(auth_env):
    env, email = auth_env, 'victim@example.test'
    for field, value in [('password', PASSWORD), ('workspace_id', 'legacy-workspace'),
                         ('owner_user_id', 'legacy-admin'), ('role', 'superadmin'), ('admin_token', 'old-secret')]:
        reject(env, env.browser, 'POST', '/api/auth/register', statuses=(422,),
               json={'email': email, **CONSENT, field: value})
    register(env, email, password=NEXT_PASSWORD)
    assert login(env, email, password=PASSWORD).status_code == 401
    result = require(login(env, email, password=NEXT_PASSWORD), 200)
    assert result['workspace']['id'] != 'legacy-workspace'


def test_concurrent_verification_consumes_once_and_creates_exactly_one_workspace(auth_env):
    env, email = auth_env, 'concurrent-verify@example.test'
    require(request_registration(env, email), 202)
    token = last_mail(env, 'verify_email', email)['token']
    browsers = [env.browser, another_browser(env)]
    for browser in browsers:
        browser.refresh()
    payload = {'token': token, 'new_password': PASSWORD, **CONSENT}
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda b: b.post('/api/auth/verify-email', json=payload), browsers))
    assert sorted(response.status_code for response in replies) == [200, 400]
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM workspace_usage').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM file_objects').fetchone()[0] == 0
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert env.browser.post('/api/auth/verify-email', json=payload).status_code == 400


def test_resend_revokes_old_token_and_duplicate_registration_never_adds_workspace(auth_env):
    env, email = auth_env, 'resend@example.test'
    require(request_registration(env, email), 202)
    first = last_mail(env, 'verify_email', email)['token']
    env.clock.advance(61)
    require(env.browser.post('/api/auth/verification/resend', json={'email': email}), 202)
    second = last_mail(env, 'verify_email', email)['token']
    assert second != first
    assert env.browser.post('/api/auth/verify-email', json={'token': first, 'new_password': PASSWORD, **CONSENT}).status_code == 400
    require(env.browser.post('/api/auth/verify-email', json={'token': second, 'new_password': PASSWORD, **CONSENT}), 200)
    env.clock.advance(61)
    require(request_registration(env, email), 202)
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1


def test_verification_expiry_and_wrong_purpose_are_rejected(auth_env):
    env, email = auth_env, 'token-purpose@example.test'
    first = register(env, email)
    require(login(env, email), 200)
    env.clock.advance(61)
    require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)
    reset = last_mail(env, 'password_reset', email)['token']
    assert env.browser.post('/api/auth/verify-email', json={'token': reset, 'new_password': NEXT_PASSWORD, **CONSENT}).status_code == 400
    assert env.browser.post('/api/auth/password/reset', json={'token': first['token'], 'new_password': NEXT_PASSWORD}).status_code == 400
    env.clock.advance(1801)
    env.browser.refresh()
    assert env.browser.post('/api/auth/password/reset', json={'token': reset, 'new_password': NEXT_PASSWORD}).status_code == 400


def test_password_reset_revokes_every_session_no_auto_login_and_cannot_replay(auth_env):
    env, email = auth_env, 'reset-sessions@example.test'
    register(env, email)
    one, two, resetter = env.browser, another_browser(env), another_browser(env)
    require(login(env, email, one), 200)
    require(login(env, email, two), 200)
    old_one, old_two = dict(one.client.cookies), dict(two.client.cookies)
    env.clock.advance(61)
    require(resetter.post('/api/auth/password/forgot', json={'email': email}), 202)
    token = last_mail(env, 'password_reset', email)['token']
    assert resetter.post('/api/auth/password/reset', json={'token': token, 'new_password': NEXT_PASSWORD}).status_code == 204
    assert resetter.get('/api/auth/me').status_code == 401
    for browser, cookies in [(one, old_one), (two, old_two)]:
        browser.client.cookies.clear()
        browser.client.cookies.update(cookies)
        assert browser.get('/api/auth/me').status_code == 401
        assert browser.get('/api/admin/projects').status_code == 401
    assert resetter.post('/api/auth/password/reset', json={'token': token, 'new_password': NEXT_PASSWORD}).status_code == 400
    assert login(env, email, resetter, password=PASSWORD).status_code == 401
    require(login(env, email, resetter, password=NEXT_PASSWORD), 200)


def test_logout_revokes_only_current_browser_and_replay_of_cookie_fails(auth_env):
    env, email = auth_env, 'logout-sessions@example.test'
    register(env, email)
    one, two = env.browser, another_browser(env)
    require(login(env, email, one), 200)
    require(login(env, email, two), 200)
    old = dict(one.client.cookies)
    assert one.post('/api/auth/logout').status_code == 204
    one.client.cookies.clear()
    one.client.cookies.update(old)
    assert one.get('/api/auth/me').status_code == 401
    assert two.get('/api/auth/me').status_code == 200


def test_session_cookie_security_rotation_and_no_secret_in_response_or_database(auth_env):
    env, email = auth_env, 'session-fixation@example.test'
    register(env, email)
    env.browser.refresh()
    preauth = dict(env.client.cookies)
    response = login(env, email)
    identity = require(response, 200)
    cookies = response.headers.get_list('set-cookie')
    session = next(value for value in cookies if value.startswith('__Host-szy_session='))
    assert all(flag in session.lower() for flag in ['secure', 'httponly', 'samesite=lax', 'path=/'])
    assert 'domain=' not in session.lower()
    secret = env.client.cookies.get('__Host-szy_session')
    assert secret and len(secret) >= 40
    assert secret not in response.text and secret not in json.dumps(identity)
    assert secret not in preauth.values()
    captured = dict(env.client.cookies)
    require(login(env, email), 200)
    assert env.client.cookies.get('__Host-szy_session') != secret
    thief = another_browser(env)
    thief.client.cookies.update(captured)
    assert thief.get('/api/auth/me').status_code == 401
    with env.db.connect() as conn:
        dump = '\n'.join(conn.iterdump())
    assert PASSWORD not in dump and secret not in dump
    assert '$argon2id$' in dump
    for message in env.mail.messages:
        if message.get('token'):
            assert message['token'] not in dump


@pytest.mark.parametrize('headers', [
    {}, {'Origin': 'null'}, {'Origin': 'https://evil.example'},
    {'Origin': 'https://127.0.0.1.evil.example'}, {'Origin': 'http://127.0.0.1'},
    {'Origin': ORIGIN, 'Sec-Fetch-Site': 'cross-site'},
    {'Origin': 'https://127.0.0.2', 'Sec-Fetch-Site': 'same-site'},
])
def test_authenticated_state_changes_reject_missing_null_or_foreign_origin(tenants, headers):
    env, browser, mine = tenants, tenants.by_side['A'], tenants.sides['A']
    before = business_state(env)
    response = browser.client.patch('/api/admin/projects/' + mine.project['id'], json={'status': 'closed'},
                                    headers={**headers, 'X-CSRF-Token': browser.csrf})
    assert response.status_code == 403
    assert response.json()['error']['code'] == 'csrf_failed'
    assert business_state(env) == before


@pytest.mark.parametrize('route,payload', [
    ('/api/auth/register', {'email': 'csrf@example.test', **CONSENT}),
    ('/api/auth/login', {'email': 'csrf@example.test', 'password': PASSWORD}),
    ('/api/auth/password/forgot', {'email': 'csrf@example.test'}),
    ('/api/auth/password/reset', {'token': 'x' * 43, 'new_password': NEXT_PASSWORD}),
    ('/api/auth/verify-email', {'token': 'x' * 43, 'new_password': PASSWORD, **CONSENT}),
])
def test_anonymous_auth_writes_require_preauth_and_bound_csrf(auth_env, route, payload):
    env = auth_env
    env.browser.refresh()
    before = business_state(env)
    for headers in [{}, {'Origin': ORIGIN}, {'Origin': ORIGIN, 'X-CSRF-Token': 'wrong'},
                    {'Origin': 'null', 'X-CSRF-Token': env.browser.csrf}]:
        response = env.client.post(route, json=payload, headers=headers)
        assert response.status_code == 403
        assert response.json()['error']['code'] == 'csrf_failed'
    other = another_browser(env)
    other.refresh()
    assert env.client.post(route, json=payload, headers={'Origin': ORIGIN, 'X-CSRF-Token': other.csrf}).status_code == 403
    assert business_state(env) == before


def test_registration_closed_blocks_both_request_and_issued_verification(tmp_path):
    with environment(tmp_path, registration=False) as env:
        assert request_registration(env, 'closed@example.test').status_code == 403
        assert not env.mail.messages
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0


@pytest.mark.parametrize('setting,seconds', [('session_idle_seconds', 31), ('session_absolute_seconds', 31)])
def test_server_session_expiration_cannot_be_extended_by_cookie(auth_env, setting, seconds):
    env, email = auth_env, 'expiry@example.test'
    env.app.state.auth.settings[setting] = 30
    register(env, email)
    require(login(env, email), 200)
    captured = dict(env.client.cookies)
    env.clock.advance(seconds)
    env.client.cookies.clear()
    env.client.cookies.update(captured)
    assert env.browser.get('/api/auth/me').status_code == 401


def test_uniform_invalid_credentials_and_forgot_responses(auth_env):
    env, email = auth_env, 'uniform@example.test'
    register(env, email)
    wrong = login(env, email, password=NEXT_PASSWORD)
    missing = login(env, 'nonexistent@example.test', password=NEXT_PASSWORD)
    assert wrong.status_code == missing.status_code == 401
    assert set(wrong.json()['error']) == set(missing.json()['error'])
    assert {key: value for key, value in wrong.json()['error'].items() if key != 'request_id'} == {
        key: value for key, value in missing.json()['error'].items() if key != 'request_id'}
    env.clock.advance(61)
    known = env.browser.post('/api/auth/password/forgot', json={'email': email})
    unknown = env.browser.post('/api/auth/password/forgot', json={'email': 'nonexistent@example.test'})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert not [m for m in env.mail.messages if m['to'] == 'nonexistent@example.test']


def test_mail_failure_cannot_create_workspace_and_no_plaintext_token_persisted(auth_env):
    env = auth_env
    env.mail.fail = True
    response = request_registration(env, 'mail-failure@example.test')
    assert response.status_code in {202, 503}
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM workspace_usage').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM file_objects').fetchone()[0] == 0
        assert PASSWORD not in '\n'.join(conn.iterdump())
    env.mail.fail = False
    env.clock.advance(61)
    require(env.browser.post('/api/auth/verification/resend', json={'email': 'mail-failure@example.test'}), 202)
    token = last_mail(env, 'verify_email', 'mail-failure@example.test')['token']
    require(env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT}), 200)


def test_verification_db_failure_rolls_back_activation_workspace_and_usage(auth_env):
    env, email = auth_env, 'db-failure@example.test'
    require(request_registration(env, email), 202)
    token = last_mail(env, 'verify_email', email)['token']
    with env.db.connect() as conn:
        conn.execute("CREATE TRIGGER auth_injected_failure BEFORE INSERT ON workspaces "
                     "BEGIN SELECT RAISE(ABORT,'synthetic auth failure'); END")
    before = business_state(env)
    try:
        response = env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT})
        assert response.status_code == 503
        assert business_state(env) == before
    finally:
        with env.db.connect() as conn:
            conn.execute('DROP TRIGGER auth_injected_failure')
    require(env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT}), 200)


def test_limit_by_account_and_ip_ignores_untrusted_forwarded_headers(tmp_path):
    with environment(tmp_path, settings={'rate_ip_limit': 4, 'rate_email_limit': 2}) as env:
        responses = []
        for index in range(6):
            responses.append(env.browser.post('/api/auth/login', json={'email': 'limit@example.test', 'password': PASSWORD},
                             headers={'X-Forwarded-For': '198.51.100.' + str(index + 1)}))
        assert any(response.status_code == 429 for response in responses)
        assert all(response.status_code in {401, 429} for response in responses)
        assert all(int(response.headers['Retry-After']) > 0 for response in responses if response.status_code == 429)
        env.clock.advance(61)
        assert login(env, 'limit@example.test').status_code == 401


@pytest.mark.parametrize('email', ['not-an-address', 'a@@example.test', 'a b@example.test',
                                    '用户@example.test', 'a@example..test', 'a@example.test\nBcc: other@example.test'])
def test_invalid_or_unsupported_email_is_rejected_without_mail(auth_env, email):
    env = auth_env
    reject(env, env.browser, 'POST', '/api/auth/register', statuses=(422,), json={'email': email, **CONSENT})
    assert not env.mail.messages


def test_email_domain_normalizes_but_local_part_is_not_silently_merged(auth_env):
    env = auth_env
    email = 'Case.Local+tag@example.test'
    register(env, email)
    require(login(env, '  Case.Local+tag@EXAMPLE.TEST  '), 200)
    assert login(env, 'case.local+tag@example.test').status_code == 401
    assert login(env, 'Case.Local@example.test').status_code == 401
    assert login(env, 'CaseLocal+tag@example.test').status_code == 401


def test_password_whitespace_is_preserved_and_not_trimmed(auth_env):
    env, email = auth_env, 'password-spaces@example.test'
    password = '  合成账号的密码首尾空格必须被保留  '
    register(env, email, password=password)
    assert login(env, email, password=password.strip()).status_code == 401
    require(login(env, email, password=password), 200)


def test_csrf_tokens_are_bound_to_the_authenticated_account_browser(tenants):
    env, mine = tenants, tenants.sides['A']
    before = business_state(env)
    response = env.by_side['A'].client.patch('/api/admin/projects/' + mine.project['id'],
                 json={'status': 'closed'}, headers={'Origin': ORIGIN, 'X-CSRF-Token': env.by_side['B'].csrf})
    assert response.status_code == 403
    assert business_state(env) == before


def test_password_reset_double_consume_only_one_password_commits(auth_env):
    env, email = auth_env, 'reset-race@example.test'
    register(env, email)
    env.clock.advance(61)
    require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)
    token = last_mail(env, 'password_reset', email)['token']
    browsers = [env.browser, another_browser(env)]
    for browser in browsers:
        browser.refresh()
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda b: b.post('/api/auth/password/reset',
                    json={'token': token, 'new_password': NEXT_PASSWORD}), browsers))
    assert sorted(response.status_code for response in replies) == [204, 400]
    assert login(env, email, password=PASSWORD).status_code == 401
    require(login(env, email, password=NEXT_PASSWORD), 200)


def test_login_csrf_rotates_and_cannot_use_old_preauth_token(auth_env):
    env, email = auth_env, 'rotated-csrf@example.test'
    register(env, email)
    old_csrf = env.browser.csrf
    require(login(env, email), 200)
    assert env.browser.csrf != old_csrf
    before = business_state(env)
    response = env.client.post('/api/admin/course-tables', json={'name': '旧令牌'},
                              headers={'Origin': ORIGIN, 'X-CSRF-Token': old_csrf})
    assert response.status_code == 403
    assert business_state(env) == before


def test_mail_links_use_fixed_configured_origin_and_fragment(auth_env):
    env, email = auth_env, 'fixed-origin@example.test'
    require(env.browser.post('/api/auth/register', json={'email': email, **CONSENT},
                            headers={'Host': 'attacker.example', 'X-Forwarded-Host': 'attacker.example'}), 202)
    message = last_mail(env, 'verify_email', email)
    link = urlsplit(message['link'])
    assert link.scheme + '://' + link.netloc == ORIGIN
    assert message['token'] in link.fragment
    assert message['token'] not in link.path and message['token'] not in link.query


def test_turning_registration_off_also_blocks_previously_issued_link(auth_env):
    env, email = auth_env, 'paused-registration@example.test'
    require(request_registration(env, email), 202)
    token = last_mail(env, 'verify_email', email)['token']
    env.app.state.auth.registration_enabled = False
    reject(env, env.browser, 'POST', '/api/auth/verify-email', statuses=(403,),
           json={'token': token, 'new_password': PASSWORD, **CONSENT})
    assert env.browser.post('/api/auth/verification/resend', json={'email': email}).status_code == 403
    env.app.state.auth.registration_enabled = True
    require(env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT}), 200)


def test_single_page_token_attempt_budget_is_finite(auth_env):
    env = auth_env
    env.browser.refresh()
    replies = [env.browser.post('/api/auth/verify-email',
                               json={'token': 'synthetic-invalid-' + str(index), 'new_password': PASSWORD, **CONSENT})
               for index in range(7)]
    assert [response.status_code for response in replies[:5]] == [400] * 5
    assert [response.status_code for response in replies[5:]] == [429] * 2
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0


def test_verification_token_expiry_is_server_checked(auth_env):
    env, email = auth_env, 'verification-expired@example.test'
    env.app.state.auth.settings['verification_seconds'] = 30
    require(request_registration(env, email), 202)
    token = last_mail(env, 'verify_email', email)['token']
    env.clock.advance(31)
    env.browser.refresh()
    assert env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT}).status_code == 400


def test_periodic_activity_cannot_extend_absolute_session_lifetime(auth_env):
    env, email = auth_env, 'absolute-expiry@example.test'
    env.app.state.auth.settings.update(session_idle_seconds=60, session_absolute_seconds=90)
    register(env, email)
    require(login(env, email), 200)
    for _ in range(2):
        env.clock.advance(30)
        assert env.browser.get('/api/auth/me').status_code == 200
    env.clock.advance(31)
    assert env.browser.get('/api/auth/me').status_code == 401


def test_sending_mail_does_not_hold_sqlite_write_transaction(auth_env):
    env = auth_env
    original_send = env.mail.send
    lock_checks = []
    def checked_send(message):
        with sqlite3.connect(env.db.path, timeout=0.1) as probe:
            probe.execute('BEGIN IMMEDIATE')
            probe.rollback()
            lock_checks.append(True)
        original_send(message)
    env.mail.send = checked_send
    require(request_registration(env, 'mail-lock@example.test'), 202)
    assert lock_checks == [True]
    assert len(env.mail.messages) == 1


def test_login_database_failure_does_not_revoke_existing_session_or_issue_cookie(auth_env):
    env, email = auth_env, 'login-db-failure@example.test'
    register(env, email)
    require(login(env, email), 200)
    original_cookie = env.client.cookies.get('__Host-szy_session')
    with env.db.connect() as conn:
        conn.execute("CREATE TRIGGER login_injected_failure BEFORE INSERT ON auth_sessions "
                     "BEGIN SELECT RAISE(ABORT,'synthetic login failure'); END")
    before = business_state(env)
    try:
        response = login(env, email)
        assert response.status_code == 503
        assert not response.headers.get_list('set-cookie')
        assert env.client.cookies.get('__Host-szy_session') == original_cookie
        assert business_state(env) == before
        assert env.browser.get('/api/auth/me').status_code == 200
    finally:
        with env.db.connect() as conn:
            conn.execute('DROP TRIGGER login_injected_failure')


def test_reset_database_failure_keeps_old_password_sessions_and_token_usable(auth_env):
    env, email = auth_env, 'reset-db-failure@example.test'
    register(env, email)
    require(login(env, email), 200)
    resetter = another_browser(env)
    env.clock.advance(61)
    require(resetter.post('/api/auth/password/forgot', json={'email': email}), 202)
    token = last_mail(env, 'password_reset', email)['token']
    with env.db.connect() as conn:
        conn.execute("CREATE TRIGGER reset_injected_failure BEFORE UPDATE OF password_hash ON auth_accounts "
                     "BEGIN SELECT RAISE(ABORT,'synthetic reset failure'); END")
    try:
        response = resetter.post('/api/auth/password/reset', json={'token': token, 'new_password': NEXT_PASSWORD})
        assert response.status_code == 503
        assert env.browser.get('/api/auth/me').status_code == 200
    finally:
        with env.db.connect() as conn:
            conn.execute('DROP TRIGGER reset_injected_failure')
    assert resetter.post('/api/auth/password/reset', json={'token': token, 'new_password': NEXT_PASSWORD}).status_code == 204
    assert env.browser.get('/api/auth/me').status_code == 401


def test_logout_all_and_session_management_do_not_accept_foreign_session_id(tenants):
    env = tenants
    a, b = env.by_side['A'], env.by_side['B']
    sessions = require(b.get('/api/auth/sessions'), 200)
    assert sessions and all('token' not in json.dumps(item) for item in sessions)
    reject(env, a, 'DELETE', '/api/auth/sessions/' + sessions[0]['id'])
    second = another_browser(env)
    require(login(env, 'synthetic-A@example.test', second), 200)
    assert a.post('/api/auth/logout-all').status_code == 204
    assert a.get('/api/auth/me').status_code == 401
    assert second.get('/api/auth/me').status_code == 401
    assert b.get('/api/auth/me').status_code == 200


def test_reauthentication_required_after_grace_before_logout_all(auth_env):
    env, email = auth_env, 'reauth@example.test'
    register(env, email)
    require(login(env, email), 200)
    env.clock.advance(301)
    response = env.browser.post('/api/auth/logout-all')
    assert response.status_code == 403 and response.json()['error']['code'] == 'reauthentication_required'
    assert env.browser.post('/api/auth/reauthenticate', json={'password': NEXT_PASSWORD}).status_code == 401
    assert env.browser.post('/api/auth/reauthenticate', json={'password': PASSWORD}).status_code == 204
    assert env.browser.post('/api/auth/logout-all').status_code == 204


def test_account_rate_limit_survives_application_restart(tmp_path):
    settings = {'rate_ip_limit': 100, 'rate_email_limit': 2}
    with environment(tmp_path, settings=settings) as env:
        for _ in range(2):
            assert login(env, 'restart-limit@example.test').status_code == 401
        assert login(env, 'different-account@example.test').status_code == 401
        restarted = create_app(env.root, frontend_dist=env.dist, auth_method='email', auth_enabled=True, registration_enabled=True,
                               auth_origin=ORIGIN, auth_clock=env.clock, auth_settings=settings, mail_sink=env.mail)
        with TestClient(restarted, base_url=ORIGIN, raise_server_exceptions=False) as fresh:
            browser = Browser(fresh)
            limited = browser.post('/api/auth/login', json={'email': 'restart-limit@example.test', 'password': PASSWORD})
            assert limited.status_code == 429
            assert int(limited.headers['Retry-After']) > 0
            env.clock.advance(61)
            assert browser.post('/api/auth/login', json={'email': 'restart-limit@example.test', 'password': PASSWORD}).status_code == 401


def test_mail_routes_share_recipient_budget_instead_of_path_rotation(tmp_path):
    with environment(tmp_path, settings={'rate_ip_limit': 100, 'rate_email_limit': 2}) as env:
        email = 'shared-budget@example.test'
        register(env, email)
        require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)
        response = env.browser.post('/api/auth/verification/resend', json={'email': email})
        assert response.status_code == 429
        assert len([message for message in env.mail.messages if message['kind'] in {'verify_email', 'password_reset'}]) == 2
        env.clock.advance(61)
        require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)


def test_password_change_revokes_all_sessions_and_sends_security_notification(auth_env):
    env, email = auth_env, 'password-change@example.test'
    register(env, email)
    require(login(env, email), 200)
    other = another_browser(env)
    require(login(env, email, other), 200)
    assert env.browser.post('/api/auth/password/change',
                            json={'current_password': PASSWORD, 'new_password': NEXT_PASSWORD}).status_code == 204
    assert env.browser.get('/api/auth/me').status_code == 401
    assert other.get('/api/auth/me').status_code == 401
    notice = last_mail(env, 'password_changed', email)
    assert 'token' not in notice and PASSWORD not in json.dumps(notice) and NEXT_PASSWORD not in json.dumps(notice)
    env.browser.refresh()
    require(login(env, email, password=NEXT_PASSWORD), 200)


def test_reset_notification_mail_failure_does_not_undo_password_change(auth_env):
    env, email = auth_env, 'notification-failure@example.test'
    register(env, email)
    env.clock.advance(61)
    require(env.browser.post('/api/auth/password/forgot', json={'email': email}), 202)
    token = last_mail(env, 'password_reset', email)['token']
    env.mail.fail = True
    assert env.browser.post('/api/auth/password/reset', json={'token': token, 'new_password': NEXT_PASSWORD}).status_code == 204
    env.mail.fail = False
    assert login(env, email, password=PASSWORD).status_code == 401
    require(login(env, email, password=NEXT_PASSWORD), 200)


def test_delivered_token_is_unusable_when_mail_status_commit_failed(auth_env):
    env, email = auth_env, 'mail-status-failure@example.test'
    with env.db.connect() as conn:
        conn.execute("CREATE TRIGGER sent_injected_failure BEFORE UPDATE OF status ON auth_mail_tasks "
                     "WHEN NEW.status='sent' BEGIN SELECT RAISE(ABORT,'synthetic sent status failure'); END")
    try:
        require(request_registration(env, email), 202)
        token = last_mail(env, 'verify_email', email)['token']
        assert env.browser.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT}).status_code == 400
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM auth_mail_tasks WHERE status='sent'").fetchone()[0] == 0
    finally:
        with env.db.connect() as conn:
            conn.execute('DROP TRIGGER sent_injected_failure')
    env.clock.advance(61)
    require(env.browser.post('/api/auth/verification/resend', json={'email': email}), 202)
    current = last_mail(env, 'verify_email', email)['token']
    assert current != token
    require(env.browser.post('/api/auth/verify-email', json={'token': current, 'new_password': PASSWORD, **CONSENT}), 200)


def test_registration_defaults_closed_and_production_auth_cannot_start(tmp_path):
    """不得仅依靠测试夹具主动传 False 来证明默认关闭。"""
    dist = tmp_path / 'safe-dist'
    dist.mkdir()
    (dist / 'index.html').write_text('<!doctype html><html><body>合成测试</body></html>', encoding='utf-8')
    app = create_app(tmp_path / 'closed-default', frontend_dist=dist,
                     auth_method='email', auth_enabled=True, auth_origin=ORIGIN, app_env='development')
    with TestClient(app, base_url=ORIGIN) as client:
        browser = Browser(client)
        config = require(browser.get('/api/config'), 200)
        assert config['auth_enabled'] is True and config['registration_enabled'] is False
        assert browser.post('/api/auth/register', json={'email': 'closed-default@example.test', **CONSENT}).status_code == 403
        assert app.state.auth.mail_sink.messages == []
        with app.state.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
    root = tmp_path / 'production-forbidden'
    forbidden = create_app(root, frontend_dist=dist, auth_method='email', auth_enabled=True, registration_enabled=True,
                           auth_origin=ORIGIN, app_env='production')
    with pytest.raises(RuntimeError, match='禁止生产启用'):
        with TestClient(forbidden, base_url=ORIGIN):
            pytest.fail('本轮认证不应在 production 模式启动')
    assert not (root / 'app.sqlite3').exists()


def test_configured_legacy_token_cannot_authenticate_or_claim_existing_legacy_workspace(tmp_path, monkeypatch):
    legacy_token = 'stage05d-synthetic-legacy-' + 'x' * 40
    monkeypatch.setenv('ADMIN_TOKEN', legacy_token)
    with environment(tmp_path) as env:
        env.db.provision_workspace('legacy-admin', 'legacy-workspace')
        for path in ['/api/admin/projects', '/api/admin/storage']:
            reject(env, env.browser, 'GET', path, statuses=(401,),
                   headers={'Authorization': 'Bearer ' + legacy_token})
        email = 'fresh-independent-owner@example.test'
        register(env, email)
        identity = require(login(env, email), 200)
        assert identity['user']['id'] != 'legacy-admin'
        assert identity['workspace']['id'] != 'legacy-workspace'
        with env.db.connect() as conn:
            assert conn.execute('SELECT owner_user_id FROM workspaces WHERE id=?', ('legacy-workspace',)).fetchone()[0] == 'legacy-admin'
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 2


@pytest.mark.parametrize('method,path,kwargs', [
    ('GET', '/api/admin/projects', {}),
    ('POST', '/api/admin/course-tables', {'json': {'name': '业务事务复查'}}),
])
@pytest.mark.parametrize('mutation', ['epoch', 'revoked', 'expired'])
def test_business_transaction_rechecks_session_after_dependency_auth(auth_env, method, path, kwargs, mutation):
    """真实 Cookie 已通过依赖后，在活动时间写入点使会话失效，业务必须再拒绝。"""
    env, email = auth_env, 'second-check@example.test'
    register(env, email)
    require(login(env, email), 200)
    statements = {
        'epoch': 'UPDATE auth_accounts SET auth_epoch=auth_epoch+1 WHERE user_id=NEW.user_id;',
        'revoked': 'UPDATE auth_sessions SET revoked_at=NEW.last_seen_at WHERE id=NEW.id;',
        'expired': 'UPDATE auth_sessions SET absolute_expires_at=NEW.last_seen_at WHERE id=NEW.id;',
    }
    with env.db.connect() as conn:
        conn.execute('CREATE TRIGGER revoke_between_auth_and_business AFTER UPDATE OF last_seen_at ON auth_sessions '
                     'BEGIN ' + statements[mutation] + ' END')
    try:
        reject(env, env.browser, method, path, statuses=(401,), **kwargs)
    finally:
        with env.db.connect() as conn:
            conn.execute('DROP TRIGGER revoke_between_auth_and_business')


def test_verification_cannot_consume_before_mail_sender_completes(auth_env):
    """邮件适配器执行中拿到的 secret 仍不能提前消费 prepared 任务。"""
    env, email = auth_env, 'prepared-not-sent@example.test'
    checker = another_browser(env)
    checker.refresh()
    original_send, premature = env.mail.send, []
    def checked_send(message):
        original_send(message)
        premature.append(checker.post('/api/auth/verify-email', json={
            'token': message['token'], 'new_password': PASSWORD, **CONSENT}).status_code)
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
    env.mail.send = checked_send
    require(request_registration(env, email), 202)
    assert premature == [400]
    token = last_mail(env, 'verify_email', email)['token']
    require(checker.post('/api/auth/verify-email', json={'token': token, 'new_password': PASSWORD, **CONSENT}), 200)





