"""Stage05E 完整冻结合成快照演练。无 HTTP、无线上切换或自动认领。"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import uuid4

from .migration import _checked, _inside, _files, _readonly
from .auth_schema import prepare_auth_database
from .operations_schema import prepare_operations_database
from .db import Database, LEGACY_USER_ID, LEGACY_WORKSPACE_ID


def prepare_full_candidate(source_root, target_root, *, stopped=False, isolated_copy=False):
    """完整目录的只读源→新候选；只允许已知 v7/v8，复制全部历史对象。"""
    source, target = _checked(source_root), _checked(target_root)
    if not stopped or not isolated_copy or not source.is_dir() or target.exists() or _inside(target, source) or _inside(source, target):
        raise ValueError('必须是已停机合成快照和不重叠的全新候选目录')
    database = source / 'app.sqlite3'
    if any(Path(str(database) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('拒绝活动 SQLite 日志')
    before = _files(source)
    with _readonly(database) as conn:
        version = conn.execute('SELECT version FROM schema_version').fetchone()[0]
    if version not in {7, 8}:
        raise ValueError('只接受已知 v7/v8 隔离源副本')
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = target.parent / ('.stage05e-candidate-' + uuid4().hex)
    stage.mkdir()
    v8 = stage / 'v8'
    final = stage / 'candidate'
    final.mkdir()
    try:
        if version == 7:
            prepare_auth_database(database, v8 / 'app.sqlite3', stopped=True, isolated_copy=True)
            source_db = v8 / 'app.sqlite3'
        else:
            source_db = database
        prepare_operations_database(source_db, final / 'app.sqlite3', stopped=True, isolated_copy=True)
        for name, record in before.items():
            if name in {'app.sqlite3', 'auth-recovery.json', 'admin-token.txt'}:
                continue
            destination = final / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with (source / name).open('rb') as src, destination.open('xb') as dst:
                shutil.copyfileobj(src, dst)
            if hashlib.sha256(destination.read_bytes()).hexdigest() != record['sha256']:
                raise ValueError('完整对象复制 SHA 不符')
        Database(final / 'app.sqlite3', auth_enabled=True, operations_enabled=True).initialize()
        if _files(source) != before:
            raise ValueError('冻结源发生变化')
        # Windows rename 对已存在目标拒绝；Linux 也不替换已有非空候选。
        if target.exists():
            raise ValueError('候选已存在')
        os.rename(final, target)
    finally:
        # 仅清理本函数创建且核对过的临时目录，绝不删除源或目标。
        resolved_stage = _checked(stage)
        if resolved_stage.parent != target.parent or not resolved_stage.name.startswith('.stage05e-candidate-'):
            raise ValueError('临时目录范围错误')
        shutil.rmtree(resolved_stage)
    return {'schema_version': 9, 'source_schema': version, 'source_unchanged': True,
            'copied_objects': len(before) - 1, 'legacy_bound': False,
            'source_database_sha256': before['app.sqlite3']['sha256']}


def bind_synthetic_legacy(database, email, password, *, stopped=False, isolated_copy=False,
                          confirmation='', actor='', proof_reference=''):
    """离线可信操作者确认合成邮箱归属；绝不改变 Workspace owner 或注册用户身份。"""
    if (not stopped or not isolated_copy or confirmation != 'BIND_SYNTHETIC_LEGACY_ONLY'
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', actor)
            or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', proof_reference)):
        raise ValueError('缺少停机合成声明、受控操作者或可信证明引用')
    from .auth import normalize_email, PasswordManager
    shown, normalized = normalize_email(email)
    if not normalized.endswith('.test'):
        raise ValueError('本轮只允许合成 .test 邮箱绑定')
    path = _checked(database)
    if any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('源存在活动日志')
    db = Database(path, auth_enabled=True, operations_enabled=True)
    db.initialize()
    passwords = PasswordManager()
    passwords.validate(password)
    encoded = passwords.hash(password)
    now = datetime.now(timezone.utc)
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        ws = conn.execute('SELECT owner_user_id,status FROM workspaces WHERE id=?', (LEGACY_WORKSPACE_ID,)).fetchone()
        if ws is None or ws['owner_user_id'] != LEGACY_USER_ID or ws['status'] != 'active':
            raise ValueError('无有效合成 legacy Workspace')
        if conn.execute('SELECT 1 FROM auth_accounts WHERE user_id=? OR email_normalized=?', (LEGACY_USER_ID, normalized)).fetchone():
            raise ValueError('legacy 或邮箱已绑定；拒绝重绑、转移或合并')
        conn.execute('''INSERT INTO auth_accounts(id,user_id,email_display,email_normalized,status,password_hash,
                        verified_at,auth_epoch,privacy_version,terms_version,created_at,updated_at)
                        VALUES(?,?,?,?,'active',?,?,0,'local-review-v1','local-review-v1',?,?)''',
                     (uuid4().hex, LEGACY_USER_ID, shown, normalized, encoded, now.timestamp(), now.timestamp(), now.timestamp()))
        conn.execute('INSERT INTO operations_audit VALUES(?,?,?,?,?,?)',
                     (uuid4().hex, LEGACY_WORKSPACE_ID, actor, 'synthetic_legacy_bind', proof_reference, now.isoformat()))
    return {'legacy_owner_changed': False, 'new_workspace_created': False, 'synthetic_binding': True,
            'proof_reference': proof_reference, 'production_binding': False}


def record_cutover_phase(path, phase, *, isolated_copy=False):
    """演练单调写入屏障；T1 后禁止 T0 覆盖。实际生产切换本轮不实现。"""
    path = _checked(path)
    if not isolated_copy or phase not in {'T0', 'T1'}:
        raise ValueError('只允许显式合成演练阶段')
    old = json.loads(path.read_text(encoding='utf-8')) if path.exists() else None
    if old and old['phase'] == 'T1':
        raise ValueError('T1 屏障不可后退或重置')
    value = {'phase': phase, 'synthetic_only': True, 'recorded_at': datetime.now(timezone.utc).isoformat()}
    if phase == 'T0':
        with path.open('x', encoding='utf-8') as out:
            json.dump(value, out)
    else:
        if not old or old['phase'] != 'T0':
            raise ValueError('缺少 T0 冻结记录')
        # 显式提交写入屏障之后才可启动合成写入。
        path.write_text(json.dumps(value), encoding='utf-8')
    return value


def classify_synthetic_legacy_object(database, storage_root, key, expected_sha256, *,
                                     stopped=False, isolated_copy=False, actor='', proof_reference=''):
    """人工证明的合成旧单域孤儿计费；未知多租户路径绝不自动认领。"""
    if (not stopped or not isolated_copy or not re.fullmatch(r'[a-f0-9]{32}\.bin', key)
            or not re.fullmatch(r'[a-f0-9]{64}', expected_sha256)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', actor)
            or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', proof_reference)):
        raise ValueError('缺少合成停机、源快照SHA或可信归属证明')
    from .tenancy import TenantContext
    from . import file_objects
    path = _checked(Path(storage_root) / key)
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected_sha256:
        raise ValueError('未知对象与冻结源SHA不一致')
    db = Database(_checked(database), auth_enabled=True, operations_enabled=True)
    db.initialize()
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        owners = conn.execute('SELECT id,owner_user_id FROM workspaces').fetchall()
        if len(owners) != 1 or tuple(owners[0]) != (LEGACY_WORKSPACE_ID, LEGACY_USER_ID):
            raise ValueError('不是已证明的合成旧单域，禁止猜测归属')
        existing = conn.execute('SELECT 1 FROM file_objects WHERE storage_area=? AND storage_key=?', ('files', key)).fetchone()
        if existing:
            raise ValueError('对象已登记，禁止重算或覆盖')
        stamp = datetime.now(timezone.utc).isoformat()
        file_objects.register(conn, TenantContext(LEGACY_USER_ID, LEGACY_WORKSPACE_ID), key, content, 'legacy_unclassified', stamp)
        conn.execute('INSERT INTO operations_audit VALUES(?,?,?,?,?,?)',
                     (uuid4().hex, LEGACY_WORKSPACE_ID, actor, 'synthetic_legacy_object_classified', proof_reference, stamp))
    return {'source_sha_checked': True, 'owner_proven_by_operator': True, 'object_deleted': False, 'charged_bytes': len(content)}


def require_t0_rollback(path):
    state = json.loads(_checked(path).read_text(encoding='utf-8'))
    if state.get('phase') != 'T0' or state.get('synthetic_only') is not True:
        raise ValueError('T1 已恢复写入；禁止用 T0 覆盖，须冻结新状态备份并前向修复')
    return True
