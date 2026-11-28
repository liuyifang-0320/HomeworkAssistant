"""完整合成快照迁移、可信绑定、T1屏障和不复活冻结账号的恢复。"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest

from app.db import Database, LEGACY_USER_ID, LEGACY_WORKSPACE_ID
from app.operations_migration import (prepare_full_candidate, bind_synthetic_legacy,
                                      record_cutover_phase, require_t0_rollback)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from backup_stage04a import BackupError, backup, restore
from backup_stage05e import write_local_recovery_config, validate_recovery, capture_restore_controls


def files(root):
    return {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


def source(tmp_path, version=7):
    root = tmp_path / 'v7-source'
    db = Database(root / 'app.sqlite3')
    db.initialize()
    (root / 'files' / 'workspaces' / LEGACY_WORKSPACE_ID).mkdir(parents=True)
    (root / 'files' / 'workspaces' / LEGACY_WORKSPACE_ID / 'history.bin').write_bytes(b'all synthetic historical bytes')
    (root / 'exports').mkdir()
    (root / 'exports' / 'history.zip').write_bytes(b'synthetic archive bytes preserved')
    return root


def candidate(tmp_path):
    src = source(tmp_path)
    target = tmp_path / 'v9-new'
    before = files(src)
    result = prepare_full_candidate(src, target, stopped=True, isolated_copy=True)
    assert result['source_unchanged'] and result['schema_version'] == 9
    assert files(src) == before
    return target


def test_full_frozen_copy_keeps_history_source_and_requires_explicit_binding(tmp_path):
    target = candidate(tmp_path)
    db = Database(target / 'app.sqlite3', auth_method='email', auth_enabled=True, operations_enabled=True)
    db.initialize()
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_accounts').fetchone()[0] == 0
        assert conn.execute('SELECT owner_user_id FROM workspaces').fetchone()[0] == LEGACY_USER_ID
    assert (target / 'files/workspaces' / LEGACY_WORKSPACE_ID / 'history.bin').read_bytes() == b'all synthetic historical bytes'
    bind_synthetic_legacy(target / 'app.sqlite3', 'legacy@example.test', '仅合成演练的独立长密码 Legacy2026',
                          stopped=True, isolated_copy=True, confirmation='BIND_SYNTHETIC_LEGACY_ONLY',
                          actor='synthetic-operator', proof_reference='proof-local-0001')
    with db.connect() as conn:
        assert conn.execute('SELECT user_id FROM auth_accounts').fetchone()[0] == LEGACY_USER_ID
        assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM operations_audit').fetchone()[0] == 1
    with pytest.raises(ValueError):
        bind_synthetic_legacy(target / 'app.sqlite3', 'another@example.test', '仅合成演练的独立长密码 Legacy2026',
                              stopped=True, isolated_copy=True, confirmation='BIND_SYNTHETIC_LEGACY_ONLY',
                              actor='synthetic-operator', proof_reference='proof-local-0002')


@pytest.mark.parametrize('flags', [{}, {'stopped': True}, {'isolated_copy': True}])
def test_candidate_requires_both_authorized_flags_and_does_not_touch_source(tmp_path, flags):
    src = source(tmp_path)
    before = files(src)
    with pytest.raises(ValueError):
        prepare_full_candidate(src, tmp_path / 'new', **flags)
    assert files(src) == before and not (tmp_path / 'new').exists()


def test_candidate_rejects_overlap_existing_target_and_active_logs(tmp_path):
    src = source(tmp_path)
    for dest in [src / 'new', src.parent, src]:
        with pytest.raises(ValueError):
            prepare_full_candidate(src, dest, stopped=True, isolated_copy=True)
    (src / 'app.sqlite3-wal').write_bytes(b'active sentinel')
    with pytest.raises(ValueError):
        prepare_full_candidate(src, tmp_path / 'new', stopped=True, isolated_copy=True)


def test_source_hardlink_is_rejected_before_copy(tmp_path):
    src = source(tmp_path)
    os.link(src / 'files/workspaces' / LEGACY_WORKSPACE_ID / 'history.bin', tmp_path / 'hardlink.bin')
    with pytest.raises(ValueError):
        prepare_full_candidate(src, tmp_path / 'new', stopped=True, isolated_copy=True)


def test_t1_barrier_never_permits_t0_rollback_or_silent_reset(tmp_path):
    marker = tmp_path / 'cutover.json'
    record_cutover_phase(marker, 'T0', isolated_copy=True)
    assert require_t0_rollback(marker)
    record_cutover_phase(marker, 'T1', isolated_copy=True)
    for phase in ['T0', 'T1']:
        with pytest.raises(ValueError):
            record_cutover_phase(marker, phase, isolated_copy=True)
    with pytest.raises(ValueError, match='T1'):
        require_t0_rollback(marker)


def test_v9_backup_uses_recovery_config_and_replays_current_freeze(tmp_path):
    target = candidate(tmp_path)
    db = Database(target / 'app.sqlite3', auth_method='email', auth_enabled=True, operations_enabled=True)
    db.provision_workspace('synthetic-B', 'workspace-B')
    write_local_recovery_config(target)
    assert not (target / 'admin-token.txt').exists()
    archive = tmp_path / 'frozen-before-pause.zip'
    backup(target, target / 'files', archive, stopped=True)
    with db.connect() as conn:
        conn.execute("UPDATE workspaces SET status='suspended' WHERE id=?", (LEGACY_WORKSPACE_ID,))
    controls = tmp_path / 'latest-controls.json'
    capture_restore_controls(target, controls, stopped=True, isolated_copy=True)
    restored = tmp_path / 'restored'
    restore(archive, restored, operational_controls=controls)
    recovered = Database(restored / 'app.sqlite3', auth_method='email', auth_enabled=True, operations_enabled=True)
    recovered.initialize()
    with recovered.connect() as conn:
        assert conn.execute('SELECT status FROM workspaces WHERE id=?', (LEGACY_WORKSPACE_ID,)).fetchone()[0] == 'suspended'
        assert conn.execute("SELECT status FROM workspaces WHERE id='workspace-B'").fetchone()[0] == 'active'
        assert conn.execute("SELECT COUNT(*) FROM operations_audit WHERE action='replay_freeze'").fetchone()[0] == 1


def test_v9_restore_without_controls_or_wrong_owner_never_publishes(tmp_path):
    target = candidate(tmp_path)
    write_local_recovery_config(target)
    archive = tmp_path / 'auth.zip'
    backup(target, target / 'files', archive, stopped=True)
    with pytest.raises(BackupError, match='清单'):
        restore(archive, tmp_path / 'unsafe')
    assert not (tmp_path / 'unsafe').exists()
    controls = tmp_path / 'controls.json'
    capture_restore_controls(target, controls, stopped=True, isolated_copy=True)
    data = json.loads(controls.read_text())
    data['workspaces'][LEGACY_WORKSPACE_ID]['owner_user_id'] = 'untrusted-other'
    controls.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(BackupError):
        restore(archive, tmp_path / 'wrong', operational_controls=controls)
    assert not (tmp_path / 'wrong').exists()


def test_recovery_config_cannot_enable_public_or_production_or_accept_unknown_schema(tmp_path):
    target = candidate(tmp_path)
    write_local_recovery_config(target)
    path = target / 'auth-recovery.json'
    original = json.loads(path.read_text())
    for field, value in [('public_registration', True), ('app_env', 'production'), ('mail_mode', 'smtp'), ('schema_version', 8)]:
        path.write_text(json.dumps({**original, field: value}), encoding='utf-8')
        with pytest.raises(BackupError):
            validate_recovery(target, path)
    path.write_text(json.dumps(original), encoding='utf-8')
    with closing(sqlite3.connect(target / 'app.sqlite3')) as conn:
        conn.execute('CREATE TABLE hidden_privilege(id TEXT)')
    with pytest.raises(BackupError):
        validate_recovery(target, path)
