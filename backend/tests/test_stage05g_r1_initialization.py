"""首个管理员离线引导：合成新空v10，真实Cookie登录但注册一直关闭。"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import candidate_initialization as ci
from app.auth import PasswordManager
from app.db import Database,provision_workspace
from app.main import create_app
from app.username_auth import recovery_digest

PASSWORD='Only synthetic R1 initializer password 2026!'
NEXT_PASSWORD='Only synthetic R1 initializer next password 2026!'
ORIGIN='https://127.0.0.1'


@pytest.fixture
def prepared(tmp_path):
    root=tmp_path/'new-data';root.mkdir();root.chmod(0o700)
    for name in ['files','exports','private']:
        (root/name).mkdir();(root/name).chmod(0o700)
    db=Database(root/'app.sqlite3',auth_enabled=True,operations_enabled=True,auth_method='username');db.initialize();db.path.chmod(0o600)
    return root,root/'private/delivery.json',tmp_path/'retired'


def initialize(prepared,**changes):
    root,delivery,retired=prepared
    options=dict(retired_root=retired,dataset_id='a'*32,username='R1_First_Admin',password=PASSWORD,
                 confirm_password=PASSWORD,stopped=True,isolated=True)
    options.update(changes)
    return ci.initialize_first_admin(root,delivery,**options)


def rows(root,table):
    with closing(sqlite3.connect(root/'app.sqlite3')) as db:
        db.row_factory=sqlite3.Row;return db.execute('SELECT * FROM '+table).fetchall()


def test_first_admin_only_creates_owner_empty_workspace_no_session(prepared):
    root,delivery,_=prepared
    result=initialize(prepared)
    assert result['initialized'] and result['account_type']=='ordinary_workspace_owner'
    assert not result['registration_enabled'] and not result['legacy_claimed'] and not result['session_created']
    secret=json.loads(delivery.read_text(encoding='utf-8'))
    account=rows(root,'auth_accounts')[0]
    assert account['username_display']=='R1_First_Admin' and account['username_normalized']=='r1_first_admin'
    assert account['identity_method']=='username' and account['email_display'] is None and account['email_normalized'] is None
    assert account['password_hash'].startswith('$argon2id$') and PasswordManager().verify(account['password_hash'],PASSWORD)
    assert rows(root,'auth_recovery_codes')[0]['code_hash']==recovery_digest(secret['recovery_code'])
    assert len(rows(root,'users'))==len(rows(root,'workspaces'))==1
    assert rows(root,'workspaces')[0]['owner_user_id']==account['user_id']
    for table in ['auth_sessions','auth_preauth','course_tables','students','projects','file_objects','workspace_tasks','project_exports','submissions']:
        assert not rows(root,table)
    assert rows(root,'workspace_usage')[0]['used_bytes']==0
    assert not list((root/'files').iterdir()) and not list((root/'exports').iterdir())
    receipt=(root/ci.RECEIPT).read_text(encoding='utf-8')
    assert PASSWORD not in receipt and secret['recovery_code'] not in receipt
    assert PASSWORD not in json.dumps(result) and secret['recovery_code'] not in json.dumps(result)


def test_bootstrap_account_logs_in_while_second_http_registration_stays_closed(prepared,tmp_path):
    root,delivery,_=prepared;initialize(prepared)
    dist=tmp_path/'dist';dist.mkdir();(dist/'index.html').write_text('synthetic',encoding='utf-8')
    app=create_app(root,frontend_dist=dist,auth_enabled=True,registration_enabled=False,auth_origin=ORIGIN)
    with TestClient(app,base_url=ORIGIN) as client:
        csrf=client.get('/api/auth/csrf').json()['csrf_token']
        response=client.post('/api/auth/login',json={'username':'r1_first_admin','password':PASSWORD},headers={'Origin':ORIGIN,'X-CSRF-Token':csrf})
        assert response.status_code==200
        cookie=response.headers['set-cookie'].lower()
        assert '__host-szy_session=' in cookie and 'secure' in cookie and 'httponly' in cookie
        assert client.get('/api/admin/projects').json()==[]
        assert client.get('/api/config').json()['registration_enabled'] is False
    with TestClient(app,base_url=ORIGIN) as other:
        csrf=other.get('/api/auth/csrf').json()['csrf_token']
        response=other.post('/api/auth/register',json={'username':'second_user','password':PASSWORD,'confirm_password':PASSWORD},headers={'Origin':ORIGIN,'X-CSRF-Token':csrf})
        assert response.status_code==403 and response.json()['error']['code']=='registration_closed'
    assert len(rows(root,'auth_accounts'))==1


def test_first_admin_recovery_uses_existing_one_time_path(prepared,tmp_path):
    root,delivery,_=prepared;initialize(prepared)
    secret=json.loads(delivery.read_text(encoding='utf-8'))
    dist=tmp_path/'dist';dist.mkdir();(dist/'index.html').write_text('synthetic',encoding='utf-8')
    app=create_app(root,frontend_dist=dist,auth_enabled=True,registration_enabled=False,auth_origin=ORIGIN)
    payload={'username':secret['username'],'recovery_code':secret['recovery_code'],'new_password':NEXT_PASSWORD,'confirm_password':NEXT_PASSWORD}
    with TestClient(app,base_url=ORIGIN) as client:
        for expected in [200,401]:
            csrf=client.get('/api/auth/csrf').json()['csrf_token']
            response=client.post('/api/auth/recovery/reset',json=payload,headers={'Origin':ORIGIN,'X-CSRF-Token':csrf})
            assert response.status_code==expected
        assert client.get('/api/auth/me').status_code==401


def test_second_call_cannot_add_or_reset_account_even_with_new_delivery(prepared):
    root,delivery,retired=prepared;initialize(prepared)
    before=sha256((root/'app.sqlite3').read_bytes()).hexdigest();original=delivery.read_bytes()
    with pytest.raises(ci.InitializationError,match='already_initialized'):
        initialize((root,root/'private/another.json',retired),username='another_admin')
    assert len(rows(root,'auth_accounts'))==1 and delivery.read_bytes()==original
    assert sha256((root/'app.sqlite3').read_bytes()).hexdigest()==before
    assert not (root/'private/another.json').exists()


@pytest.mark.parametrize('change',[{'stopped':False},{'isolated':False},{'dataset_id':'not-a-dataset'},
    {'confirm_password':'another password'}, {'password':'weak','confirm_password':'weak'}, {'username':'a/b'}])
def test_invalid_contract_or_password_no_credentials_and_no_account(prepared,change):
    root,delivery,_=prepared
    with pytest.raises(ci.InitializationError):initialize(prepared,**change)
    assert not delivery.exists() and not rows(root,'auth_accounts')


def test_existing_delivery_is_never_overwritten(prepared):
    root,delivery,_=prepared;delivery.write_text('existing operator file',encoding='utf-8')
    with pytest.raises(ci.InitializationError,match='delivery_already_exists'):initialize(prepared)
    assert delivery.read_text()=='existing operator file' and not rows(root,'auth_accounts')


def test_preexisting_workspace_rejects_entire_initialization(prepared):
    root,delivery,_=prepared
    with Database(root/'app.sqlite3').connect() as db:provision_workspace(db,'existing_user','existing_workspace')
    with pytest.raises(ci.InitializationError,match='dataset_is_not_empty'):initialize(prepared)
    assert len(rows(root,'workspaces'))==1 and not rows(root,'auth_accounts') and not delivery.exists()


def test_legacy_schema_is_not_upgraded_or_claimed(prepared):
    root,delivery,_=prepared
    (root/'app.sqlite3').unlink()
    with closing(sqlite3.connect(root/'app.sqlite3')) as db:db.executescript('CREATE TABLE schema_version(version); INSERT INTO schema_version VALUES(6);')
    (root/'app.sqlite3').chmod(0o600)
    before=(root/'app.sqlite3').read_bytes()
    with pytest.raises(ci.InitializationError,match='strict_empty_v10_required'):initialize(prepared)
    assert (root/'app.sqlite3').read_bytes()==before and not delivery.exists()


def test_must_not_target_retired_root_or_storage(prepared):
    root,delivery,_=prepared
    with pytest.raises(ci.InitializationError,match='retired_root_overlap'):initialize(prepared,retired_root=root)
    with pytest.raises(ci.InitializationError,match='delivery_must_be_outside_storage'):
        initialize((root,root/'files/secret.json',prepared[2]))
    assert not rows(root,'auth_accounts')


def test_storage_files_or_active_sqlite_sidecar_reject(prepared):
    root,delivery,_=prepared
    old=root/'files/previous.txt';old.write_text('synthetic')
    with pytest.raises(ci.InitializationError,match='storage_is_not_empty'):initialize(prepared)
    old.unlink();side=root/'app.sqlite3-wal';side.write_bytes(b'')
    with pytest.raises(ci.InitializationError,match='database_must_be_offline'):initialize(prepared)
    side.unlink();assert not rows(root,'auth_accounts') and not delivery.exists()


def test_transaction_failure_does_not_publish_account_or_secret(prepared,monkeypatch):
    root,delivery,_=prepared;original=ci.new_private_file;count=0
    def fail_receipt(path,data):
        nonlocal count
        count+=1
        if count==2:raise OSError('synthetic receipt disk failure')
        original(path,data)
    monkeypatch.setattr(ci,'new_private_file',fail_receipt)
    with pytest.raises(OSError):initialize(prepared)
    assert not delivery.exists() and not (root/ci.RECEIPT).exists()
    assert not rows(root,'auth_accounts') and not rows(root,'users') and not rows(root,'workspaces')


def test_concurrent_first_initializations_create_exactly_one_account(prepared):
    root,_,retired=prepared
    def attempt(index):
        try:initialize((root,root/f'private/operator-{index}.json',retired));return True
        except (ci.InitializationError,sqlite3.Error):return False
    with ThreadPoolExecutor(max_workers=2) as pool:result=list(pool.map(attempt,[1,2]))
    assert sorted(result)==[False,True] and len(rows(root,'auth_accounts'))==1
    assert len(list((root/'private').glob('*.json')))==1


def test_cli_generates_private_delivery_without_secret_stdout(prepared):
    root,delivery,retired=prepared
    script=Path(__file__).resolve().parents[2]/'scripts/initialize_stage05g_admin.py'
    result=subprocess.run([sys.executable,'-B',str(script),'--data-root',str(root),'--retired-root',str(retired),
        '--dataset-id','a'*32,'--delivery',str(delivery),'--username','candidate_first','--stopped','--isolated','--generate-password'],
        capture_output=True,text=True,encoding='utf-8',timeout=30)
    assert result.returncode==0,result.stderr
    secret=json.loads(delivery.read_text(encoding='utf-8'))
    assert secret['password'] not in result.stdout+result.stderr and secret['recovery_code'] not in result.stdout+result.stderr
    assert json.loads(result.stdout)['initialized']
    if os.name=='posix':assert stat.S_IMODE(delivery.stat().st_mode)==0o600


def test_running_candidate_lock_prevents_initialization(prepared):
    root,delivery,_=prepared
    with ci.offline_lock(root):
        with pytest.raises(ci.InitializationError,match='candidate_must_be_stopped'):initialize(prepared)
    assert not rows(root,'auth_accounts') and not delivery.exists()


def test_delivery_write_failure_removes_only_its_new_partial_file(prepared,monkeypatch):
    root,delivery,_=prepared
    def fail_sync(fd):raise OSError('synthetic fsync failure')
    monkeypatch.setattr(ci.os,'fsync',fail_sync)
    with pytest.raises(OSError):initialize(prepared)
    assert not delivery.exists() and not rows(root,'auth_accounts') and not (root/ci.RECEIPT).exists()


def test_hardlinked_database_rejected_without_change(prepared):
    root,delivery,_=prepared;alias=root/'copy.sqlite3'
    os.link(root/'app.sqlite3',alias)
    before=(root/'app.sqlite3').read_bytes()
    with pytest.raises(ci.InitializationError,match='linked_file'):initialize(prepared)
    assert (root/'app.sqlite3').read_bytes()==before and not delivery.exists()


def test_linked_data_root_is_not_followed(prepared,tmp_path):
    root,delivery,retired=prepared;link=tmp_path/'root-link'
    try:os.symlink(root,link,target_is_directory=True)
    except OSError:
        result=subprocess.run(['cmd','/c','mklink','/J',str(link),str(root)],capture_output=True)
        assert result.returncode==0
    with pytest.raises(ci.InitializationError,match='linked_path'):
        initialize((link,delivery,retired))
    assert not rows(root,'auth_accounts') and not delivery.exists()


@pytest.mark.skipif(os.name!='posix',reason='真实POSIX权限在Linux候选中核验，Windows chmod不能替代')
def test_world_readable_delivery_directory_rejected(prepared):
    root,delivery,_=prepared;delivery.parent.chmod(0o755)
    with pytest.raises(ci.InitializationError,match='private_owned_directory_required'):initialize(prepared)
    assert not rows(root,'auth_accounts') and not delivery.exists()


@pytest.mark.skipif(os.name!='posix',reason='真实POSIX权限在Linux候选中核验，Windows chmod不能替代')
def test_nonprivate_database_rejected(prepared):
    root,delivery,_=prepared;(root/'app.sqlite3').chmod(0o644)
    with pytest.raises(ci.InitializationError,match='private_owned_database_required'):initialize(prepared)
    assert not rows(root,'auth_accounts') and not delivery.exists()
