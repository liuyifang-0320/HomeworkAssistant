"""Stage05E 显式本地运营 v9；不隐式改写已验收 v7/v8。"""
import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

OPERATIONS_SCHEMA = """
CREATE TABLE workspace_quota_policies (
 workspace_id TEXT NOT NULL PRIMARY KEY REFERENCES workspaces(id),
 max_projects INTEGER NOT NULL DEFAULT 100 CHECK(max_projects>=0),
 max_active_projects INTEGER NOT NULL DEFAULT 20 CHECK(max_active_projects>=0),
 max_storage_bytes INTEGER NOT NULL DEFAULT 1073741824 CHECK(max_storage_bytes>=0),
 writes_per_window INTEGER NOT NULL DEFAULT 300 CHECK(writes_per_window>=1),
 window_seconds INTEGER NOT NULL DEFAULT 60 CHECK(window_seconds>=1), updated_at TEXT NOT NULL
);
CREATE TABLE workspace_rate_limits (
 workspace_id TEXT NOT NULL REFERENCES workspaces(id), bucket TEXT NOT NULL CHECK(bucket IN ('admin','public')),
 window_start REAL NOT NULL, used_count INTEGER NOT NULL CHECK(used_count>=0), PRIMARY KEY(workspace_id,bucket)
);
CREATE TABLE auth_mail_delivery (
 task_id TEXT NOT NULL PRIMARY KEY REFERENCES auth_mail_tasks(id),
 status TEXT NOT NULL CHECK(status IN ('sending','retry','sent','expired','superseded')),
 lease_until REAL, next_attempt_at REAL NOT NULL, expires_at REAL NOT NULL,
 last_error_code TEXT, updated_at REAL NOT NULL
);
CREATE TABLE account_exports (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
 user_id TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('queued','running','ready','failed','cancelled','expired')),
 file_object_id TEXT, storage_name TEXT, sha256 TEXT, size_bytes INTEGER, created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, expires_at REAL NOT NULL, error_code TEXT,
 FOREIGN KEY(workspace_id,user_id) REFERENCES workspaces(id,owner_user_id),
 FOREIGN KEY(workspace_id,file_object_id) REFERENCES file_objects(workspace_id,id)
);
CREATE INDEX account_export_owner ON account_exports(workspace_id,user_id,created_at);
CREATE UNIQUE INDEX account_export_single_worker ON account_exports((1)) WHERE status IN ('queued','running');
CREATE TABLE account_closures (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), user_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('requested','confirmed','cancelled')),
 policy_version TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, confirmed_at REAL,
 FOREIGN KEY(workspace_id,user_id) REFERENCES workspaces(id,owner_user_id)
);
CREATE TABLE operations_audit (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
 actor TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TRIGGER account_export_workspace_immutable BEFORE UPDATE OF workspace_id,user_id ON account_exports
 WHEN NEW.workspace_id!=OLD.workspace_id OR NEW.user_id!=OLD.user_id
 BEGIN SELECT RAISE(ABORT,'account export owner immutable'); END;
CREATE TRIGGER closure_workspace_immutable BEFORE UPDATE OF workspace_id,user_id ON account_closures
 WHEN NEW.workspace_id!=OLD.workspace_id OR NEW.user_id!=OLD.user_id
 BEGIN SELECT RAISE(ABORT,'closure owner immutable'); END;
"""


def operations_schema():
    from .auth_schema import auth_schema
    return (auth_schema().replace('CHECK(version=8)', 'CHECK(version=9)')
            .replace('VALUES(8);', 'VALUES(9);', 1)
            .replace("'project_export','legacy_unclassified'", "'project_export','account_export','legacy_unclassified'")
            + OPERATIONS_SCHEMA)


def prepare_operations_database(source, target, *, stopped=False, isolated_copy=False):
    """完整 v8 停机合成副本→全新 v9 候选；源只读、摘要不变、拒绝活动日志/链接。"""
    from .db import Database, _schema_contract
    from .auth_schema import auth_schema
    from .migration import _checked, _inside, _readonly
    source, target = _checked(source), _checked(target)
    if not stopped or not isolated_copy:
        raise ValueError('必须明确声明停机隔离副本')
    if target.exists() or not source.is_file() or _inside(target, source.parent) or _inside(source, target.parent):
        raise ValueError('源副本或全新目标无效')
    if any(Path(str(source) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('源副本存在 SQLite 活动日志')
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    stage = target.parent / ('.operations-stage-' + uuid4().hex + '.sqlite3')
    try:
        with _readonly(source) as src:
            with closing(sqlite3.connect(':memory:')) as reference:
                reference.executescript(auth_schema())
                if _schema_contract(src) != _schema_contract(reference):
                    raise ValueError('源不是完整已知 Stage05D v8 数据库')
            if src.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or src.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('源数据库完整性检查失败')
            if [row[0] for row in src.execute('SELECT version FROM schema_version')] != [8]:
                raise ValueError('源数据库不是 v8')
            target.parent.mkdir(parents=True, exist_ok=True)
            _checked(target.parent)
            with closing(sqlite3.connect(stage)) as dst:
                # 用已知完整 v9 schema 新建再按 FK 顺序复制，而不 writable_schema 修改约束。
                dst.executescript(operations_schema())
                names = [r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                dst.execute('PRAGMA foreign_keys=OFF')
                dst.execute('BEGIN IMMEDIATE')
                for name in names:
                    if name == 'schema_version':
                        continue
                    rows = src.execute('SELECT * FROM "' + name + '"').fetchall()
                    if rows:
                        cols = [r[1] for r in src.execute('PRAGMA table_info("' + name + '")')]
                        dst.executemany('INSERT INTO "' + name + '" VALUES(' + ','.join('?' for _ in cols) + ')', rows)
                # 插入 file_objects 的触发器会累加；恢复源账本，保持逐对象计量一致。
                for row in src.execute('SELECT workspace_id,used_bytes,updated_at FROM workspace_usage'):
                    dst.execute('UPDATE workspace_usage SET used_bytes=?,updated_at=? WHERE workspace_id=?', (row[1], row[2], row[0]))
                dst.commit()
                dst.execute('PRAGMA journal_mode=WAL')
        Database(stage, auth_enabled=True, operations_enabled=True).initialize()
        if hashlib.sha256(source.read_bytes()).hexdigest() != before:
            raise RuntimeError('源副本发生变化')
        os.link(stage, target)
    finally:
        for candidate in (stage, Path(str(stage) + '-wal'), Path(str(stage) + '-shm')):
            candidate.unlink(missing_ok=True)
    return {'source_sha256': before, 'target_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'schema_version': 9, 'legacy_claimed': False}
