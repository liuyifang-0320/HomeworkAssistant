"""Stage05D 本地认证 v8；旧 v7 只允许显式离线准备新副本。"""
import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

AUTH_SCHEMA = """
CREATE TABLE auth_accounts (
 id TEXT NOT NULL PRIMARY KEY, user_id TEXT UNIQUE REFERENCES users(id),
 email_display TEXT NOT NULL, email_normalized TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL CHECK(status IN ('pending_verification','active')),
 password_hash TEXT, verified_at REAL, auth_epoch INTEGER NOT NULL DEFAULT 0 CHECK(auth_epoch>=0),
 privacy_version TEXT NOT NULL, terms_version TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
 CHECK((status='pending_verification' AND user_id IS NULL AND password_hash IS NULL) OR
       (status='active' AND user_id IS NOT NULL AND password_hash IS NOT NULL AND verified_at IS NOT NULL))
);
CREATE TABLE auth_sessions (
 id TEXT NOT NULL PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64),
 user_id TEXT NOT NULL REFERENCES users(id), csrf_hash TEXT NOT NULL CHECK(length(csrf_hash)=64),
 created_at REAL NOT NULL, last_seen_at REAL NOT NULL, absolute_expires_at REAL NOT NULL,
 revoked_at REAL, auth_epoch INTEGER NOT NULL, scope TEXT NOT NULL CHECK(scope='full'),
 reauthenticated_at REAL, device_label TEXT NOT NULL DEFAULT '浏览器'
);
CREATE TABLE auth_preauth (
 id TEXT NOT NULL PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64),
 csrf_hash TEXT NOT NULL CHECK(length(csrf_hash)=64), created_at REAL NOT NULL, expires_at REAL NOT NULL,
 revoked_at REAL, token_attempts INTEGER NOT NULL DEFAULT 0 CHECK(token_attempts>=0)
);
CREATE TABLE email_verification_tokens (
 id TEXT NOT NULL PRIMARY KEY, account_id TEXT NOT NULL REFERENCES auth_accounts(id),
 token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64), created_at REAL NOT NULL, expires_at REAL NOT NULL,
 used_at REAL, revoked_at REAL
);
CREATE TABLE password_reset_tokens (
 id TEXT NOT NULL PRIMARY KEY, account_id TEXT NOT NULL REFERENCES auth_accounts(id),
 token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64), created_at REAL NOT NULL, expires_at REAL NOT NULL,
 used_at REAL, revoked_at REAL
);
CREATE TABLE auth_mail_tasks (
 id TEXT NOT NULL PRIMARY KEY, account_id TEXT NOT NULL REFERENCES auth_accounts(id),
 kind TEXT NOT NULL CHECK(kind IN ('verify_email','password_reset','password_changed')),
 token_id TEXT, status TEXT NOT NULL CHECK(status IN ('prepared','sent','failed')),
 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0 AND attempts<=3), created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX auth_session_user ON auth_sessions(user_id,revoked_at);
CREATE INDEX auth_verify_account ON email_verification_tokens(account_id,expires_at);
CREATE INDEX auth_reset_account ON password_reset_tokens(account_id,expires_at);
CREATE INDEX auth_preauth_expiry ON auth_preauth(expires_at);
CREATE TABLE auth_rate_limits (
 key_hash TEXT NOT NULL PRIMARY KEY CHECK(length(key_hash)=64), window_start REAL NOT NULL,
 requests INTEGER NOT NULL CHECK(requests>0)
);
CREATE TRIGGER auth_account_owner_immutable BEFORE UPDATE OF user_id ON auth_accounts
 WHEN OLD.user_id IS NOT NULL AND NEW.user_id IS NOT OLD.user_id
 BEGIN SELECT RAISE(ABORT,'account owner immutable'); END;
"""


def auth_schema():
    from .db import SCHEMA
    return SCHEMA.replace('CHECK(version=7)', 'CHECK(version=8)').replace('VALUES(7);', 'VALUES(8);', 1) + AUTH_SCHEMA


def prepare_auth_database(source, target, *, stopped=False, isolated_copy=False):
    """仅对明确已停机的本地合成 v7 副本建新数据库；不绑定任何旧用户邮箱。"""
    from .db import Database, SCHEMA, _schema_contract
    from .migration import _checked, _inside, _readonly
    source, target = _checked(source), _checked(target)
    if not stopped or not isolated_copy:
        raise ValueError('必须明确声明停机隔离副本')
    if (target.exists() or not source.is_file() or _inside(target, source.parent) or
            _inside(source, target.parent)):
        raise ValueError('源副本或全新目标无效')
    for suffix in ('-wal', '-shm', '-journal'):
        if Path(str(source) + suffix).exists():
            raise ValueError('源副本存在 SQLite 活动日志')
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    stage = target.parent / ('.auth-stage-' + uuid4().hex + '.sqlite3')
    try:
        with _readonly(source) as src:
            reference = sqlite3.connect(':memory:')
            try:
                reference.executescript(SCHEMA)
                if _schema_contract(src) != _schema_contract(reference):
                    raise ValueError('源不是完整已知 Stage05C v7 数据库')
            finally:
                reference.close()
            if src.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or src.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('源数据库完整性检查失败')
            if [row[0] for row in src.execute('SELECT version FROM schema_version')] != [7]:
                raise ValueError('源数据库不是已验收 Stage05C v7 版本')
            target.parent.mkdir(parents=True, exist_ok=True)
            _checked(target.parent)
            # sqlite3 的原生上下文只提交/回滚，不关闭连接；必须在验证、发布和清理前释放 Windows 文件句柄。
            with closing(sqlite3.connect(stage)) as dst:
                src.backup(dst)
                dst.execute('PRAGMA journal_mode=WAL')
                dst.executescript('BEGIN IMMEDIATE; DROP TABLE schema_version; '
                                 'CREATE TABLE schema_version (version INTEGER NOT NULL PRIMARY KEY CHECK(version=8)); '
                                 'INSERT INTO schema_version VALUES(8);' + AUTH_SCHEMA + 'COMMIT;')
        Database(stage, auth_enabled=True).initialize()
        if hashlib.sha256(source.read_bytes()).hexdigest() != before:
            raise RuntimeError('源副本发生变化')
        # link 提供 O_EXCL 语义；绝不覆盖检查后被并发创建的目标。
        os.link(stage, target)
    finally:
        for candidate in (stage, Path(str(stage) + '-wal'), Path(str(stage) + '-shm')):
            if candidate.exists():
                candidate.unlink()
    return {'source_sha256': before, 'target_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'schema_version': 8, 'legacy_claimed': False}
