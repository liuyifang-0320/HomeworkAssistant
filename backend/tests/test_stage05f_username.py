"""用户名与一次性恢复码：真实 Cookie、SQLite、Workspace、文件业务。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.db import Database, provision_workspace
from app.account_lifecycle import set_workspace_status
from app.username_schema import prepare_username_database
from app.username_auth import normalize_username, recovery_digest
from app.tenancy import TenantContext, validate_context
from test_stage05d_security import Browser, Clock, PASSWORD, NEXT_PASSWORD, ORIGIN, require
from test_stage05c_isolation import import_table, create_project, submit, export


class ForbiddenMail:
    def send(self, message):
        pytest.fail('用户名默认模式不得发送邮件')


@contextmanager
def username_env(tmp_path, *, registration=True, settings=None):
    root, dist = tmp_path / uuid4().hex, tmp_path / ('dist-' + uuid4().hex)
    dist.mkdir()
    (dist/'index.html').write_text('<!doctype html><html>用户名合成测试</html>',encoding='utf-8')
    clock = Clock()
    app = create_app(root, frontend_dist=dist, auth_enabled=True, registration_enabled=registration,
                     auth_origin=ORIGIN, auth_clock=clock, mail_sink=ForbiddenMail(),
                     auth_settings={'rate_ip_limit':10000,'rate_email_limit':10000,**(settings or {})},
                     public_get_rate_limit=10000, public_post_rate_limit=10000)
    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as client:
        env = SimpleNamespace(app=app,db=app.state.db,root=root,dist=dist,clock=clock,client=client,
                              browser=Browser(client),browsers=[])
        try:
            yield env
        finally:
            for browser in env.browsers:
                browser.client.close()


@pytest.fixture
def env(tmp_path):
    with username_env(tmp_path) as item:
        yield item


def separate(env):
    browser = Browser(TestClient(env.app,base_url=ORIGIN,raise_server_exceptions=False))
    env.browsers.append(browser)
    browser.refresh()
    return browser


def register(env, username='alice', *, browser=None, password=PASSWORD):
    browser = browser or env.browser
    result = require(browser.post('/api/auth/register',json={'username':username,'password':password,'confirm_password':password}),201)
    browser.csrf = result['csrf_token']
    return result


def login(env, username='alice', *, browser=None, password=PASSWORD):
    browser = browser or env.browser
    return browser.post('/api/auth/login',json={'username':username,'password':password})


def reset(browser, username, code, *, password=NEXT_PASSWORD):
    return browser.post('/api/auth/recovery/reset',json={'username':username,'recovery_code':code,
                        'new_password':password,'confirm_password':password})


def counts(env):
    with env.db.connect() as conn:
        return [conn.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
                for table in ('users','workspaces','auth_accounts','auth_recovery_codes','auth_sessions')]


def test_default_username_register_direct_login_one_workspace_and_no_fake_email(env):
    result = register(env,'同学甲')
    assert result['user']['username'] == '同学甲' and result['user']['email'] is None
    assert result['user']['identity_method'] == 'username' and result['user']['email_verified'] is False
    assert len(result['recovery_code']) == 43 and len(result['csrf_token']) == 64
    assert counts(env) == [1,1,1,1,1]
    assert require(env.browser.get('/api/auth/me'),200)['user'] == result['user']
    config = require(env.client.get('/api/config'),200)
    assert config['auth_method'] == 'username' and config['registration_enabled'] is True
    assert env.client.cookies.get('__Host-szy_session')
    assert not env.client.cookies.get('__Host-szy_preauth')
    with env.db.connect() as conn:
        row = conn.execute('SELECT * FROM auth_accounts').fetchone()
        assert row['email_display'] is None and row['email_normalized'] is None and row['verified_at'] is None
        assert conn.execute('SELECT COUNT(*) FROM auth_mail_tasks').fetchone()[0] == 0
        assert conn.execute('SELECT version FROM schema_version').fetchone()[0] == 10
    assert result['recovery_code'].encode() not in env.db.path.read_bytes()
    assert PASSWORD.encode() not in env.db.path.read_bytes()


def test_register_response_does_not_repeat_recovery_code_or_hash_on_me_or_login(env):
    result = register(env)
    raw_code = result['recovery_code']
    for response in (env.browser.get('/api/auth/me'),env.browser.get('/api/auth/sessions'),env.browser.get('/api/account/summary')):
        assert response.status_code == 200
        assert raw_code not in response.text and recovery_digest(raw_code) not in response.text
        assert 'code_hash' not in response.text
    require(env.browser.post('/api/auth/logout'),204)
    env.browser.refresh()
    result = require(login(env),200)
    assert 'recovery_code' not in result


@pytest.mark.parametrize('name', ['ab','a'*33,'abc def','a\u200bbc','a\u202ebc','a\x00bc','a/b','a@b','a.b','a\nb'])
def test_invalid_or_invisible_username_does_not_create_identity(env,name):
    assert env.browser.post('/api/auth/register',json={'username':name,'password':PASSWORD,'confirm_password':PASSWORD}).status_code == 422
    assert counts(env) == [0,0,0,0,0]


@pytest.mark.parametrize('name', ['admin','root','support','学生甲','123','Ab_c-09'])
def test_names_have_no_implicit_privilege(env,name):
    result = register(env,name)
    assert require(env.browser.get('/api/admin/projects'),200) == []
    assert result['scope'] == 'full' and counts(env)[0:2] == [1,1]


def test_nfkc_casefold_uniqueness_and_login_are_consistent(env):
    first = register(env,'Ａｌｉｃｅ')
    assert first['user']['username'] == 'Alice'
    other = separate(env)
    assert other.post('/api/auth/register',json={'username':'ALICE','password':PASSWORD,'confirm_password':PASSWORD}).status_code == 409
    assert counts(env) == [1,1,1,1,1]
    result = require(login(env,'alice',browser=other),200)
    assert result['workspace'] == first['workspace']


def test_registration_mismatch_and_password_policy_leave_no_partial_state(env):
    for password,confirmation in ((PASSWORD,NEXT_PASSWORD),('short','short')):
        assert env.browser.post('/api/auth/register',json={'username':'alice','password':password,'confirm_password':confirmation}).status_code == 422
        assert counts(env) == [0,0,0,0,0]


def test_password_spaces_are_significant_and_not_trimmed(env):
    password = '  ' + PASSWORD + '  '
    register(env,password=password)
    require(env.browser.post('/api/auth/logout'),204)
    env.browser.refresh()
    assert login(env,password=PASSWORD).status_code == 401
    require(login(env,password=password),200)


def test_registration_closed_and_explicit_ops_disable_fail_closed(tmp_path):
    with username_env(tmp_path,registration=False) as env:
        assert env.browser.post('/api/auth/register',json={'username':'alice','password':PASSWORD,'confirm_password':PASSWORD}).status_code == 403
        assert counts(env) == [0,0,0,0,0]
    with pytest.raises(ValueError):
        create_app(tmp_path/'invalid',auth_enabled=True,auth_method='username',operations_enabled=False,auth_origin=ORIGIN)


def test_parallel_same_username_register_has_one_user_and_workspace(env):
    browsers = [separate(env),separate(env)]
    def attempt(browser):
        return browser.post('/api/auth/register',json={'username':'Parallel','password':PASSWORD,'confirm_password':PASSWORD})
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt,browsers))
    assert sorted(item.status_code for item in results) == [201,409]
    assert counts(env) == [1,1,1,1,1]


def test_registration_database_failure_rolls_back_workspace_and_preauth(env,monkeypatch):
    import app.username_auth as module
    original = module.new_recovery
    def fail_recovery(*args):
        raise sqlite3.OperationalError('synthetic failure after workspace insert')
    monkeypatch.setattr(module,'new_recovery',fail_recovery)
    result = env.browser.post('/api/auth/register',json={'username':'alice','password':PASSWORD,'confirm_password':PASSWORD})
    assert result.status_code == 503
    assert counts(env) == [0,0,0,0,0]
    monkeypatch.setattr(module,'new_recovery',original)
    register(env)
    assert counts(env) == [1,1,1,1,1]


def test_username_register_rotates_opaque_session_and_ignores_bearer(env):
    a = register(env,'alice')
    old_cookie = env.client.cookies.get('__Host-szy_session')
    b = register(env,'bravo')
    assert old_cookie != env.client.cookies.get('__Host-szy_session') and a['workspace'] != b['workspace']
    old = separate(env)
    old.client.cookies.set('__Host-szy_session',old_cookie,domain='127.0.0.1',path='/')
    assert old.get('/api/auth/me').status_code == 401
    assert old.get('/api/admin/projects',headers={'Authorization':'Bearer '+'x'*64}).status_code == 401


@pytest.mark.parametrize('path', ['/api/auth/verification/resend','/api/auth/verify-email',
                                  '/api/auth/password/forgot','/api/auth/password/reset'])
def test_default_username_has_no_email_only_api(env,path):
    assert env.browser.post(path,json={'email':'a@example.test'}).status_code == 404


def test_username_login_cannot_be_accessed_with_old_email_payload(env):
    register(env)
    require(env.browser.post('/api/auth/logout'),204)
    env.browser.refresh()
    assert env.browser.post('/api/auth/login',json={'email':'alice@example.test','password':PASSWORD}).status_code == 422
    assert env.browser.post('/api/auth/register',json={'email':'alice@example.test'}).status_code == 422


def test_a_b_business_isolation_reuses_existing_submissions_excel_qr_and_zip(env):
    a = register(env,'alice')
    table = require(import_table(env.browser),201)
    project,_ = create_project(env.browser,table)
    require(submit(env.client,project,b'synthetic username submission'),201)
    export(env.browser,project)
    other = separate(env)
    b = register(env,'bravo',browser=other)
    assert a['workspace'] != b['workspace']
    assert require(other.get('/api/admin/projects'),200) == []
    assert other.get('/api/admin/projects/'+project['id']).status_code == 404
    assert other.get('/api/admin/course-tables/'+table['id']+'/download').status_code == 404
    assert env.browser.get('/api/admin/projects/'+project['id']).status_code == 200


def test_csrf_is_required_for_register_reset_and_authenticated_rotation(env):
    env.browser.refresh()
    payload = {'username':'alice','password':PASSWORD,'confirm_password':PASSWORD}
    assert env.client.post('/api/auth/register',json=payload).status_code == 403
    assert env.browser.post('/api/auth/register',json=payload,headers={'Origin':'https://attacker.example'}).status_code == 403
    result = register(env)
    assert env.client.post('/api/auth/recovery/rotate',json={'password':PASSWORD}).status_code == 403
    anonymous = separate(env)
    assert anonymous.client.post('/api/auth/recovery/reset',json={'username':'alice','recovery_code':result['recovery_code'],
        'new_password':NEXT_PASSWORD,'confirm_password':NEXT_PASSWORD}).status_code == 403


def test_recovery_reset_consumes_code_revokes_all_sessions_and_no_auto_login(env):
    first = register(env)
    second = separate(env)
    require(login(env,browser=second),200)
    other = separate(env)
    b = register(env,'bravo',browser=other)
    anonymous = separate(env)
    response = reset(anonymous,'alice',first['recovery_code'])
    result = require(response,200)
    assert response.headers['cache-control'] == 'no-store'
    assert result['next'] == 'login' and result['recovery_code'] != first['recovery_code']
    assert anonymous.get('/api/auth/me').status_code == 401
    assert env.browser.get('/api/auth/me').status_code == 401 and second.get('/api/auth/me').status_code == 401
    assert require(other.get('/api/auth/me'),200)['workspace'] == b['workspace']
    anonymous.refresh()
    assert reset(anonymous,'alice',first['recovery_code']).status_code == 401
    require(login(env,browser=anonymous,password=NEXT_PASSWORD),200)
    assert counts(env)[0:3] == [2,2,2]
    raw = env.db.path.read_bytes()
    assert first['recovery_code'].encode() not in raw and result['recovery_code'].encode() not in raw


def test_recovery_unknown_user_and_bad_code_use_same_neutral_response(env):
    register(env)
    anonymous = separate(env)
    first = reset(anonymous,'alice','synthetic-bad-code')
    second = reset(anonymous,'unknown-user','synthetic-bad-code')
    assert first.status_code == second.status_code == 401
    assert first.json()['error']['code'] == second.json()['error']['code'] == 'invalid_recovery'
    assert first.json()['error']['message'] == second.json()['error']['message']


def test_recovery_code_cannot_be_used_for_another_workspace(env):
    a = register(env)
    b = register(env,'bravo',browser=separate(env))
    anonymous = separate(env)
    assert reset(anonymous,'bravo',a['recovery_code']).status_code == 401
    require(reset(anonymous,'alice',a['recovery_code']),200)
    assert b['workspace'] != a['workspace'] and counts(env)[0:3] == [2,2,2]


def test_parallel_recovery_code_consumption_has_exactly_one_winner(env):
    result = register(env)
    browsers = [separate(env),separate(env)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda browser:reset(browser,'alice',result['recovery_code']),browsers))
    assert sorted(response.status_code for response in results) == [200,401]
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NOT NULL').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NULL AND revoked_at IS NULL').fetchone()[0] == 1
        assert conn.execute('SELECT auth_epoch FROM auth_accounts').fetchone()[0] == 1


def test_rotation_requires_password_and_session_csrf_and_invalidates_only_old_code(env):
    original = register(env)
    assert env.browser.post('/api/auth/recovery/rotate',json={'password':'wrong'}).status_code == 401
    assert env.browser.post('/api/auth/recovery/rotate',json={}).status_code == 422
    result = require(env.browser.post('/api/auth/recovery/rotate',json={'password':PASSWORD}),200)
    assert result['recovery_code'] != original['recovery_code']
    assert env.browser.get('/api/auth/me').status_code == 200
    anonymous = separate(env)
    assert reset(anonymous,'alice',original['recovery_code']).status_code == 401
    require(reset(anonymous,'alice',result['recovery_code']),200)


def test_registration_off_does_not_block_existing_account_recovery_or_create_workspace(env):
    original = register(env)
    env.app.state.auth.registration_enabled = False
    anonymous = separate(env)
    require(reset(anonymous,'alice',original['recovery_code']),200)
    assert counts(env)[0:3] == [1,1,1]


@pytest.mark.parametrize('status', ['suspended','deletion_pending'])
def test_frozen_or_closed_identity_cannot_recover_and_does_not_consume_code(env,status):
    original = register(env)
    set_workspace_status(env.db,original['workspace']['id'],status,actor='synthetic-operator',reason='本地恢复边界',clock=env.clock)
    anonymous = separate(env)
    assert reset(anonymous,'alice',original['recovery_code']).status_code == 401
    with env.db.connect() as conn:
        assert conn.execute('SELECT used_at FROM auth_recovery_codes').fetchone()[0] is None


def test_recovery_failure_rolls_back_password_epoch_and_consumption(env,monkeypatch):
    import app.username_auth as module
    result = register(env)
    anonymous = separate(env)
    original = module.new_recovery
    def failure(*args):
        raise sqlite3.OperationalError('synthetic new code storage failure')
    monkeypatch.setattr(module,'new_recovery',failure)
    assert reset(anonymous,'alice',result['recovery_code']).status_code == 503
    with env.db.connect() as conn:
        assert conn.execute('SELECT used_at FROM auth_recovery_codes').fetchone()[0] is None
        assert conn.execute('SELECT auth_epoch FROM auth_accounts').fetchone()[0] == 0
    assert env.browser.get('/api/auth/me').status_code == 200
    monkeypatch.setattr(module,'new_recovery',original)
    require(reset(anonymous,'alice',result['recovery_code']),200)


def test_recovery_persistent_account_limit_and_restart(env):
    result = register(env)
    env.app.state.auth.settings['rate_email_limit'] = 2
    anonymous = separate(env)
    for _ in range(2):
        assert reset(anonymous,'alice','bad-code').status_code == 401
    assert reset(anonymous,'alice',result['recovery_code']).status_code == 429
    restarted = create_app(env.root,frontend_dist=env.dist,auth_enabled=True,registration_enabled=True,
                           auth_origin=ORIGIN,auth_clock=env.clock,mail_sink=ForbiddenMail(),
                           auth_settings={'rate_ip_limit':10000,'rate_email_limit':2})
    with TestClient(restarted,base_url=ORIGIN,raise_server_exceptions=False) as client:
        browser = Browser(client)
        browser.refresh()
        assert reset(browser,'alice',result['recovery_code']).status_code == 429


def test_stale_business_context_invalid_after_recovery_epoch_change(env):
    result = register(env)
    with env.db.connect() as conn:
        row = conn.execute('SELECT s.*,w.id AS workspace_id FROM auth_sessions s JOIN workspaces w ON w.owner_user_id=s.user_id').fetchone()
    context = TenantContext(row['user_id'],row['workspace_id'],row['id'],row['auth_epoch'],env.app.state.auth.now,1800)
    require(reset(separate(env),'alice',result['recovery_code']),200)
    with env.db.connect() as conn:
        with pytest.raises(Exception):
            validate_context(conn,context)


def test_v9_to_v10_preparation_retains_ids_and_never_binds_first_username(tmp_path):
    source = tmp_path/'v9'/'app.sqlite3'
    old = Database(source,auth_enabled=True,operations_enabled=True)
    old.initialize()
    old.provision_workspace('legacy-user','legacy-space')
    before = source.read_bytes()
    target = tmp_path/'v10'/'app.sqlite3'
    result = prepare_username_database(source,target,stopped=True,isolated_copy=True)
    assert result['schema_version'] == 10 and not result['username_bound'] and not result['legacy_claimed']
    assert source.read_bytes() == before
    new = Database(target,auth_enabled=True,operations_enabled=True,auth_method='username')
    new.initialize()
    with new.connect() as conn:
        assert tuple(conn.execute('SELECT id,owner_user_id FROM workspaces').fetchone()) == ('legacy-space','legacy-user')
        assert conn.execute('SELECT COUNT(*) FROM auth_accounts').fetchone()[0] == 0
    with pytest.raises(RuntimeError):
        Database(source,auth_enabled=True,operations_enabled=True,auth_method='username').initialize()
    assert source.read_bytes() == before


def test_v10_rejects_fake_username_email_and_second_active_recovery_code(env):
    result = register(env)
    with env.db.connect() as conn:
        account = conn.execute('SELECT id FROM auth_accounts').fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE auth_accounts SET email_display='fake@example.test',email_normalized='fake@example.test' WHERE id=?",(account,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('INSERT INTO auth_recovery_codes(id,account_id,code_hash,created_at) VALUES(?,?,?,?)',
                         (uuid4().hex,account,'a'*64,env.clock().timestamp()))
