"""Stage05F 用户名凭据 v10；复用同一 auth_accounts/Workspace，拒绝隐式升级旧库。"""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
from uuid import uuid4


USERNAME_ACCOUNT_SCHEMA = """
CREATE TABLE auth_accounts (
 id TEXT NOT NULL PRIMARY KEY, user_id TEXT UNIQUE REFERENCES users(id),
 email_display TEXT, email_normalized TEXT UNIQUE,
 username_display TEXT, username_normalized TEXT UNIQUE,
 identity_method TEXT NOT NULL DEFAULT 'email' CHECK(identity_method IN ('email','username')),
 status TEXT NOT NULL CHECK(status IN ('pending_verification','active')),
 password_hash TEXT, verified_at REAL, auth_epoch INTEGER NOT NULL DEFAULT 0 CHECK(auth_epoch>=0),
 privacy_version TEXT NOT NULL, terms_version TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
 CHECK((identity_method='email' AND email_display IS NOT NULL AND email_normalized IS NOT NULL
        AND username_display IS NULL AND username_normalized IS NULL AND
        ((status='pending_verification' AND user_id IS NULL AND password_hash IS NULL) OR
         (status='active' AND user_id IS NOT NULL AND password_hash IS NOT NULL AND verified_at IS NOT NULL))) OR
       (identity_method='username' AND username_display IS NOT NULL AND username_normalized IS NOT NULL
        AND email_display IS NULL AND email_normalized IS NULL AND verified_at IS NULL
        AND status='active' AND user_id IS NOT NULL AND password_hash IS NOT NULL))
);
"""

RECOVERY_SCHEMA = """
CREATE TABLE auth_recovery_codes (
 id TEXT NOT NULL PRIMARY KEY, account_id TEXT NOT NULL REFERENCES auth_accounts(id),
 code_hash TEXT NOT NULL UNIQUE CHECK(length(code_hash)=64), created_at REAL NOT NULL,
 expires_at REAL, used_at REAL, revoked_at REAL,
 CHECK(expires_at IS NULL OR expires_at>created_at)
);
CREATE INDEX auth_recovery_account ON auth_recovery_codes(account_id,revoked_at,used_at);
CREATE UNIQUE INDEX auth_recovery_one_current ON auth_recovery_codes(account_id)
 WHERE used_at IS NULL AND revoked_at IS NULL;
CREATE TRIGGER auth_identity_method_immutable BEFORE UPDATE OF identity_method ON auth_accounts
 WHEN NEW.identity_method!=OLD.identity_method
 BEGIN SELECT RAISE(ABORT,'account identity method immutable'); END;
"""


def username_schema():
    from .auth_schema import AUTH_SCHEMA
    from .operations_schema import operations_schema
    old_account = AUTH_SCHEMA[:AUTH_SCHEMA.index('CREATE TABLE auth_sessions')]
    return (operations_schema().replace('CHECK(version=9)', 'CHECK(version=10)')
            .replace('VALUES(9);', 'VALUES(10);', 1)
            .replace(old_account, USERNAME_ACCOUNT_SCHEMA, 1) + RECOVERY_SCHEMA)


def prepare_username_database(source, target, *, stopped=False, isolated_copy=False):
    """完整停机 v9 合成副本→全新 v10；不绑定用户名，不认领任何历史 Workspace。"""
    from .db import Database, _schema_contract
    from .operations_schema import operations_schema
    from .migration import _checked, _inside, _readonly
    source, target = _checked(source), _checked(target)
    if not stopped or not isolated_copy:
        raise ValueError('必须明确声明停机隔离副本')
    if target.exists() or not source.is_file() or _inside(target, source.parent) or _inside(source, target.parent):
        raise ValueError('源副本或全新目标无效')
    if any(Path(str(source) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('源副本存在 SQLite 活动日志')
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    stage = target.parent / ('.username-stage-' + uuid4().hex + '.sqlite3')
    try:
        with _readonly(source) as src:
            with closing(sqlite3.connect(':memory:')) as reference:
                reference.executescript(operations_schema())
                if _schema_contract(src) != _schema_contract(reference):
                    raise ValueError('源不是完整已知 Stage05E v9 数据库')
            if src.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or src.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('源数据库完整性检查失败')
            if [row[0] for row in src.execute('SELECT version FROM schema_version')] != [9]:
                raise ValueError('源数据库不是 v9')
            target.parent.mkdir(parents=True, exist_ok=True)
            _checked(target.parent)
            with closing(sqlite3.connect(stage)) as dst:
                dst.executescript(username_schema())
                names = [r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                dst.execute('PRAGMA foreign_keys=OFF')
                dst.execute('BEGIN IMMEDIATE')
                for name in names:
                    if name == 'schema_version':
                        continue
                    cols = [r[1] for r in src.execute('PRAGMA table_info("' + name + '")')]
                    rows = src.execute('SELECT * FROM "' + name + '"').fetchall()
                    if rows:
                        # auth_accounts 的新列取默认 email，所有原 ID/hash/epoch/归属原样保留。
                        column_names = ','.join('"' + col + '"' for col in cols)
                        dst.executemany('INSERT INTO "' + name + '"(' + column_names + ') VALUES(' + ','.join('?' for _ in cols) + ')', rows)
                for row in src.execute('SELECT workspace_id,used_bytes,updated_at FROM workspace_usage'):
                    dst.execute('UPDATE workspace_usage SET used_bytes=?,updated_at=? WHERE workspace_id=?', (row[1],row[2],row[0]))
                dst.commit()
                dst.execute('PRAGMA journal_mode=WAL')
        Database(stage, auth_enabled=True, operations_enabled=True, auth_method='username').initialize()
        if hashlib.sha256(source.read_bytes()).hexdigest() != before:
            raise RuntimeError('源副本发生变化')
        os.link(stage, target)
    finally:
        for candidate in (stage, Path(str(stage) + '-wal'), Path(str(stage) + '-shm')):
            candidate.unlink(missing_ok=True)
    return {'source_sha256': before, 'target_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'schema_version':10, 'legacy_claimed':False, 'username_bound':False}
