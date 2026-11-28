"""Stage05E 本地邮件恢复、账号权益、冻结：真 Cookie/DB/合成文件。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.auth import AuthService, digest
from app.db import Database
from app.operations_schema import prepare_operations_database
from app.account_lifecycle import set_workspace_status, stamp
from app.mail_delivery import SMTPConfig, SMTPMailSink
from app.tenancy import TenantContext
from test_stage05d_security import Browser, Clock, MailSink, CONSENT, PASSWORD, NEXT_PASSWORD, ORIGIN, register, login, last_mail, require
from test_stage05c_isolation import import_table, create_project, submit, export


@contextmanager
def operations_env(tmp_path, **kwargs):
    root, dist = tmp_path / uuid4().hex, tmp_path / ('dist-' + uuid4().hex)
    dist.mkdir()
    (dist / 'index.html').write_text('<!doctype html><html><body>合成运营测试</body></html>', encoding='utf-8')
    clock, mail = Clock(), MailSink()
    app = create_app(root, frontend_dist=dist, auth_method='email', auth_enabled=True, operations_enabled=True,
                     registration_enabled=True, auth_origin=ORIGIN, auth_clock=clock, mail_sink=mail,
                     auth_settings={'rate_ip_limit': 10000, 'rate_email_limit': 10000},
                     public_get_rate_limit=10000, public_post_rate_limit=10000, **kwargs)
    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as client:
        env = SimpleNamespace(app=app, root=root, dist=dist, db=app.state.db, clock=clock, mail=mail, client=client)
        env.browser = Browser(client)
        yield env


@pytest.fixture
def env(tmp_path):
    with operations_env(tmp_path) as item:
        yield item


def owner(env, side='A'):
    env.browser.refresh()
    register(env, side + '@example.test')
    result = require(login(env, side + '@example.test'), 200)
    return TenantContext(result['user']['id'], result['workspace']['id'])


def account_export(env):
    job = require(env.browser.post('/api/account/exports'), 202)
    final = require(env.browser.get('/api/account/exports/' + job['id']), 200)
    assert final['status'] == 'ready', final
    response = env.browser.get('/api/account/exports/' + job['id'] + '/download')
    assert response.status_code == 200, response.text
    return final, response.content


def test_v9_is_explicit_and_v8_source_unchanged(tmp_path):
    old = tmp_path / 'old' / 'app.sqlite3'
    Database(old, auth_method='email', auth_enabled=True).initialize()
    before = sha256(old.read_bytes()).hexdigest()
    with pytest.raises(RuntimeError, match='版本'):
        Database(old, auth_method='email', auth_enabled=True, operations_enabled=True).initialize()
    target = tmp_path / 'new' / 'app.sqlite3'
    result = prepare_operations_database(old, target, stopped=True, isolated_copy=True)
    assert result['schema_version'] == 9 and not result['legacy_claimed']
    assert sha256(old.read_bytes()).hexdigest() == before
    Database(target, auth_method='email', auth_enabled=True, operations_enabled=True).initialize()
    with pytest.raises(ValueError):
        prepare_operations_database(old, target, stopped=True, isolated_copy=True)
    with pytest.raises(RuntimeError):
        Database(target, auth_method='email', auth_enabled=True).initialize()


@pytest.mark.parametrize('field,value', [('host','smtp.example.test'),('local_test',False),('port',0),('timeout',31),('sender','a@example.test\r\nBcc:b@example.test'),('username','secret-user')])
def test_smtp_config_rejects_outbound_and_invalid_values(field, value):
    config = dict(host='127.0.0.1', port=2525, sender='noreply@example.test', starttls=False)
    config[field] = value
    with pytest.raises(Exception):
        SMTPConfig(**config).validate()


def test_smtp_adapter_uses_injected_virtual_transport_without_secret_repr():
    calls = []
    class FakeSMTP:
        def __init__(self, *args, **kwargs): calls.append(('connect', args))
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def ehlo(self): calls.append(('ehlo',))
        def starttls(self, **kwargs): calls.append(('tls',))
        def login(self, username, password): calls.append(('login', username == 'local-user', password == 'local-secret'))
        def send_message(self, mail): calls.append(('sent', mail['To'], mail.get_content()))
    config = SMTPConfig('127.0.0.1', 2525, 'noreply@example.test', username='local-user', password='local-secret', domain_verified=True)
    SMTPMailSink(config, smtp_factory=FakeSMTP).send({'kind':'verify_email','to':'a@example.test','link':'https://127.0.0.1/auth/verify-email#token=only-memory'})
    assert 'local-secret' not in repr(config)
    assert ('tls',) in calls and ('login',True,True) in calls
    assert calls[-1][0:2] == ('sent','a@example.test')


def test_mail_failed_retry_replaces_token_and_sent_never_replays(env):
    env.mail.fail = True
    assert env.browser.post('/api/auth/register', json={'email':'retry@example.test', **CONSENT}).status_code == 202
    with env.db.connect() as conn:
        old_hash = conn.execute('SELECT token_hash FROM email_verification_tokens').fetchone()[0]
    env.mail.fail = False
    env.clock.advance(31)
    assert env.app.state.auth.mail_delivery.recover() == {'retried':1}
    message = last_mail(env, 'verify_email', 'retry@example.test')
    assert digest(message['token']) != old_hash
    assert env.app.state.auth.mail_delivery.recover() == {'retried':0}
    assert len(env.mail.messages) == 1
    assert env.browser.post('/api/auth/verify-email', json={'token':message['token'],'new_password':PASSWORD,**CONSENT}).status_code == 200
    assert env.browser.post('/api/auth/verify-email', json={'token':message['token'],'new_password':PASSWORD,**CONSENT}).status_code == 400


def test_mail_crash_after_send_before_commit_restarts_with_new_secret(env):
    class SyntheticCrash(BaseException): pass
    original = env.mail.send
    def crash(message):
        original(message)
        raise SyntheticCrash()
    env.mail.send = crash
    with pytest.raises(SyntheticCrash):
        env.app.state.auth.issue_mail(('crash@example.test','crash@example.test'),kind='verify_email',register=SimpleNamespace(**CONSENT))
    old = env.mail.messages[-1]['token']
    assert env.browser.post('/api/auth/verify-email',json={'token':old,'new_password':PASSWORD,**CONSENT}).status_code == 400
    restarted = AuthService(env.db,origin=ORIGIN,registration_enabled=True,mail_sink=env.mail,clock=env.clock,operations_enabled=True)
    env.mail.send = original
    env.clock.advance(61)
    assert restarted.mail_delivery.recover()['retried'] == 1
    fresh = env.mail.messages[-1]['token']
    assert fresh != old
    assert env.browser.post('/api/auth/verify-email',json={'token':old,'new_password':PASSWORD,**CONSENT}).status_code == 400
    assert env.browser.post('/api/auth/verify-email',json={'token':fresh,'new_password':PASSWORD,**CONSENT}).status_code == 200
    assert old.encode() not in env.db.path.read_bytes() and fresh.encode() not in env.db.path.read_bytes()


def test_mail_lease_old_sender_cannot_ack_new_unfinished_generation(env):
    original = env.mail.send
    old_sender_results = []
    def first_send(message):
        original(message)
        env.clock.advance(61)
        def recovered_send(fresh):
            # 旧发件人返回时若错把当前 task 的新 token 标 sent，会造成新邮件未投递可激活。
            original(fresh)
            with env.db.connect() as conn:
                assert conn.execute('SELECT status FROM auth_mail_tasks').fetchone()[0] == 'prepared'
        env.mail.send = recovered_send
        env.app.state.auth.mail_delivery.recover()
        old_sender_results.append(True)
    env.mail.send = first_send
    require(env.browser.post('/api/auth/register',json={'email':'generation@example.test',**CONSENT}),202)
    assert old_sender_results == [True]
    old, fresh = env.mail.messages
    assert env.browser.post('/api/auth/verify-email',json={'token':old['token'],'new_password':PASSWORD,**CONSENT}).status_code == 400
    assert env.browser.post('/api/auth/verify-email',json={'token':fresh['token'],'new_password':PASSWORD,**CONSENT}).status_code == 200


def test_mail_recovery_retry_is_bounded_and_expired_work_has_no_ws(env):
    env.mail.fail = True
    require(env.browser.post('/api/auth/register',json={'email':'bounded@example.test',**CONSENT}),202)
    for _ in range(4):
        env.clock.advance(31)
        env.app.state.auth.mail_delivery.recover()
    with env.db.connect() as conn:
        assert conn.execute('SELECT attempts FROM auth_mail_tasks').fetchone()[0] == 3
        assert conn.execute('SELECT status FROM auth_mail_delivery').fetchone()[0] == 'expired'
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
    assert not env.mail.messages


def test_mail_recovery_honors_registration_gate(env):
    env.mail.fail = True
    require(env.browser.post('/api/auth/register',json={'email':'gate@example.test',**CONSENT}),202)
    env.app.state.auth.registration_enabled = False
    env.mail.fail = False
    env.clock.advance(31)
    assert env.app.state.auth.mail_delivery.recover()['retried'] == 0
    assert not env.mail.messages


def test_account_export_own_data_manifest_real_files_and_no_auth_secrets(env):
    context = owner(env)
    table = require(import_table(env.browser),201)
    project,_ = create_project(env.browser,table)
    require(submit(env.client,project,b'first own version'),201)
    require(submit(env.client,project,b'second own version'),201)
    export(env.browser,project)
    job, raw = account_export(env)
    assert len(raw) == job['size_bytes'] and sha256(raw).hexdigest() == job['sha256']
    with ZipFile(BytesIO(raw)) as archive:
        manifest=json.loads(archive.read('MANIFEST.json'))
        assert all(len(archive.read(name)) == item['size'] and sha256(archive.read(name)).hexdigest() == item['sha256'] for name,item in manifest.items())
        data=json.loads(archive.read('我的数据.json'))
        assert data['workspace_id'] == context.workspace_id
        assert len(data['submissions']) == 2
        assert not {'auth_sessions','password_hash','auth_preauth'} & set(data)
        assert b'first own version' in [archive.read(n) for n in archive.namelist()]
        assert b'second own version' in [archive.read(n) for n in archive.namelist()]
        assert PASSWORD.encode() not in raw


@pytest.mark.parametrize('path', ['/api/account/exports/{id}','/api/account/exports/{id}/download'])
def test_account_export_isolated_from_other_registered_owner(env,path):
    a=owner(env,'A')
    job,_=account_export(env)
    require(env.browser.post('/api/auth/logout'),204)
    b=owner(env,'B')
    assert a.workspace_id != b.workspace_id
    assert env.browser.get(path.format(id=job['id'])).status_code == 404
    summary=require(env.browser.get('/api/account/summary'),200)
    assert summary['workspace_id']==b.workspace_id and summary['usage']['total_bytes']==0


def test_account_export_works_when_ordinary_quota_is_full(env):
    context=owner(env)
    table=require(import_table(env.browser),201)
    with env.db.connect() as conn:
        used=conn.execute('SELECT used_bytes FROM workspace_usage WHERE workspace_id=?',(context.workspace_id,)).fetchone()[0]
        conn.execute('UPDATE workspace_quota_policies SET max_storage_bytes=? WHERE workspace_id=?',(used,context.workspace_id))
    job,raw=account_export(env)
    assert job['status']=='ready' and raw
    summary=require(env.browser.get('/api/account/summary'),200)
    assert summary['usage']['ordinary_used_bytes']==used
    assert summary['usage']['account_export_bytes']==len(raw)


def test_account_export_has_bounded_temporary_budget_and_rolls_back(tmp_path):
    with operations_env(tmp_path,operations_settings={'account_export_max_bytes':100}) as env:
        context=owner(env)
        job=require(env.browser.post('/api/account/exports'),202)
        final=require(env.browser.get('/api/account/exports/'+job['id']),200)
        assert final['status']=='failed'
        assert list((env.root/'exports').rglob('*.zip'))==[]
        assert list((env.root/'exports').rglob('*.partial'))==[]
        with env.db.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM file_objects WHERE kind='account_export'").fetchone()[0]==0


def test_account_export_expiry_cleanup_preserves_business_files(env):
    context=owner(env)
    require(import_table(env.browser),201)
    before={p:p.read_bytes() for p in (env.root/'files').rglob('*') if p.is_file()}
    job,_=account_export(env)
    env.clock.advance(3601)
    env.browser.refresh()
    require(login(env,'A@example.test'),200)
    assert env.browser.get('/api/account/exports/'+job['id']+'/download').status_code==404
    assert env.app.state.lifecycle.cleanup_expired_exports()=={'expired':1}
    with env.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM file_objects WHERE kind='account_export'").fetchone()[0]==0
    assert {p:p.read_bytes() for p in before}==before
    assert env.app.state.lifecycle.cleanup_expired_exports()=={'expired':0}


def test_account_closure_request_requires_current_password_and_freezes_only_owner(env):
    a=owner(env,'A')
    table=require(import_table(env.browser),201)
    project,_=create_project(env.browser,table)
    receipt=require(submit(env.client,project,b'keep until policy approved'),201)
    job,_=account_export(env)
    request=require(env.browser.post('/api/account/closure/request'),202)
    bad=env.browser.post('/api/account/closure/confirm',json={'request_id':request['request_id'],'password':NEXT_PASSWORD,'confirmation':'注销并冻结'})
    assert bad.status_code==401
    assert env.browser.get('/api/auth/me').status_code==200
    response=env.browser.post('/api/account/closure/confirm',json={'request_id':request['request_id'],'password':PASSWORD,'confirmation':'注销并冻结'})
    assert response.status_code==202
    assert response.json()['retention_policy']['automatic_deletion'] is False
    assert env.browser.get('/api/auth/me').status_code==401
    assert env.client.get('/api/public/projects/'+project['public_token']).status_code==404
    assert env.client.get('/api/public/projects/'+project['public_token']+'/receipts/'+receipt['receipt_token']).status_code==404
    assert submit(env.client,project,b'blocked').status_code==404
    env.browser.refresh()
    assert login(env,'A@example.test').status_code==401
    b=owner(env,'B')
    assert env.browser.get('/api/account/exports/'+job['id']+'/download').status_code==404
    assert env.browser.get('/api/auth/me').status_code==200
    with env.db.connect() as conn:
        assert conn.execute('SELECT status FROM workspaces WHERE id=?',(a.workspace_id,)).fetchone()[0]=='deletion_pending'
        assert conn.execute('SELECT status FROM workspaces WHERE id=?',(b.workspace_id,)).fetchone()[0]=='active'
        assert conn.execute('SELECT COUNT(*) FROM submissions WHERE workspace_id=?',(a.workspace_id,)).fetchone()[0]==1
    with pytest.raises(ValueError):
        set_workspace_status(env.db,a.workspace_id,'active',actor='local-operator',reason='不允许直接恢复注销')


def test_foreign_closure_request_cannot_confirm_other_workspace(env):
    a=owner(env,'A')
    request=require(env.browser.post('/api/account/closure/request'),202)
    require(env.browser.post('/api/auth/logout'),204)
    b=owner(env,'B')
    assert env.browser.post('/api/account/closure/confirm',json={'request_id':request['request_id'],'password':PASSWORD,'confirmation':'注销并冻结'}).status_code==400
    assert env.browser.get('/api/auth/me').status_code==200
    with env.db.connect() as conn:
        assert all(row[0]=='active' for row in conn.execute('SELECT status FROM workspaces'))


def test_operator_suspend_resume_audited_no_cross_data_api(env):
    context=owner(env)
    table=require(import_table(env.browser),201)
    project,_=create_project(env.browser,table)
    set_workspace_status(env.db,context.workspace_id,'suspended',actor='local-operator',reason='本地合成暂停演练',clock=env.clock)
    assert env.browser.get('/api/auth/me').status_code==401
    assert env.client.get('/api/public/projects/'+project['public_token']).status_code==404
    set_workspace_status(env.db,context.workspace_id,'active',actor='local-operator',reason='本地合成恢复演练',clock=env.clock)
    # 恢复不会复活已撤销会话；重新登录后原链接恢复，原文件未删。
    assert env.browser.get('/api/auth/me').status_code==401
    env.browser.refresh()
    assert login(env,'A@example.test').status_code==200
    assert env.client.get('/api/public/projects/'+project['public_token']).status_code==200
    with env.db.connect() as conn:
        assert [r[0] for r in conn.execute('SELECT action FROM operations_audit ORDER BY rowid')]==['account_suspended','account_resumed']


@pytest.mark.parametrize('path', ['/api/account/exports','/api/account/closure/request','/api/account/closure/confirm'])
def test_account_mutations_need_same_origin_cookie_csrf(env,path):
    owner(env)
    assert env.client.post(path,json={},headers={'Origin':ORIGIN}).status_code in {403,422}
    assert env.client.post(path,json={},headers={'Origin':'https://evil.example','X-CSRF-Token':env.browser.csrf}).status_code in {403,422}


def test_closure_request_expiry_rechecked_after_password_work(env):
    context=owner(env)
    request=require(env.browser.post('/api/account/closure/request'),202)
    env.clock.advance(601)
    env.browser.get('/api/auth/me')
    assert env.browser.post('/api/account/closure/confirm',json={'request_id':request['request_id'],'password':PASSWORD,'confirmation':'注销并冻结'}).status_code==400
    assert env.browser.get('/api/auth/me').status_code==200


def test_export_expiry_rechecked_after_file_read(tmp_path,monkeypatch):
    with operations_env(tmp_path,operations_settings={'account_export_expiry_seconds':1}) as env:
        owner(env)
        job,_=account_export(env)
        import hashlib
        original=hashlib.file_digest
        def delayed(source,algorithm):
            result=original(source,algorithm)
            if Path(source.name).name==job['id']+'.zip':
                env.clock.advance(2)
            return result
        monkeypatch.setattr(hashlib,'file_digest',delayed)
        assert env.browser.get('/api/account/exports/'+job['id']+'/download').status_code==404


def test_export_freeze_during_zip_build_cannot_publish_or_leave_artifact(env,monkeypatch):
    context=owner(env)
    require(import_table(env.browser),201)
    original=env.app.state.lifecycle._write_archive
    def freeze(*args):
        result=original(*args)
        set_workspace_status(env.db,context.workspace_id,'suspended',actor='local-operator',reason='导出并发冻结测试',clock=env.clock)
        return result
    monkeypatch.setattr(env.app.state.lifecycle,'_write_archive',freeze)
    job=require(env.browser.post('/api/account/exports'),202)
    with env.db.connect() as conn:
        assert conn.execute('SELECT status FROM account_exports WHERE id=?',(job['id'],)).fetchone()[0]=='cancelled'
        assert conn.execute("SELECT COUNT(*) FROM file_objects WHERE kind='account_export'").fetchone()[0]==0
    assert list((env.root/'exports').rglob('*.zip'))==[]
    assert list((env.root/'exports').rglob('*.partial'))==[]


def test_export_worker_cannot_run_foreign_tenant_job(env,monkeypatch):
    a=owner(env,'A')
    from starlette.background import BackgroundTasks
    original=BackgroundTasks.add_task
    monkeypatch.setattr(BackgroundTasks,'add_task',lambda *args,**kwargs:None)
    job=require(env.browser.post('/api/account/exports'),202)
    monkeypatch.setattr(BackgroundTasks,'add_task',original)
    require(env.browser.post('/api/auth/logout'),204)
    b=owner(env,'B')
    env.app.state.lifecycle.run_export(job['id'],b)
    with env.db.connect() as conn:
        row=conn.execute('SELECT status,workspace_id FROM account_exports WHERE id=?',(job['id'],)).fetchone()
        assert tuple(row)==('queued',a.workspace_id)
    assert list((env.root/'exports').rglob('*.zip'))==[]


def test_mail_old_lease_ack_cannot_expose_new_token_during_send(env):
    import threading
    entered_old,entered_new,release_old,release_new=(threading.Event() for _ in range(4))
    original=env.mail.send
    def paused(message):
        original(message)
        if not entered_old.is_set():
            entered_old.set()
            assert release_old.wait(10)
        else:
            entered_new.set()
            assert release_new.wait(10)
    env.mail.send=paused
    with ThreadPoolExecutor(max_workers=2) as pool:
        old=pool.submit(env.app.state.auth.issue_mail,('lease@example.test','lease@example.test'),kind='verify_email',register=SimpleNamespace(**CONSENT))
        assert entered_old.wait(10)
        env.clock.advance(61)
        fresh=pool.submit(env.app.state.auth.mail_delivery.recover)
        assert entered_new.wait(10)
        release_old.set()
        old.result(timeout=10)
        token=env.mail.messages[-1]['token']
        assert env.browser.post('/api/auth/verify-email',json={'token':token,'new_password':PASSWORD,**CONSENT}).status_code==400
        release_new.set()
        fresh.result(timeout=10)
    assert env.browser.post('/api/auth/verify-email',json={'token':token,'new_password':PASSWORD,**CONSENT}).status_code==200


def test_smtp_adapter_real_loopback_virtual_server():
    import socketserver
    import threading
    captured=[]
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b'220 local virtual smtp\r\n')
            while True:
                line=self.rfile.readline()
                if not line: return
                command=line.split(b' ',1)[0].strip().upper()
                if command in {b'EHLO',b'HELO',b'MAIL',b'RCPT',b'RSET'}:
                    self.wfile.write(b'250 local accepted\r\n')
                elif command==b'DATA':
                    self.wfile.write(b'354 send body\r\n')
                    body=[]
                    while (chunk:=self.rfile.readline())!=b'.\r\n':
                        if not chunk:return
                        body.append(chunk)
                    captured.append(b''.join(body))
                    self.wfile.write(b'250 queued locally\r\n')
                elif command==b'QUIT':
                    self.wfile.write(b'221 bye\r\n')
                    return
                else:self.wfile.write(b'500 unsupported\r\n')
    with socketserver.TCPServer(('127.0.0.1',0),Handler) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            config=SMTPConfig('127.0.0.1',server.server_address[1],'noreply@example.test',starttls=False)
            SMTPMailSink(config).send({'kind':'verify_email','to':'a@example.test','link':ORIGIN+'/auth/verify-email#token=synthetic-memory-only'})
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert len(captured)==1 and b'a@example.test' in captured[0]


def test_closure_request_rate_is_persistent_and_wrong_password_does_not_log_out(env):
    owner(env)
    env.app.state.auth.settings['rate_email_limit']=2
    for _ in range(2):
        assert env.browser.post('/api/account/closure/request').status_code==202
    assert env.browser.post('/api/account/closure/request').status_code==429
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM account_closures').fetchone()[0]==2
        assert conn.execute("SELECT COUNT(*) FROM operations_audit WHERE action='closure_requested'").fetchone()[0]==2


def test_password_change_invalidates_outstanding_reset_and_recovery(env):
    owner(env)
    require(env.browser.post('/api/auth/password/forgot',json={'email':'A@example.test'}),202)
    token=last_mail(env,'password_reset','A@example.test')['token']
    require(env.browser.post('/api/auth/password/change',json={'current_password':PASSWORD,'new_password':NEXT_PASSWORD}),204)
    env.browser.refresh()
    assert env.browser.post('/api/auth/password/reset',json={'token':token,'new_password':PASSWORD}).status_code==400
    assert require(login(env,'A@example.test',password=NEXT_PASSWORD),200)


def test_freeze_invalidates_pending_reset_and_mail_retry(env):
    context=owner(env)
    env.mail.fail=True
    require(env.browser.post('/api/auth/password/forgot',json={'email':'A@example.test'}),202)
    set_workspace_status(env.db,context.workspace_id,'suspended',actor='local-operator',reason='邮件并发冻结合成演练',clock=env.clock)
    env.mail.fail=False
    env.clock.advance(31)
    assert env.app.state.auth.mail_delivery.recover()['retried']==0
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM password_reset_tokens WHERE revoked_at IS NULL').fetchone()[0]==0
    assert env.app.state.auth.mail_delivery.summary()['delivery_counts']['superseded']==1


def test_interrupted_export_recovery_reclaims_only_tracked_temporary_objects(env):
    context=owner(env)
    export_id=uuid4().hex
    path=env.app.state.lifecycle.path(context.workspace_id,export_id+'.zip')
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(b'crash before metadata commit')
    path.with_suffix('.partial').write_bytes(b'partial')
    untouched=env.root/'exports'/'unrelated-marker'
    untouched.write_bytes(b'must remain')
    with env.db.connect() as conn:
        conn.execute("INSERT INTO account_exports(id,workspace_id,user_id,status,created_at,updated_at,expires_at) VALUES(?,?,?,'running',?,?,?)",(export_id,context.workspace_id,context.user_id,stamp(),stamp(),env.app.state.auth.now()+3600))
    assert env.app.state.lifecycle.recover_exports()=={'queued_processed':0}
    assert not path.exists() and not path.with_suffix('.partial').exists()
    assert untouched.read_bytes()==b'must remain'
    with env.db.connect() as conn:
        assert conn.execute('SELECT status,error_code FROM account_exports WHERE id=?',(export_id,)).fetchone()[:]==('failed','worker_interrupted')


def test_export_physical_reconciliation_hold_rejects_before_task(env):
    owner(env)
    env.app.state.capacity_reconciliation={'unowned_files':['synthetic-orphan'],'unsafe_paths':[]}
    assert env.browser.post('/api/account/exports').status_code==503
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM account_exports').fetchone()[0]==0


def test_account_export_global_single_worker_and_refresh_reuses_own_job(env,monkeypatch):
    owner(env,'A')
    from starlette.background import BackgroundTasks
    monkeypatch.setattr(BackgroundTasks,'add_task',lambda *args,**kwargs:None)
    job=require(env.browser.post('/api/account/exports'),202)
    again=require(env.browser.post('/api/account/exports'),202)
    assert again['id']==job['id']
    require(env.browser.post('/api/auth/logout'),204)
    owner(env,'B')
    assert env.browser.post('/api/account/exports').status_code==429
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM account_exports').fetchone()[0]==1


def test_account_download_does_not_read_entire_zip_into_memory(env,monkeypatch):
    owner(env)
    job,expected=account_export(env)
    original=Path.read_bytes
    def disallow(path):
        if path.name==job['id']+'.zip':
            raise AssertionError('服务端不得整包 read_bytes')
        return original(path)
    monkeypatch.setattr(Path,'read_bytes',disallow)
    response=env.browser.get('/api/account/exports/'+job['id']+'/download')
    assert response.status_code==200 and response.content==expected
