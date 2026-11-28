"""所有数据库/文件都在 pytest tmp_path 新建的合成目录内。"""
import hashlib
import json
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import os
from zipfile import ZipFile

import pytest

from app.db import Database,LEGACY_SCHEMA,LEGACY_ADDITIONS,LegacyMigrationRequired
from app.migration import MigrationError,preflight,make_binding,dry_run,migrate,restore_bundle,_source_lock


FLAGS={'stopped':True,'isolated_copy':True}


def fixture(tmp_path,version=6):
    source=tmp_path/'legacy'; source.mkdir()
    files=source/'files'; files.mkdir(); exports=source/'exports'; exports.mkdir()
    db=source/'app.sqlite3'
    conn=sqlite3.connect(db)
    conn.executescript(LEGACY_SCHEMA)
    if version==6:
        for table,columns in LEGACY_ADDITIONS.items():
            for name,declaration in columns.items():
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')
    conn.execute('DELETE FROM schema_version'); conn.execute('INSERT INTO schema_version VALUES(?)',(version,))
    for digit,suffix,content in [('1','xlsx',b'current-excel'),('2','xlsx',b'source-excel'),('3','bin',b'old-version'),('4','bin',b'new-version'),('5','xlsx',b'historical-unreferenced-excel')]:
        (files/(digit*32+'.'+suffix)).write_bytes(content)
    (files/'unfinished.tmp').write_bytes(b'unknown-must-retain')
    zipped=exports/('6'*32+'.zip'); zipped.write_bytes(b'synthetic-teacher-zip')
    conn.execute("INSERT INTO course_tables(id,name,storage_key,created_at,updated_at) VALUES('course','中文课程',?,'original-time','original-time')",('1'*32+'.xlsx',))
    if version==6:
        conn.execute("UPDATE course_tables SET source_storage_key=?,legacy_assignment_columns_json=?,legacy_marks_json=?",('2'*32+'.xlsx','["历史列"]','[{"count":1}]'))
    conn.execute("INSERT INTO students(id,course_table_id,stable_key,student_no,name) VALUES('student','course','stable','0001','合成学生')")
    conn.execute("INSERT INTO projects(id,name,status,course_table_id,assignment_column_name,deadline,public_token,created_at,updated_at) VALUES('project','中文作业','active','course','新作业','2026-10-01','public-token-preserved','before','before')")
    conn.execute("INSERT INTO projects(id,public_token,created_at,updated_at) VALUES('draft','draft-token-preserved','before','before')")
    conn.execute("INSERT INTO drafts(project_id,owner_id,draft_payload_json,updated_at) VALUES('draft','admin',?,'before')",('{"course_table_id":"course","自定义":"保留"}',))
    conn.execute("INSERT INTO project_roster_snapshot(project_id,student_id,student_no_snapshot,name_snapshot) VALUES('project','student','0001','合成学生')")
    for version_no,digit,active in ((1,'3',0),(2,'4',1)):
        conn.execute("INSERT INTO submissions(id,project_id,student_id,original_filename,normalized_filename,storage_path,submitted_at,late,active_version,version_no) VALUES(?, 'project','student','原文件.txt','0001_合成学生.txt',?,'old-submit',1,?,?)",('v'+digit,digit*32+'.bin',active,version_no))
        if version==6:
            conn.execute('UPDATE submissions SET receipt_token=?,request_id=?,request_fingerprint=?,size_bytes=? WHERE id=?',('receipt'+digit,'request'+digit,'fingerprint'+digit,len((files/(digit*32+'.bin')).read_bytes()),'v'+digit))
    conn.execute("INSERT INTO project_exports(id,project_id,snapshot_id,storage_name,preview_json,sha256,size_bytes,created_at) VALUES('export','project','snapshot',?,'{}',?,?,'old-export')",(zipped.name,hashlib.sha256(zipped.read_bytes()).hexdigest(),zipped.stat().st_size))
    conn.commit(); conn.close()
    return db,files,exports


def binding(paths):
    return make_binding(preflight(*paths,**FLAGS),'approved-owner','approved-legacy','synthetic-leader-review-05C')


def hashes(root):
    return {p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}


def test_preflight_dry_run_readonly_and_explicit_flags(tmp_path):
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    with pytest.raises(MigrationError,match='stopped'):
        preflight(*paths)
    report=preflight(*paths,**FLAGS)
    assert report['file_count']==7 and report['quarantined_count']==2
    assert dry_run(*paths,binding(paths),**FLAGS)['writes_performed'] is False
    assert hashes(paths[0].parent)==before


def test_startup_rejects_legacy_without_mutating_database(tmp_path):
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    with pytest.raises(LegacyMigrationRequired):
        Database(paths[0]).initialize()
    assert hashes(paths[0].parent)==before


@pytest.mark.parametrize('version',[1,6])
def test_migration_preserves_source_fields_tokens_versions_files_backup_restore_and_restart(tmp_path,version):
    paths=fixture(tmp_path,version); before=hashes(paths[0].parent)
    result=migrate(*paths,tmp_path/'result',binding(paths),**FLAGS)
    assert result['old_fields_verified'] and result['restore_verified'] and not result['production_cutover']
    assert hashes(paths[0].parent)==before
    candidate=tmp_path/'result'/'candidate'
    database=Database(candidate/'app.sqlite3'); database.initialize()
    with database.connect() as conn:
        assert conn.execute('SELECT version FROM schema_version').fetchone()[0]==7
        assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
        assert conn.execute('SELECT public_token FROM projects WHERE id="project"').fetchone()[0]=='public-token-preserved'
        assert conn.execute('SELECT COUNT(*) FROM submissions').fetchone()[0]==2
        assert conn.execute('SELECT owner_id FROM drafts').fetchone()[0]=='approved-owner'
        assert conn.execute('SELECT COUNT(*) FROM file_objects WHERE state="quarantined"').fetchone()[0]==(2 if version==6 else 3)
        assert conn.execute('SELECT used_bytes FROM workspace_usage').fetchone()[0]==result['total_bytes']
    restored=tmp_path/'another-restore'
    restore_bundle(tmp_path/'result'/'legacy-backup.zip',restored)
    assert hashes(restored)==before
    assert migrate(*paths,tmp_path/'result',binding(paths),**FLAGS)['idempotent_reuse']


@pytest.mark.parametrize('phase',['before_backup','after_backup','after_restore','copied_course_tables','copied_projects','copied_submissions','before_commit','after_commit','before_publish','after_result_write','post_publish_receipt'])
def test_failure_does_not_publish_or_mutate_source_and_new_target_can_resume(tmp_path,phase):
    paths=fixture(tmp_path); before=hashes(paths[0].parent); approved=binding(paths)
    def fault(at):
        if at==phase:
            raise RuntimeError('synthetic-interruption')
    with pytest.raises(RuntimeError,match='synthetic-interruption'):
        migrate(*paths,tmp_path/'failed',approved,fault=fault,**FLAGS)
    assert not (tmp_path/'failed'/'candidate'/'app.sqlite3').exists()
    assert hashes(paths[0].parent)==before
    assert migrate(*paths,tmp_path/'resumed',approved,**FLAGS)['old_fields_verified']


def test_binding_changed_owner_or_source_refuses_and_target_new_writes_not_overwritten(tmp_path):
    paths=fixture(tmp_path); approved=binding(paths)
    forged={**approved,'target_user_id':'first-registrant'}
    with pytest.raises(MigrationError,match='审批绑定'):
        migrate(*paths,tmp_path/'forged',forged,**FLAGS)
    result=migrate(*paths,tmp_path/'result',approved,**FLAGS)
    with sqlite3.connect(tmp_path/'result'/'candidate'/'app.sqlite3') as conn:
        conn.execute("UPDATE projects SET note='new accepted write' WHERE id='project'")
    with pytest.raises(MigrationError,match='目标已改变'):
        migrate(*paths,tmp_path/'result',approved,**FLAGS)
    (paths[1]/'unfinished.tmp').write_bytes(b'changed')
    with pytest.raises(MigrationError,match='审批绑定'):
        dry_run(*paths,approved,**FLAGS)


def test_missing_file_wal_unknown_schema_and_same_source_lock_fail_closed(tmp_path):
    paths=fixture(tmp_path)
    with _source_lock(paths[0]):
        with pytest.raises(MigrationError,match='同源迁移'):
            migrate(*paths,tmp_path/'locked',binding(paths),**FLAGS)
    wal=Path(str(paths[0])+'-wal'); wal.write_bytes(b'busy')
    with pytest.raises(MigrationError,match='WAL'):
        preflight(*paths,**FLAGS)
    wal.unlink()
    (paths[1]/('4'*32+'.bin')).unlink()
    with pytest.raises(MigrationError,match='缺失'):
        preflight(*paths,**FLAGS)


def test_restore_refuses_nonempty_or_traversal_backup(tmp_path):
    paths=fixture(tmp_path); migrate(*paths,tmp_path/'result',binding(paths),**FLAGS)
    with pytest.raises(MigrationError,match='新空目录'):
        restore_bundle(tmp_path/'result'/'legacy-backup.zip',paths[0].parent)
    bad=tmp_path/'bad.zip'
    with ZipFile(bad,'w') as archive:
        archive.writestr('../outside','bad'); archive.writestr('MANIFEST.json','{}')
    with pytest.raises(MigrationError,match='非法'):
        restore_bundle(bad,tmp_path/'bad-target')
    assert not (tmp_path/'outside').exists()


def test_workspace_constraints_owner_immutable_and_same_course_snapshot(tmp_path):
    database=Database(tmp_path/'fresh.sqlite3'); database.initialize()
    database.provision_workspace('user-a','ws-a'); database.provision_workspace('user-b','ws-b')
    database.provision_workspace('user-a','ws-a')
    with pytest.raises(ValueError,match='禁止认领'):
        database.provision_workspace('user-b','ws-a')
    with database.connect() as conn:
        for ws,course in [('ws-a','course-a'),('ws-a','course-a2'),('ws-b','course-b')]:
            conn.execute('INSERT INTO course_tables(id,workspace_id,name,created_at,updated_at) VALUES(?,?,"课程","t","t")',(course,ws))
        conn.execute("INSERT INTO students(id,workspace_id,course_table_id,stable_key,student_no,name) VALUES('s','ws-a','course-a','s','001','学生')")
        conn.execute("INSERT INTO projects(id,workspace_id,course_table_id,public_token,created_at,updated_at) VALUES('p','ws-a','course-a2','token','t','t')")
        for sql in ["UPDATE course_tables SET workspace_id='ws-b' WHERE id='course-a'",
                    "UPDATE workspaces SET owner_user_id='user-b' WHERE id='ws-a'",
                    "INSERT INTO students(id,workspace_id,course_table_id,stable_key,student_no,name) VALUES('cross','ws-a','course-b','cross','001','学生')",
                    "INSERT INTO project_roster_snapshot(workspace_id,project_id,student_id,course_table_id,student_no_snapshot,name_snapshot) VALUES('ws-a','p','s','course-a','001','学生')"]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
        assert 'course_workspace_created' in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM course_tables WHERE workspace_id='ws-a' ORDER BY created_at,id").fetchone()[3]


def test_workspace_version_downgrade_and_unknown_tables_fail_closed(tmp_path):
    database=Database(tmp_path/'fresh.sqlite3'); database.initialize()
    with database.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('UPDATE schema_version SET version=4')
        conn.execute('CREATE TABLE unknown_structure(id TEXT)')
    with pytest.raises(RuntimeError,match='未知表'):
        database.initialize()


def test_concurrent_provision_serializes_one_owner_and_ledger_atomic_rollback(tmp_path):
    database=Database(tmp_path/'fresh.sqlite3'); database.initialize()
    def provision(number):
        try:
            database.provision_workspace('race-user-'+str(number),'race-workspace')
            return True
        except ValueError:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(provision,range(2)))==[False,True]
    with database.connect() as conn:
        owner=conn.execute("SELECT owner_user_id FROM workspaces WHERE id='race-workspace'").fetchone()[0]
    with pytest.raises(RuntimeError,match='synthetic rollback'):
        with database.connect() as conn:
            conn.execute("INSERT INTO file_objects(id,workspace_id,storage_key,storage_area,layout_version,kind,state,size_bytes,sha256,created_by,created_at) VALUES('rolled-back','race-workspace','synthetic-key','files',2,'submission','ready',50,?,?,'now')",('0'*64,owner))
            assert conn.execute("SELECT used_bytes FROM workspace_usage WHERE workspace_id='race-workspace'").fetchone()[0]==50
            raise RuntimeError('synthetic rollback')
    with database.connect() as conn:
        assert conn.execute("SELECT used_bytes FROM workspace_usage WHERE workspace_id='race-workspace'").fetchone()[0]==0
        assert conn.execute('SELECT COUNT(*) FROM file_objects').fetchone()[0]==0


def test_unknown_schema_constraints_hardlinks_and_restore_corruption_refuse(tmp_path):
    paths=fixture(tmp_path)
    external=tmp_path/'external'; external.write_bytes(b'must-not-be-read-through-shared-link')
    shared=paths[1]/'shared.bin'
    os.link(external,shared)
    with pytest.raises(MigrationError,match='硬链接'):
        preflight(*paths,**FLAGS)
    shared.unlink()
    with sqlite3.connect(paths[0]) as conn:
        conn.execute('ALTER TABLE projects ADD COLUMN unknown_owner TEXT')
    with pytest.raises(MigrationError,match='字段不匹配'):
        preflight(*paths,**FLAGS)


def test_cross_workspace_file_object_and_task_fk_reject(tmp_path):
    database=Database(tmp_path/'fresh.sqlite3'); database.initialize()
    database.provision_workspace('user-a','ws-a'); database.provision_workspace('user-b','ws-b')
    with database.connect() as conn:
        conn.execute("INSERT INTO file_objects(id,workspace_id,storage_key,storage_area,layout_version,kind,state,size_bytes,sha256,created_by,created_at) VALUES('b-file','ws-b','workspaces/ws-b/file.bin','files',2,'submission','ready',1,?,'user-b','t')",('0'*64,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO course_tables(id,workspace_id,name,storage_key,current_file_object_id,created_at,updated_at) VALUES('cross-course','ws-a','course','workspaces/ws-b/file.bin','b-file','t','t')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO workspace_tasks(id,workspace_id,user_id,kind,status,created_at,updated_at) VALUES('cross-task','ws-a','user-b','project_export','queued','t','t')")
