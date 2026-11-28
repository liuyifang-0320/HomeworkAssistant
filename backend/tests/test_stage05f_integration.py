"""默认用户名A/B/C真会话、全部业务和恢复码备份安全；仅新建合成目录。"""
from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.db import Database
from test_stage05d_security import Browser, another_browser, reject
from test_stage05c_isolation import require, import_table, create_project, draft, submit, export, ADMIN_ROUTES

PASSWORD = '本地用户名合成测试长密码 2026 Alpha'
NEW_PASSWORD = '本地恢复合成测试新密码 2026 Beta'
ORIGIN = 'https://127.0.0.1'
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from backup_stage04a import backup, restore, BackupError
from backup_stage05e import write_local_recovery_config, capture_restore_controls


class NoMail:
    def send(self, message):
        raise AssertionError('默认用户名模式不应调用任何邮件发送')


def register_user(browser, username):
    result = require(browser.post('/api/auth/register', json={'username': username, 'password': PASSWORD, 'confirm_password': PASSWORD}), 201)
    browser.csrf = result['csrf_token']
    assert result['user']['email'] is None and result['user']['email_verified'] is False
    assert result['user']['username'] == username and result['recovery_code']
    assert require(browser.get('/api/auth/me'), 200)['user']['id'] == result['user']['id']
    return result


@pytest.fixture
def trio(tmp_path, monkeypatch):
    for key in ['APP_ENV', 'APP_STORAGE_DIR', 'ADMIN_TOKEN', 'PUBLIC_RATE_LIMIT', 'PUBLIC_BASE_URL']:
        monkeypatch.delenv(key, raising=False)
    app = create_app(tmp_path / 'fresh-username-data', auth_enabled=True, registration_enabled=True,
                     auth_origin=ORIGIN, mail_sink=NoMail(),
                     auth_settings={'rate_ip_limit': 10000, 'rate_email_limit': 10000},
                     quota_settings={'writes_per_window': 10000}, public_get_rate_limit=10000, public_post_rate_limit=10000)
    with TestClient(app, base_url=ORIGIN) as client:
        env = SimpleNamespace(app=app, db=app.state.db, root=tmp_path / 'fresh-username-data',
                              client=client, origin=ORIGIN, browsers=[], sides={}, by_side={}, owners={})
        env.browser = Browser(client); env.browsers.append(env.browser)
        try:
            for side in 'ABC':
                browser = env.browser if side == 'A' else another_browser(env)
                env.by_side[side] = browser
                env.owners[side] = register_user(browser, '合成管理员' + side)
                table = require(import_table(browser), 201)
                project, payload = create_project(browser, table)
                require(submit(client, project, ('only-' + side + '-old').encode()), 201)
                receipt = require(submit(client, project, ('only-' + side + '-new').encode()), 201)
                with env.db.connect() as conn:
                    rows = [dict(row) for row in conn.execute('SELECT * FROM submissions WHERE project_id=? ORDER BY version_no', (project['id'],))]
                exported, package = export(browser, project)
                pending = draft(browser, {'courseId': table['id'], 'name': '同名草稿'})
                env.sides[side] = SimpleNamespace(table=table, project=project, payload=payload, receipt=receipt,
                                                 submissions=rows, export=exported, package=package, draft=pending)
            yield env
        finally:
            for browser in env.browsers[1:]: browser.client.close()


@pytest.mark.parametrize('side', list('ABC'))
def test_username_registration_direct_session_keeps_complete_business(trio, side):
    env, browser, mine = trio, trio.by_side[side], trio.sides[side]
    assert [p['id'] for p in require(browser.get('/api/admin/projects'), 200)] == [mine.project['id']]
    summary = require(browser.get('/api/account/summary'), 200)
    assert summary['username'] == '合成管理员' + side and summary['email'] is None
    assert summary['workspace_id'] == env.owners[side]['workspace']['id']
    book = openpyxl.load_workbook(BytesIO(browser.get('/api/admin/course-tables/' + mine.table['id'] + '/workbook').content))
    try:
        assert list(book.active.values)[1][-1] == '✓' and list(book.active.values)[2][-1] in {None, ''}
    finally: book.close()
    for version, row in zip(['old', 'new'], mine.submissions):
        assert browser.get('/api/admin/projects/' + mine.project['id'] + '/submissions/' + row['id'] + '/file').content == ('only-' + side + '-' + version).encode()
    with env.db.connect() as conn:
        assert conn.execute('SELECT version FROM schema_version').fetchone()[0] == 10
        assert conn.execute('SELECT COUNT(*) FROM auth_mail_tasks').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM auth_accounts WHERE email_display IS NOT NULL OR verified_at IS NOT NULL').fetchone()[0] == 0
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize(('actor', 'victim'), [(a,b) for a in 'ABC' for b in 'ABC' if a != b])
def test_username_six_direction_api_file_and_zip_isolation(trio, actor, victim):
    env, browser, mine, other = trio, trio.by_side[actor], trio.sides[actor], trio.sides[victim]
    actual = {(m,r.path) for r in env.app.routes if getattr(r,'path','').startswith('/api/admin/') for m in r.methods}
    assert actual == ADMIN_ROUTES
    pid, did, tid = other.project['id'], other.draft['id'], other.table['id']
    cases = [('GET','/api/admin/projects/'+pid,{}), ('GET','/api/admin/projects/drafts/'+did,{}),
             ('PUT','/api/admin/projects/drafts/'+did,{'json':{'payload':{'name':'拒绝'}}}),
             ('DELETE','/api/admin/projects/drafts/'+did,{}), ('PATCH','/api/admin/projects/'+pid,{'json':{'status':'closed'}}),
             ('POST','/api/admin/projects',{'json':other.payload}), ('GET','/api/admin/course-tables/'+tid,{}),
             ('GET','/api/admin/course-tables/'+tid+'/workbook',{}), ('GET','/api/admin/projects/'+pid+'/exports/preview',{}),
             ('POST','/api/admin/projects/'+pid+'/exports',{'json':{'snapshot_id':other.export['snapshot_id']}}),
             ('GET','/api/admin/projects/'+pid+'/exports/'+other.export['export_id']+'/file',{})]
    for row in other.submissions:
        for parent in [pid,mine.project['id']]: cases.append(('GET','/api/admin/projects/'+parent+'/submissions/'+row['id']+'/file',{}))
    for method,path,kwargs in cases: reject(env,browser,method,path,**kwargs)
    reject(env,browser,'GET','/api/admin/projects/'+pid,headers={'X-Workspace-ID':env.owners[victim]['workspace']['id'],'X-Role':'superadmin'})


def test_v10_backup_preserves_current_code_but_never_revives_rotated_code(trio, tmp_path):
    env, browser = trio, trio.browser
    write_local_recovery_config(env.root, schema_version=10)
    controls = tmp_path/'same-controls.json'
    capture_restore_controls(env.root, controls, stopped=True, isolated_copy=True)
    archive = tmp_path/'private-v10-backup.zip'
    backup(env.root, env.root/'files', archive, stopped=True)
    restored = tmp_path/'restored-current'
    restore(archive, restored, operational_controls=controls)
    db = Database(restored/'app.sqlite3', auth_enabled=True, operations_enabled=True, auth_method='username')
    db.initialize()
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NULL AND revoked_at IS NULL').fetchone()[0] == 3
        assert conn.execute('SELECT COUNT(*) FROM auth_sessions WHERE revoked_at IS NULL').fetchone()[0] == 0
    code = require(browser.post('/api/auth/recovery/rotate', json={'password':PASSWORD}),200)['recovery_code']
    assert code != env.owners['A']['recovery_code']
    latest = tmp_path/'latest-controls.json'
    capture_restore_controls(env.root, latest, stopped=True, isolated_copy=True)
    with pytest.raises(BackupError): restore(archive,tmp_path/'would-revive-old-code',operational_controls=latest)
    assert not (tmp_path/'would-revive-old-code').exists()


def test_restored_valid_code_can_recover_without_email_and_never_replay(trio, tmp_path):
    env = trio
    write_local_recovery_config(env.root, schema_version=10)
    controls, archive = tmp_path/'controls.json',tmp_path/'sensitive.zip'
    capture_restore_controls(env.root, controls, stopped=True, isolated_copy=True)
    backup(env.root,env.root/'files',archive,stopped=True)
    target=tmp_path/'restored'
    restore(archive,target,operational_controls=controls)
    app=create_app(target,auth_enabled=True,auth_origin=ORIGIN,mail_sink=NoMail())
    with TestClient(app,base_url=ORIGIN) as client:
        browser=Browser(client)
        body={'username':'合成管理员A','recovery_code':env.owners['A']['recovery_code'],'new_password':NEW_PASSWORD,'confirm_password':NEW_PASSWORD}
        result=require(browser.post('/api/auth/recovery/reset',json=body),200)
        assert result['recovery_code'] != body['recovery_code'] and browser.get('/api/auth/me').status_code==401
        browser.refresh()  # 成功重置清除 preauth Cookie；重放须取得新 CSRF 才能检验已用码。
        assert browser.post('/api/auth/recovery/reset',json=body).status_code==401
        response=require(browser.post('/api/auth/login',json={'username':'合成管理员A','password':NEW_PASSWORD}),200)
        browser.csrf=response['csrf_token']
        assert response['workspace']['id']==env.owners['A']['workspace']['id']
        assert [p['id'] for p in require(browser.get('/api/admin/projects'),200)]==[env.sides['A'].project['id']]


def test_freeze_revokes_recovery_code_even_after_later_resume(trio):
    from app.account_lifecycle import set_workspace_status
    env=trio
    workspace=env.owners['A']['workspace']['id']
    for status in ('suspended','active'):
        set_workspace_status(env.db,workspace,status,actor='本地合成运维',reason='冻结与恢复边界测试')
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_recovery_codes r JOIN auth_accounts a ON a.id=r.account_id WHERE a.user_id=? AND r.revoked_at IS NULL', (env.owners['A']['user']['id'],)).fetchone()[0]==0
    env.browser.refresh()
    result=env.browser.post('/api/auth/recovery/reset',json={'username':'合成管理员A', 'recovery_code':env.owners['A']['recovery_code'], 'new_password':NEW_PASSWORD, 'confirm_password':NEW_PASSWORD})
    assert result.status_code==401
    require(env.browser.post('/api/auth/login',json={'username':'合成管理员A','password':PASSWORD}),200)
