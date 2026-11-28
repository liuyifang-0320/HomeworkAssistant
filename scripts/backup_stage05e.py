"""显式本地认证备份/恢复；不要求重新启用 legacy ADMIN_TOKEN。"""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from backup_stage04a import BackupError, backup, checked_path, restore

ROOT = Path(__file__).resolve().parents[1]


def validate_recovery(data, config):
    """无秘密的恢复清单必须与完整已知 v8/v9/v10 库一致；不启动应用。"""
    data, config = checked_path(data), checked_path(config)
    expected_keys = {'format', 'schema_version', 'auth_enabled', 'operations_enabled',
                     'app_env', 'public_registration', 'mail_mode'}
    try:
        if config.stat().st_size > 4096:
            raise ValueError()
        value = json.loads(config.read_text(encoding='utf-8'))
        if (set(value) != expected_keys or value['format'] != 'stage05e-local-recovery-v1'
                or type(value['schema_version']) is not int or value['schema_version'] not in {8, 9, 10}
                or value['auth_enabled'] is not True or type(value['operations_enabled']) is not bool
                or value['operations_enabled'] != (value['schema_version'] in {9, 10})
                or value['app_env'] != 'development' or value['public_registration'] is not False
                or value['mail_mode'] != ('disabled' if value['schema_version'] == 10 else 'memory')):
            raise ValueError()
        sys.path.insert(0, str(ROOT / 'backend'))
        try:
            from app.auth_schema import auth_schema
            from app.db import _schema_contract
            from app.operations_schema import operations_schema
            from app.username_schema import username_schema
        finally:
            sys.path.remove(str(ROOT / 'backend'))
        path = checked_path(data / 'app.sqlite3')
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = data / ('app.sqlite3' + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                checked_path(sidecar)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as connection, closing(sqlite3.connect(':memory:')) as reference:
            reference.executescript(username_schema() if value['schema_version'] == 10 else operations_schema() if value['operations_enabled'] else auth_schema())
            if _schema_contract(connection) != _schema_contract(reference):
                raise ValueError()
            if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or connection.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError()
        return value
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        raise BackupError('认证恢复清单或数据库结构不匹配；禁止降级或回退旧凭据') from None


def write_local_recovery_config(data, *, schema_version=9):
    data = checked_path(data)
    if schema_version not in {8, 9, 10}:
        raise BackupError('仅支持本地已验收认证版本')
    path = data / 'auth-recovery.json'
    value = {'format': 'stage05e-local-recovery-v1', 'schema_version': schema_version,
             'auth_enabled': True, 'operations_enabled': schema_version in {9, 10},
             'app_env': 'development', 'public_registration': False,
             'mail_mode': 'disabled' if schema_version == 10 else 'memory'}
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    try:
        validate_recovery(data, path)
    except BaseException:
        path.unlink()
        raise
    return value


def capture_restore_controls(data, output, *, stopped=False, isolated_copy=False):
    """冻结后的独立状态清单；不得从待恢复旧备份自身生成。"""
    data, output = checked_path(data), checked_path(output)
    if not stopped or not isolated_copy or output.exists() or data == output or data in output.parents:
        raise BackupError('控制清单必须来自停机合成目录，并写到独立新路径')
    validate_recovery(data, data / 'auth-recovery.json')
    with closing(sqlite3.connect((data / 'app.sqlite3').as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        statuses = {row[0]: {'owner_user_id': row[1], 'workspace_status': row[2], 'user_status': row[3]}
                    for row in conn.execute('SELECT w.id,w.owner_user_id,w.status,u.status FROM workspaces w JOIN users u ON u.id=w.owner_user_id')}
        auth_state = _auth_state(conn)
    value = {'format': 'stage05e-restore-controls-v1', 'synthetic_only': True,
             'captured_at': datetime.now(timezone.utc).isoformat(), 'workspaces': statuses, 'auth_state': auth_state}
    with output.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    return {'workspace_count': len(statuses), 'synthetic_only': True}


def _auth_state(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(auth_accounts)')}
    names = ['id', 'user_id', 'email_display', 'email_normalized', 'status', 'password_hash', 'verified_at',
             'privacy_version', 'terms_version', 'created_at']
    username = 'username_display' in columns
    if username:
        names += ['username_display', 'username_normalized', 'identity_method']
    rows = conn.execute('SELECT ' + ','.join(names + ['auth_epoch']) + ' FROM auth_accounts').fetchall()
    # 不写出密码PHC；冻结/会话撤销引发epoch变化可重放，凭据变化则必须前向恢复。
    result = {}
    for row in rows:
        state = list(row[:-1])
        if username:
            # 码的签发/消费/撤销/轮换也是认证状态；旧备份不能恢复已使用的码。
            codes = conn.execute('''SELECT id,code_hash,created_at,expires_at,used_at,revoked_at
                                    FROM auth_recovery_codes WHERE account_id=? ORDER BY id''', (row[0],)).fetchall()
            state.append([list(code) for code in codes])
        result[row[0]] = {'credential_sha256': sha256(json.dumps(state, ensure_ascii=False,
            separators=(',', ':')).encode('utf-8')).hexdigest(), 'auth_epoch': row[-1]}
    return result


def apply_restore_controls(data, control_file):
    control_file = checked_path(control_file)
    try:
        if control_file.stat().st_size > 2_000_000:
            raise ValueError()
        value = json.loads(control_file.read_text(encoding='utf-8'))
        if value.get('format') != 'stage05e-restore-controls-v1' or value.get('synthetic_only') is not True:
            raise ValueError()
        statuses = value['workspaces']
        if not isinstance(statuses, dict):
            raise ValueError()
        now = datetime.now(timezone.utc)
        with closing(sqlite3.connect(data / 'app.sqlite3')) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('BEGIN IMMEDIATE')
            owners = conn.execute('SELECT id,owner_user_id FROM workspaces').fetchall()
            if set(statuses) != {row[0] for row in owners}:
                raise ValueError('T1 Workspace 集合不同；禁止用旧备份静默丢弃新账号')
            old_auth, latest_auth = _auth_state(conn), value['auth_state']
            if not isinstance(latest_auth, dict) or set(old_auth) != set(latest_auth):
                raise ValueError('认证账号集合变化；须保留T1新状态')
            for account_id, record in old_auth.items():
                latest = latest_auth[account_id]
                if (set(latest) != {'credential_sha256', 'auth_epoch'}
                        or latest['credential_sha256'] != record['credential_sha256']
                        or type(latest['auth_epoch']) is not int or latest['auth_epoch'] < 0):
                    raise ValueError('T1认证凭据变化；禁止恢复旧密码或旧身份')
                conn.execute('UPDATE auth_accounts SET auth_epoch=? WHERE id=?',
                             (max(record['auth_epoch'], latest['auth_epoch']) + 1, account_id))
            # 无论是否冻结，都不从备份恢复有效会话/验证/重置能力。
            conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE revoked_at IS NULL', (now.timestamp(),))
            conn.execute('UPDATE auth_preauth SET revoked_at=? WHERE revoked_at IS NULL', (now.timestamp(),))
            for token_table in ['email_verification_tokens', 'password_reset_tokens']:
                conn.execute('UPDATE ' + token_table + ' SET revoked_at=? WHERE used_at IS NULL AND revoked_at IS NULL', (now.timestamp(),))
            conn.execute("UPDATE auth_mail_tasks SET status='failed' WHERE status!='sent'")
            conn.execute("UPDATE auth_mail_delivery SET status='superseded',lease_until=NULL,updated_at=? WHERE status!='sent'", (now.timestamp(),))
            severity = {'active': 0, 'suspended': 1, 'deletion_pending': 2, 'purging': 3, 'deleted': 4}
            for wid, uid in owners:
                item = statuses[wid]
                allowed = {'active', 'suspended', 'deletion_pending', 'purging', 'deleted'}
                if (set(item) != {'owner_user_id', 'workspace_status', 'user_status'} or item['owner_user_id'] != uid
                        or item['workspace_status'] not in allowed or item['user_status'] not in allowed):
                    raise ValueError()
                # 最新清单永远不能把备份中已冻结/注销者自动恢复 active。
                current = conn.execute('SELECT w.status,u.status FROM workspaces w JOIN users u ON u.id=w.owner_user_id WHERE w.id=?', (wid,)).fetchone()
                # 冻结/注销不可被旧暂停状态掩盖；user和workspace取四者最严格状态。
                strictest = max([current[0], current[1], item['workspace_status'], item['user_status']], key=severity.__getitem__)
                ws_status = user_status = strictest
                if ws_status == 'active' and user_status == 'active':
                    continue
                conn.execute('UPDATE workspaces SET status=?,updated_at=? WHERE id=?', (ws_status, now.isoformat(), wid))
                conn.execute('UPDATE users SET status=?,updated_at=? WHERE id=?', (user_status, now.isoformat(), uid))
                conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL', (now.timestamp(), uid))
                for table in ['email_verification_tokens', 'password_reset_tokens']:
                    conn.execute('UPDATE ' + table + ' SET revoked_at=? WHERE account_id IN (SELECT id FROM auth_accounts WHERE user_id=?) AND used_at IS NULL', (now.timestamp(), uid))
                conn.execute("UPDATE auth_mail_tasks SET status='failed' WHERE account_id IN (SELECT id FROM auth_accounts WHERE user_id=?) AND status!='sent'", (uid,))
                conn.execute("UPDATE account_exports SET status='cancelled',updated_at=? WHERE workspace_id=? AND status IN ('queued','running')", (now.isoformat(), wid))
                conn.execute("UPDATE workspace_tasks SET status='cancelled',updated_at=? WHERE workspace_id=? AND status IN ('queued','running')", (now.isoformat(), wid))
                conn.execute('INSERT INTO operations_audit VALUES(?,?,?,?,?,?)',
                             (uuid4().hex, wid, 'restore-controls', 'replay_freeze', 'latest-independent-controls', now.isoformat()))
            conn.commit()
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        raise BackupError('最新控制清单无效、缺失或归属不符；恢复已阻止') from None


if __name__ == '__main__':
    # 使用旧工具的路径/停机/完整清单和空目录恢复边界，新增的恢复清单不含密码或 SMTP 凭据。
    from backup_stage04a import main
    main()
