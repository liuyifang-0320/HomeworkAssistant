import sqlite3
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES (1);
CREATE TABLE IF NOT EXISTS course_tables (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, source_filename TEXT,
 active_sheet TEXT, storage_key TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS students (
 id TEXT PRIMARY KEY, course_table_id TEXT NOT NULL REFERENCES course_tables(id),
 stable_key TEXT NOT NULL, student_no TEXT NOT NULL, name TEXT NOT NULL,
 extra_fields_json TEXT NOT NULL DEFAULT '{}', active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
 UNIQUE(course_table_id, stable_key), UNIQUE(course_table_id, student_no)
);
CREATE TABLE IF NOT EXISTS projects (
 id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','active','closed')),
 course_table_id TEXT REFERENCES course_tables(id), assignment_column_name TEXT,
 note TEXT NOT NULL DEFAULT '', deadline TEXT, allow_resubmit INTEGER NOT NULL DEFAULT 1,
 allowed_extensions_json TEXT NOT NULL DEFAULT '[]', naming_tokens_json TEXT NOT NULL DEFAULT '[]',
 export_path TEXT, public_token TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_roster_snapshot (
 project_id TEXT NOT NULL REFERENCES projects(id), student_id TEXT NOT NULL REFERENCES students(id),
 student_no_snapshot TEXT NOT NULL, name_snapshot TEXT NOT NULL,
 extra_fields_snapshot TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(project_id,student_id)
);
CREATE TABLE IF NOT EXISTS submissions (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL, student_id TEXT NOT NULL,
 original_filename TEXT NOT NULL, normalized_filename TEXT NOT NULL, storage_path TEXT NOT NULL,
 submitted_at TEXT NOT NULL, late INTEGER NOT NULL DEFAULT 0,
 active_version INTEGER NOT NULL DEFAULT 1 CHECK(active_version IN (0,1)), version_no INTEGER NOT NULL CHECK(version_no>0),
 metadata_json TEXT NOT NULL DEFAULT '{}', UNIQUE(project_id,student_id,version_no),
 FOREIGN KEY(project_id,student_id) REFERENCES project_roster_snapshot(project_id,student_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_submission ON submissions(project_id,student_id) WHERE active_version=1;
CREATE TABLE IF NOT EXISTS drafts (
 project_id TEXT PRIMARY KEY REFERENCES projects(id), owner_id TEXT NOT NULL,
 draft_type TEXT NOT NULL DEFAULT 'project', draft_payload_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_exports (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
 snapshot_id TEXT NOT NULL, storage_name TEXT NOT NULL UNIQUE,
 preview_json TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL,
 created_at TEXT NOT NULL, UNIQUE(project_id,snapshot_id)
);
"""


SCHEMA_VERSION = 7
LEGACY_USER_ID = 'legacy-admin'
LEGACY_WORKSPACE_ID = 'legacy-workspace'
LEGACY_ADDITIONS = {
    'course_tables': {
        'fields_json': "TEXT NOT NULL DEFAULT '[]'", 'assignment_columns_json': "TEXT NOT NULL DEFAULT '[]'",
        'source_storage_key': 'TEXT', 'import_notice': "TEXT NOT NULL DEFAULT ''",
        'excel_locator_json': "TEXT NOT NULL DEFAULT '{}'", 'legacy_assignment_columns_json': "TEXT NOT NULL DEFAULT '[]'",
        'legacy_marks_json': "TEXT NOT NULL DEFAULT '[]'", 'import_request_id': 'TEXT', 'import_fingerprint': 'TEXT',
    },
    'projects': {
        'submission_fields_json': "TEXT NOT NULL DEFAULT '[]'", 'custom_fields_json': "TEXT NOT NULL DEFAULT '[]'",
        'schema_snapshot_json': "TEXT NOT NULL DEFAULT '[]'", 'creation_payload_json': 'TEXT',
    },
    'submissions': {
        'receipt_token': 'TEXT', 'request_id': 'TEXT', 'request_fingerprint': 'TEXT',
        'size_bytes': 'INTEGER CHECK(size_bytes IS NULL OR size_bytes >= 0)',
    },
}

SCHEMA = """
CREATE TABLE schema_version (version INTEGER NOT NULL PRIMARY KEY CHECK(version=7));
INSERT INTO schema_version VALUES(7);
CREATE TABLE users (
 id TEXT NOT NULL PRIMARY KEY, status TEXT NOT NULL DEFAULT 'active'
 CHECK(status IN ('active','suspended','deletion_pending','purging','deleted')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE workspaces (
 id TEXT NOT NULL PRIMARY KEY, owner_user_id TEXT NOT NULL UNIQUE REFERENCES users(id),
 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended','deletion_pending','purging','deleted')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(id,owner_user_id)
);
CREATE TABLE workspace_usage (
 workspace_id TEXT NOT NULL PRIMARY KEY REFERENCES workspaces(id), used_bytes INTEGER NOT NULL DEFAULT 0 CHECK(used_bytes>=0),
 updated_at TEXT NOT NULL
);
CREATE TABLE file_objects (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace_usage(workspace_id),
 storage_key TEXT NOT NULL, storage_area TEXT NOT NULL CHECK(storage_area IN ('files','exports')),
 layout_version INTEGER NOT NULL CHECK(layout_version IN (1,2)),
 kind TEXT NOT NULL CHECK(kind IN ('source_excel','managed_excel','submission','project_export','legacy_unclassified')),
 state TEXT NOT NULL CHECK(state IN ('ready','quarantined','staged','missing')),
 size_bytes INTEGER NOT NULL CHECK(size_bytes>=0), sha256 TEXT NOT NULL CHECK(length(sha256)=64),
 created_by TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(storage_area,storage_key), UNIQUE(workspace_id,id),
 FOREIGN KEY(workspace_id,created_by) REFERENCES workspaces(id,owner_user_id)
);
CREATE TABLE course_tables (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), name TEXT NOT NULL,
 source_filename TEXT, active_sheet TEXT, storage_key TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 fields_json TEXT NOT NULL DEFAULT '[]', assignment_columns_json TEXT NOT NULL DEFAULT '[]', source_storage_key TEXT,
 import_notice TEXT NOT NULL DEFAULT '', excel_locator_json TEXT NOT NULL DEFAULT '{}',
 legacy_assignment_columns_json TEXT NOT NULL DEFAULT '[]', legacy_marks_json TEXT NOT NULL DEFAULT '[]',
 import_request_id TEXT, import_fingerprint TEXT, current_file_object_id TEXT, source_file_object_id TEXT,
 UNIQUE(workspace_id,id),
 CHECK(storage_key IS NULL OR current_file_object_id IS NOT NULL),
 CHECK(source_storage_key IS NULL OR source_file_object_id IS NOT NULL),
 FOREIGN KEY(workspace_id,current_file_object_id) REFERENCES file_objects(workspace_id,id),
 FOREIGN KEY(workspace_id,source_file_object_id) REFERENCES file_objects(workspace_id,id)
);
CREATE TABLE students (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), course_table_id TEXT NOT NULL,
 stable_key TEXT NOT NULL, student_no TEXT NOT NULL, name TEXT NOT NULL,
 extra_fields_json TEXT NOT NULL DEFAULT '{}', active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
 UNIQUE(workspace_id,id), UNIQUE(workspace_id,id,course_table_id),
 UNIQUE(workspace_id,course_table_id,stable_key), UNIQUE(workspace_id,course_table_id,student_no),
 FOREIGN KEY(workspace_id,course_table_id) REFERENCES course_tables(workspace_id,id)
);
CREATE TABLE projects (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), name TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','active','closed')), course_table_id TEXT,
 assignment_column_name TEXT, note TEXT NOT NULL DEFAULT '', deadline TEXT,
 allow_resubmit INTEGER NOT NULL DEFAULT 1 CHECK(allow_resubmit IN (0,1)),
 allowed_extensions_json TEXT NOT NULL DEFAULT '[]', naming_tokens_json TEXT NOT NULL DEFAULT '[]',
 export_path TEXT, public_token TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 submission_fields_json TEXT NOT NULL DEFAULT '[]', custom_fields_json TEXT NOT NULL DEFAULT '[]',
 schema_snapshot_json TEXT NOT NULL DEFAULT '[]', creation_payload_json TEXT,
 UNIQUE(workspace_id,id), UNIQUE(workspace_id,id,course_table_id),
 CHECK(status='draft' OR (course_table_id IS NOT NULL AND assignment_column_name IS NOT NULL AND deadline IS NOT NULL)),
 FOREIGN KEY(workspace_id,course_table_id) REFERENCES course_tables(workspace_id,id)
);
CREATE TABLE project_roster_snapshot (
 workspace_id TEXT NOT NULL REFERENCES workspaces(id), project_id TEXT NOT NULL, student_id TEXT NOT NULL,
 course_table_id TEXT NOT NULL, student_no_snapshot TEXT NOT NULL, name_snapshot TEXT NOT NULL,
 extra_fields_snapshot TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(workspace_id,project_id,student_id),
 FOREIGN KEY(workspace_id,project_id,course_table_id) REFERENCES projects(workspace_id,id,course_table_id),
 FOREIGN KEY(workspace_id,student_id,course_table_id) REFERENCES students(workspace_id,id,course_table_id)
);
CREATE TABLE submissions (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), project_id TEXT NOT NULL, student_id TEXT NOT NULL,
 original_filename TEXT NOT NULL, normalized_filename TEXT NOT NULL, storage_path TEXT NOT NULL,
 submitted_at TEXT NOT NULL, late INTEGER NOT NULL DEFAULT 0 CHECK(late IN (0,1)),
 active_version INTEGER NOT NULL DEFAULT 1 CHECK(active_version IN (0,1)), version_no INTEGER NOT NULL CHECK(version_no>0),
 metadata_json TEXT NOT NULL DEFAULT '{}', receipt_token TEXT, request_id TEXT, request_fingerprint TEXT,
 size_bytes INTEGER CHECK(size_bytes IS NULL OR size_bytes>=0), file_object_id TEXT,
 UNIQUE(workspace_id,id), UNIQUE(workspace_id,project_id,student_id,version_no),
 CHECK(storage_path='' OR file_object_id IS NOT NULL),
 FOREIGN KEY(workspace_id,project_id,student_id) REFERENCES project_roster_snapshot(workspace_id,project_id,student_id),
 FOREIGN KEY(workspace_id,file_object_id) REFERENCES file_objects(workspace_id,id)
);
CREATE TABLE drafts (
 project_id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), owner_id TEXT NOT NULL,
 draft_type TEXT NOT NULL DEFAULT 'project', draft_payload_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL,
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id),
 FOREIGN KEY(workspace_id,owner_id) REFERENCES workspaces(id,owner_user_id)
);
CREATE TABLE project_exports (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), user_id TEXT NOT NULL,
 project_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, storage_name TEXT NOT NULL UNIQUE,
 preview_json TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
 created_at TEXT NOT NULL, file_object_id TEXT NOT NULL,
 UNIQUE(workspace_id,id), UNIQUE(workspace_id,project_id,snapshot_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id),
 FOREIGN KEY(workspace_id,user_id) REFERENCES workspaces(id,owner_user_id),
 FOREIGN KEY(workspace_id,file_object_id) REFERENCES file_objects(workspace_id,id)
);
CREATE TABLE workspace_tasks (
 id TEXT NOT NULL PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id), user_id TEXT NOT NULL,
 project_id TEXT, kind TEXT NOT NULL CHECK(kind='project_export'),
 status TEXT NOT NULL CHECK(status IN ('queued','running','ready','failed','cancelled')),
 payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 FOREIGN KEY(workspace_id,user_id) REFERENCES workspaces(id,owner_user_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id)
);
CREATE TABLE migration_runs (
 migration_id TEXT NOT NULL PRIMARY KEY, source_schema_digest TEXT NOT NULL, source_backup_digest TEXT NOT NULL,
 target_schema_digest TEXT NOT NULL, binding_digest TEXT NOT NULL, approval_ref TEXT NOT NULL,
 phase TEXT NOT NULL CHECK(phase IN ('prepared','copying','validating','completed')),
 cursor TEXT, counts_json TEXT NOT NULL, tool_digest TEXT NOT NULL, completed_at TEXT
);
CREATE UNIQUE INDEX one_active_submission ON submissions(workspace_id,project_id,student_id) WHERE active_version=1;
CREATE UNIQUE INDEX unique_project_assignment ON projects(workspace_id,course_table_id,assignment_column_name) WHERE status!='draft';
CREATE UNIQUE INDEX unique_submission_receipt ON submissions(receipt_token);
CREATE UNIQUE INDEX unique_submission_request ON submissions(workspace_id,project_id,request_id);
CREATE UNIQUE INDEX unique_import_request ON course_tables(workspace_id,import_request_id);
CREATE INDEX course_workspace_created ON course_tables(workspace_id,created_at,id);
CREATE INDEX project_workspace_status ON projects(workspace_id,status,created_at,id);
CREATE INDEX project_workspace_course ON projects(workspace_id,course_table_id);
CREATE INDEX student_workspace_course ON students(workspace_id,course_table_id);
CREATE INDEX snapshot_workspace_course ON project_roster_snapshot(workspace_id,course_table_id);
CREATE INDEX submission_workspace_active ON submissions(workspace_id,project_id,active_version);
CREATE INDEX submission_workspace_time ON submissions(workspace_id,project_id,submitted_at);
CREATE INDEX draft_workspace_updated ON drafts(workspace_id,updated_at,project_id);
CREATE INDEX export_workspace_project ON project_exports(workspace_id,project_id,created_at);
CREATE INDEX file_workspace_state ON file_objects(workspace_id,state,kind);
CREATE INDEX task_workspace_status ON workspace_tasks(workspace_id,status,created_at);
CREATE INDEX course_workspace_current_object ON course_tables(workspace_id,current_file_object_id);
CREATE INDEX course_workspace_source_object ON course_tables(workspace_id,source_file_object_id);
CREATE INDEX submission_workspace_object ON submissions(workspace_id,file_object_id);
CREATE INDEX export_workspace_object ON project_exports(workspace_id,file_object_id);
CREATE INDEX task_workspace_project ON workspace_tasks(workspace_id,project_id);
CREATE TRIGGER file_usage_insert AFTER INSERT ON file_objects BEGIN
 UPDATE workspace_usage SET used_bytes=used_bytes+NEW.size_bytes,updated_at=NEW.created_at WHERE workspace_id=NEW.workspace_id;
END;
CREATE TRIGGER file_usage_delete AFTER DELETE ON file_objects BEGIN
 UPDATE workspace_usage SET used_bytes=used_bytes-OLD.size_bytes WHERE workspace_id=OLD.workspace_id;
END;
CREATE TRIGGER file_usage_resize AFTER UPDATE OF size_bytes ON file_objects BEGIN
 UPDATE workspace_usage SET used_bytes=used_bytes-OLD.size_bytes+NEW.size_bytes WHERE workspace_id=NEW.workspace_id;
END;
CREATE TRIGGER workspace_owner_immutable BEFORE UPDATE OF id,owner_user_id ON workspaces
 WHEN NEW.id!=OLD.id OR NEW.owner_user_id!=OLD.owner_user_id BEGIN SELECT RAISE(ABORT,'workspace owner immutable'); END;
"""
for _table in ('course_tables', 'students', 'projects', 'project_roster_snapshot', 'submissions',
               'drafts', 'project_exports', 'file_objects', 'workspace_tasks'):
    SCHEMA += f"""CREATE TRIGGER {_table}_workspace_immutable BEFORE UPDATE OF workspace_id ON {_table}
     WHEN NEW.workspace_id!=OLD.workspace_id BEGIN SELECT RAISE(ABORT,'workspace immutable'); END;
"""


class LegacyMigrationRequired(RuntimeError):
    """旧库必须经受控离线迁移；启动函数不认领、不回填真实历史数据。"""


def provision_workspace(conn, user_id, workspace_id, now=None):
    if any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value)
           for value in (user_id, workspace_id)):
        raise ValueError('身份标识无效')
    now = now or datetime.now(timezone.utc).isoformat()
    user = conn.execute('SELECT id FROM users WHERE id=?', (user_id,)).fetchone()
    owner = conn.execute('SELECT id,owner_user_id FROM workspaces WHERE id=? OR owner_user_id=?',
                         (workspace_id, user_id)).fetchall()
    if owner and (len(owner) != 1 or owner[0]['id'] != workspace_id or owner[0]['owner_user_id'] != user_id):
        raise ValueError('Workspace 已绑定其他拥有者，禁止认领或合并')
    if not user:
        conn.execute('INSERT INTO users(id,created_at,updated_at) VALUES(?,?,?)', (user_id,now,now))
    if not owner:
        conn.execute('INSERT INTO workspaces(id,owner_user_id,created_at,updated_at) VALUES(?,?,?,?)',
                     (workspace_id,user_id,now,now))
    conn.execute('INSERT OR IGNORE INTO workspace_usage(workspace_id,updated_at) VALUES(?,?)', (workspace_id,now))


def _schema_contract(conn):
    return [tuple(row) for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]


class Database:
    def __init__(self, path: Path, *, auth_enabled=False, operations_enabled=False, auth_method='email'):
        self.path = path
        self.auth_enabled = auth_enabled
        self.operations_enabled = operations_enabled
        self.auth_method = auth_method
        if auth_method not in {'email', 'username'}:
            raise ValueError('认证方式无效')
        if auth_enabled and auth_method == 'username' and not operations_enabled:
            raise ValueError('用户名认证必须复用 Workspace 运营隔离')
        if operations_enabled and not auth_enabled:
            raise ValueError('运营模式必须显式启用认证')

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        from .auth_schema import AUTH_SCHEMA, auth_schema
        schema = auth_schema() if self.auth_enabled else SCHEMA
        version = 8 if self.auth_enabled else SCHEMA_VERSION
        if self.operations_enabled:
            from .operations_schema import operations_schema
            schema, version = operations_schema(), 9
        if self.auth_enabled and self.auth_method == 'username':
            from .username_schema import username_schema
            schema, version = username_schema(), 10
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if tables:
                columns = {row[1] for row in conn.execute('PRAGMA table_info(projects)')}
                if 'workspace_id' not in columns:
                    raise LegacyMigrationRequired('旧数据没有 Workspace 归属；请对停机隔离副本执行 Stage05C 离线预检与迁移，禁止启动时自动认领')
                versions = [row[0] for row in conn.execute('SELECT version FROM schema_version')]
                if versions != [version]:
                    raise RuntimeError('Workspace 数据库版本不匹配；拒绝隐式升级或降级')
                expected = {'users','workspaces','workspace_usage','file_objects','workspace_tasks','migration_runs',
                            'course_tables','students','projects','project_roster_snapshot','submissions','drafts','project_exports','schema_version'}
                if self.auth_enabled:
                    expected |= {'auth_accounts', 'auth_sessions', 'auth_preauth', 'email_verification_tokens',
                                 'password_reset_tokens', 'auth_mail_tasks', 'auth_rate_limits'}
                if self.operations_enabled:
                    expected |= {'workspace_quota_policies', 'workspace_rate_limits', 'auth_mail_delivery',
                                 'account_exports', 'account_closures', 'operations_audit'}
                if self.auth_enabled and self.auth_method == 'username':
                    expected.add('auth_recovery_codes')
                if tables != expected:
                    raise RuntimeError('Workspace 数据库结构不完整或包含未知表')
                reference = sqlite3.connect(':memory:')
                try:
                    reference.executescript(schema)
                    if _schema_contract(conn) != _schema_contract(reference):
                        raise RuntimeError('Workspace 数据库结构/索引/约束与已知版本不匹配')
                finally:
                    reference.close()
                if conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
                    raise RuntimeError('Workspace 数据库外键损坏')
                if conn.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
                    raise RuntimeError('Workspace 数据库日志模式不匹配；拒绝在启动时更改已有数据库')
                return
            conn.execute('PRAGMA journal_mode = WAL')
            conn.executescript(schema)
            if not self.auth_enabled:
                provision_workspace(conn, LEGACY_USER_ID, LEGACY_WORKSPACE_ID)

    def provision_workspace(self, user_id, workspace_id, now=None):
        """只供受控服务器配置、迁移与隔离测试；没有 HTTP 注册/认领入口。"""
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            provision_workspace(conn,user_id,workspace_id,now)
