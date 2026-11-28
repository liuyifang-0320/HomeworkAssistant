"""Stage05F 治理演练：真实冻结 v9 / 物理文件 / 多租户；没有删除业务数据。"""
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.db import Database
from app.data_governance import SEAL_NAME, inventory, seal_snapshot
from app.preproduction import MARKER, prepare_profile, worker_lock


@pytest.fixture
def snapshot(tmp_path):
    root = tmp_path / ('stage05f-governance-' + uuid4().hex)
    profile = prepare_profile(root)
    data = Path(profile['data_root'])
    db = Database(data / 'app.sqlite3', auth_enabled=True, operations_enabled=True)
    db.initialize()
    content = b'synthetic student payload only'
    with db.connect() as conn:
        for side in ('a', 'b'):
            user, workspace = 'user-' + side, 'workspace-' + side
            conn.execute("INSERT INTO users VALUES(?,'suspended','now','now')", (user,))
            conn.execute("INSERT INTO workspaces VALUES(?,?,'suspended','now','now')", (workspace, user))
            conn.execute("INSERT INTO workspace_usage VALUES(?,0,'now')", (workspace,))
            conn.execute("INSERT INTO auth_accounts VALUES(?,?,?,?,'active','synthetic-not-a-password-hash',1,1,'local-v1','local-v1',1,1)",
                         ('account-' + side, user, side + '@example.test', side + '@example.test'))
            conn.execute("INSERT INTO course_tables(id,workspace_id,name,created_at,updated_at) VALUES(?,?,?,'now','now')",
                         ('course-' + side, workspace, '不应出现在报告中的班名-' + side))
            conn.execute("INSERT INTO projects(id,workspace_id,course_table_id,name,public_token,created_at,updated_at) VALUES(?,?,?,?,?,'now','now')",
                         ('project-' + side, workspace, 'course-' + side, '不应出现在报告中的项目名', 'private-public-token-' + side))
            for number in (1, 2):
                sid = f'student-{side}-{number}'
                conn.execute("INSERT INTO students(id,workspace_id,course_table_id,stable_key,student_no,name) VALUES(?,?,?,?,?,?)",
                             (sid, workspace, 'course-' + side, sid, '0050' + str(number), '不应出现在报告中的学生名'))
                conn.execute("INSERT INTO project_roster_snapshot(workspace_id,project_id,student_id,course_table_id,student_no_snapshot,name_snapshot) VALUES(?,?,?,?,?,?)",
                             (workspace, 'project-' + side, sid, 'course-' + side, '0050' + str(number), '不应出现在报告中的学生名'))
                object_id = uuid4().hex
                key = 'workspaces/' + workspace + '/' + object_id + '.bin'
                physical = data / 'files' / key
                physical.parent.mkdir(parents=True, exist_ok=True)
                physical.write_bytes(content)
                conn.execute("INSERT INTO file_objects VALUES(?,?,?,'files',2,'submission','ready',?,?,?,'now')",
                             (object_id, workspace, key, len(content), sha256(content).hexdigest(), user))
                conn.execute("INSERT INTO submissions(id,workspace_id,project_id,student_id,original_filename,normalized_filename,storage_path,submitted_at,version_no,file_object_id,size_bytes) VALUES(?,?,?,?,?,?,?,'now',1,?,?)",
                             (uuid4().hex, workspace, 'project-' + side, sid, '00501_学生名.txt', '00501_学生名.txt', key, object_id, len(content)))
    before = {p.relative_to(data).as_posix(): p.read_bytes() for p in data.rglob('*') if p.is_file()}
    return SimpleNamespace(root=root, profile=profile, data=data, db=db, before=before, tmp=tmp_path)


def unchanged(env):
    assert {p.relative_to(env.data).as_posix(): p.read_bytes() for p in env.data.rglob('*') if p.is_file()} == env.before


def test_seal_and_inventory_are_read_only_scoped_and_do_not_emit_personal_data(snapshot):
    result = seal_snapshot(snapshot.root, 'workspace-a', stopped=True)
    report = inventory(snapshot.root, 'workspace-a')
    assert result['snapshot_sha256'] == report['snapshot_sha256']
    assert report['counts']['students'] == 2 and report['counts']['submissions'] == 2
    assert report['counts']['auth_accounts'] == 1 and report['counts']['file_objects'] == 2
    assert report['file_bytes'] == len(b'synthetic student payload only') * 2
    assert not report['physical_deleted'] and not report['business_data_modified']
    raw = json.dumps(report, ensure_ascii=False)
    assert all(secret not in raw for secret in ('workspace-a', 'user-a', '@example.test', '学生名', 'private-public-token'))
    unchanged(snapshot)


def test_student_scope_excludes_other_student_and_shared_excel_delivery(snapshot):
    seal_snapshot(snapshot.root, 'workspace-a', stopped=True)
    report = inventory(snapshot.root, 'workspace-a', subject='student', student_id='student-a-1')
    assert report['counts']['students'] == 1 and report['counts']['submissions'] == 1
    assert report['counts']['file_objects'] == 1
    assert report['counts']['shared_containers_requiring_redaction'] == 1
    assert 'course_tables' not in report['counts'] and 'auth_accounts' not in report['counts']
    with pytest.raises(ValueError, match='不属于'):
        inventory(snapshot.root, 'workspace-a', subject='student', student_id='student-b-1')
    unchanged(snapshot)


def test_other_workspace_cannot_reuse_seal(snapshot):
    seal_snapshot(snapshot.root, 'workspace-a', stopped=True)
    with pytest.raises(ValueError, match='不匹配'):
        inventory(snapshot.root, 'workspace-b')
    unchanged(snapshot)


def test_seal_needs_stop_confirmation_and_frozen_target(snapshot):
    with pytest.raises(ValueError, match='停写'):
        seal_snapshot(snapshot.root, 'workspace-a')
    with snapshot.db.connect() as conn:
        conn.execute("UPDATE users SET status='active' WHERE id='user-a'")
        conn.execute("UPDATE workspaces SET status='active' WHERE id='workspace-a'")
    with pytest.raises(ValueError, match='冻结'):
        seal_snapshot(snapshot.root, 'workspace-a', stopped=True)
    assert not (snapshot.root / SEAL_NAME).exists()


@pytest.mark.parametrize('kind', ['session', 'task', 'mail', 'token'])
def test_frozen_status_alone_cannot_hide_active_session_task_or_mail(snapshot, kind):
    with snapshot.db.connect() as conn:
        if kind == 'session':
            conn.execute("INSERT INTO auth_sessions VALUES('s',?,'user-a',?,1,1,9999,NULL,1,'full',NULL,'browser')", ('1' * 64, '2' * 64))
        elif kind == 'task':
            conn.execute("INSERT INTO workspace_tasks VALUES('t','workspace-a','user-a','project-a','project_export','running','{}','now','now')")
        elif kind == 'token':
            conn.execute("INSERT INTO password_reset_tokens VALUES('t','account-a',?,1,9999,NULL,NULL)", ('3' * 64,))
        else:
            conn.execute("INSERT INTO auth_mail_tasks VALUES('t','account-a','password_changed',NULL,'failed',1,1,1)")
            conn.execute("INSERT INTO auth_mail_delivery VALUES('t','retry',NULL,1,9999,NULL,1)")
    with pytest.raises(ValueError, match='仍有'):
        seal_snapshot(snapshot.root, 'workspace-a', stopped=True)


def test_running_profile_worker_refuses_governance_even_if_operator_says_stopped(snapshot):
    with worker_lock(snapshot.profile):
        with pytest.raises(RuntimeError, match='worker'):
            seal_snapshot(snapshot.root, 'workspace-a', stopped=True)


@pytest.mark.parametrize('suffix', ['-wal', '-shm', '-journal', '.partial'])
def test_active_database_sidecars_and_partials_are_rejected(snapshot, suffix):
    (snapshot.data / ('app.sqlite3' + suffix)).write_bytes(b'synthetic active marker')
    with pytest.raises(ValueError, match='活动日志'):
        seal_snapshot(snapshot.root, 'workspace-a', stopped=True)


def test_new_untracked_file_or_changed_db_invalidates_seal(snapshot):
    seal_snapshot(snapshot.root, 'workspace-a', stopped=True)
    (snapshot.data / 'new-file.bin').write_bytes(b'new')
    with pytest.raises(ValueError, match='不匹配'):
        inventory(snapshot.root, 'workspace-a')


def test_no_marker_and_forged_production_marker_refuse_governance(snapshot):
    marker = snapshot.root / MARKER
    document = json.loads(marker.read_text())
    document['production'] = True
    marker.write_text(json.dumps(document), encoding='utf-8')
    with pytest.raises(RuntimeError):
        seal_snapshot(snapshot.root, 'workspace-a', stopped=True)
    marker.unlink()
    with pytest.raises(RuntimeError):
        seal_snapshot(snapshot.root, 'workspace-a', stopped=True)


def test_hard_linked_file_cannot_be_in_governance_snapshot(snapshot):
    import os
    outside = snapshot.tmp / 'outside.bin'
    outside.write_bytes(b'must not touch')
    os.link(outside, snapshot.data / 'linked.bin')
    with pytest.raises(ValueError, match='单链接'):
        seal_snapshot(snapshot.root, 'workspace-a', stopped=True)
    assert outside.read_bytes() == b'must not touch'


def test_v10_inventory_accepts_exact_new_contract_without_upgrading_v9_source(snapshot):
    import shutil
    from app.username_schema import prepare_username_database
    second = snapshot.tmp / ('stage05f-governance-v10-' + uuid4().hex)
    profile = prepare_profile(second)
    data = Path(profile['data_root'])
    prepare_username_database(snapshot.data / 'app.sqlite3', data / 'app.sqlite3', stopped=True, isolated_copy=True)
    shutil.copytree(snapshot.data / 'files', data / 'files')
    seal_snapshot(second, 'workspace-a', stopped=True)
    report = inventory(second, 'workspace-a')
    assert report['counts']['auth_accounts'] == 1
    assert report['counts']['auth_recovery_codes'] == 0
    assert report['counts']['students'] == 2
    unchanged(snapshot)


def test_cli_refuses_apply_and_keeps_output_outside_frozen_copy(snapshot, capsys):
    import importlib.util
    script = Path(__file__).resolve().parents[2] / 'scripts' / 'governance_stage05f.py'
    spec = importlib.util.spec_from_file_location('governance_stage05f_cli', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(['seal', '--root', str(snapshot.root), '--workspace-id', 'workspace-a', '--stopped',
                        '--output', str(snapshot.data / 'bad.json')]) == 2
    assert not (snapshot.root / SEAL_NAME).exists()
    output = snapshot.tmp / 'seal-output.json'
    assert module.main(['seal', '--root', str(snapshot.root), '--workspace-id', 'workspace-a', '--stopped',
                        '--output', str(output)]) == 0
    assert json.loads(output.read_text())['production'] is False
    with pytest.raises(SystemExit):
        module.main(['inventory', '--apply', '--output', str(snapshot.tmp / 'no.json')])
    unchanged(snapshot)
