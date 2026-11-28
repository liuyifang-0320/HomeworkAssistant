"""独立审查：旧备份不得弱化最新注销/丢失新 Workspace，路径与未知 schema。"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest

from app.db import Database
from app.account_lifecycle import set_workspace_status
from app.auth import digest
from app.operations_migration import prepare_full_candidate

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
from backup_stage04a import BackupError,backup,restore
from backup_stage05e import write_local_recovery_config,capture_restore_controls,apply_restore_controls


def fixture(tmp_path):
    data=tmp_path/'synthetic'
    db=Database(data/'app.sqlite3',auth_method='email', auth_enabled=True,operations_enabled=True)
    db.initialize()
    db.provision_workspace('owner-A','workspace-A')
    db.provision_workspace('owner-B','workspace-B')
    (data/'files').mkdir()
    (data/'exports').mkdir()
    write_local_recovery_config(data)
    return data,db


@pytest.mark.parametrize('old,latest,expected',[
    ('suspended','deletion_pending','deletion_pending'),
    ('suspended','deleted','deleted'),
    ('deletion_pending','active','deletion_pending'),
    ('active','purging','purging'),
])
def test_independent_restore_does_not_lower_lifecycle_severity(tmp_path,old,latest,expected):
    data,db=fixture(tmp_path)
    with db.connect() as conn:
        conn.execute('UPDATE users SET status=? WHERE id=?',(old,'owner-A'))
        conn.execute('UPDATE workspaces SET status=? WHERE id=?',(old,'workspace-A'))
    archive=tmp_path/'old.zip'
    backup(data,data/'files',archive,stopped=True)
    with db.connect() as conn:
        conn.execute('UPDATE users SET status=? WHERE id=?',(latest,'owner-A'))
        conn.execute('UPDATE workspaces SET status=? WHERE id=?',(latest,'workspace-A'))
    controls=tmp_path/'current-controls.json'
    capture_restore_controls(data,controls,stopped=True,isolated_copy=True)
    restored=tmp_path/'restored'
    restore(archive,restored,operational_controls=controls)
    result=Database(restored/'app.sqlite3',auth_method='email', auth_enabled=True,operations_enabled=True)
    result.initialize()
    with result.connect() as conn:
        assert conn.execute('SELECT status FROM users WHERE id=?',('owner-A',)).fetchone()[0]==expected
        assert conn.execute('SELECT status FROM workspaces WHERE id=?',('workspace-A',)).fetchone()[0]==expected
        assert conn.execute('SELECT status FROM workspaces WHERE id=?',('workspace-B',)).fetchone()[0]=='active'
    with pytest.raises(ValueError):
        set_workspace_status(result,'workspace-A','active',actor='independent-review',reason='已注销不可恢复为普通账号')


def test_independent_restore_rejects_t1_new_workspace_not_in_old_backup(tmp_path):
    data,db=fixture(tmp_path)
    archive=tmp_path/'t0.zip'
    backup(data,data/'files',archive,stopped=True)
    db.provision_workspace('new-T1-owner','new-T1-workspace')
    controls=tmp_path/'t1-controls.json'
    capture_restore_controls(data,controls,stopped=True,isolated_copy=True)
    target=tmp_path/'target'
    with pytest.raises(BackupError):
        restore(archive,target,operational_controls=controls)
    assert not target.exists()
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0]==3


def test_independent_restore_inconsistent_user_status_uses_strictest(tmp_path):
    data,db=fixture(tmp_path)
    controls=tmp_path/'controls.json'
    capture_restore_controls(data,controls,stopped=True,isolated_copy=True)
    value=json.loads(controls.read_text())
    value['workspaces']['workspace-A']['user_status']='deletion_pending'
    controls.write_text(json.dumps(value),encoding='utf-8')
    apply_restore_controls(data,controls)
    with db.connect() as conn:
        assert conn.execute('SELECT status FROM workspaces WHERE id=?',('workspace-A',)).fetchone()[0]=='deletion_pending'
        assert conn.execute('SELECT status FROM users WHERE id=?',('owner-A',)).fetchone()[0]=='deletion_pending'


@pytest.mark.parametrize('linked_kind',['database','object'])
def test_independent_backup_refuses_hardlinked_database_or_object(tmp_path,linked_kind):
    data,db=fixture(tmp_path)
    source=data/'app.sqlite3' if linked_kind=='database' else data/'files'/'synthetic.bin'
    if linked_kind=='object':source.write_bytes(b'shared hardlink synthetic bytes')
    outside=tmp_path/'shared-alias'
    os.link(source,outside)
    before=sha256(source.read_bytes()).hexdigest()
    output=tmp_path/'must-not-backup.zip'
    with pytest.raises(BackupError):
        backup(data,data/'files',output,stopped=True)
    assert not output.exists() and sha256(source.read_bytes()).hexdigest()==before


def test_independent_migration_unknown_schema_and_frozen_source_unchanged(tmp_path):
    source=tmp_path/'v8-source'
    db=Database(source/'app.sqlite3',auth_method='email', auth_enabled=True)
    db.initialize()
    with db.connect() as conn:
        conn.execute('CREATE TABLE unknown_privilege(id TEXT)')
    before=(source/'app.sqlite3').read_bytes()
    target=tmp_path/'must-not-publish'
    with pytest.raises(ValueError):
        prepare_full_candidate(source,target,stopped=True,isolated_copy=True)
    assert not target.exists() and (source/'app.sqlite3').read_bytes()==before


def test_independent_restore_controls_wrong_owner_rolls_back_prior_rows(tmp_path):
    data,db=fixture(tmp_path)
    controls=tmp_path/'controls.json'
    capture_restore_controls(data,controls,stopped=True,isolated_copy=True)
    value=json.loads(controls.read_text())
    value['workspaces']['workspace-A']['workspace_status']='deletion_pending'
    value['workspaces']['workspace-B']['owner_user_id']='wrong-owner'
    controls.write_text(json.dumps(value),encoding='utf-8')
    with pytest.raises(BackupError):apply_restore_controls(data,controls)
    with db.connect() as conn:
        assert all(r[0]=='active' for r in conn.execute('SELECT status FROM workspaces'))
        assert conn.execute('SELECT COUNT(*) FROM operations_audit').fetchone()[0]==0


def add_synthetic_auth(db):
    import time
    now=time.time()
    with db.connect() as conn:
        conn.execute("INSERT INTO auth_accounts(id,user_id,email_display,email_normalized,status,password_hash,verified_at,privacy_version,terms_version,created_at,updated_at) VALUES('synthetic-account','owner-A','A@example.test','A@example.test','active','synthetic-old-encoded-hash',?,'local-review-v1','local-review-v1',?,?)",(now,now,now))
        conn.execute("INSERT INTO auth_sessions(id,token_hash,user_id,csrf_hash,created_at,last_seen_at,absolute_expires_at,auth_epoch,scope) VALUES('old-session',?,'owner-A',?,?,?,?,0,'full')",(digest('synthetic-old-cookie'),digest('synthetic-old-csrf'),now,now,now+43200))
        conn.execute("INSERT INTO password_reset_tokens(id,account_id,token_hash,created_at,expires_at) VALUES('old-reset','synthetic-account',?,?,?)",(digest('synthetic-old-reset'),now,now+1800))


def test_independent_restore_active_owner_revokes_old_sessions_and_tokens(tmp_path):
    data,db=fixture(tmp_path)
    add_synthetic_auth(db)
    archive=tmp_path/'old-credentials.zip'
    backup(data,data/'files',archive,stopped=True)
    controls=tmp_path/'controls.json'
    capture_restore_controls(data,controls,stopped=True,isolated_copy=True)
    restored=tmp_path/'restored'
    restore(archive,restored,operational_controls=controls)
    result=Database(restored/'app.sqlite3',auth_method='email', auth_enabled=True,operations_enabled=True)
    with result.connect() as conn:
        assert conn.execute("SELECT revoked_at FROM auth_sessions WHERE id='old-session'").fetchone()[0] is not None
        assert conn.execute("SELECT revoked_at FROM password_reset_tokens WHERE id='old-reset'").fetchone()[0] is not None
        assert conn.execute("SELECT status FROM workspaces WHERE id='workspace-A'").fetchone()[0]=='active'


def test_independent_restore_rejects_rollback_of_t1_password_and_epoch(tmp_path):
    data,db=fixture(tmp_path)
    add_synthetic_auth(db)
    archive=tmp_path/'before-password-change.zip'
    backup(data,data/'files',archive,stopped=True)
    with db.connect() as conn:
        conn.execute("UPDATE auth_accounts SET password_hash='synthetic-new-encoded-hash',auth_epoch=1 WHERE id='synthetic-account'")
    controls=tmp_path/'after-change-controls.json'
    capture_restore_controls(data,controls,stopped=True,isolated_copy=True)
    target=tmp_path/'must-not-revert-password'
    with pytest.raises(BackupError):restore(archive,target,operational_controls=controls)
    assert not target.exists()


@pytest.mark.parametrize('suffix',['-wal','-shm','-journal'])
def test_independent_backup_rejects_shared_sidecar_before_sqlite_opens(tmp_path,monkeypatch,suffix):
    data,db=fixture(tmp_path)
    sidecar=data/('app.sqlite3'+suffix)
    sidecar.write_bytes(b'shared synthetic marker must not be opened by SQLite')
    alias=tmp_path/'shared-sidecar-alias'
    os.link(sidecar,alias)
    def forbidden(*args,**kwargs):
        raise AssertionError('unsafe sidecar must be rejected before SQLite connect')
    monkeypatch.setattr(sqlite3,'connect',forbidden)
    with pytest.raises(BackupError):backup(data,data/'files',tmp_path/'bad.zip',stopped=True)
    assert alias.read_bytes()==b'shared synthetic marker must not be opened by SQLite'
