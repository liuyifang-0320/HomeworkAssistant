"""Stage05F 只读数据盘点：冻结合成副本；没有业务删除入口。

输出只保留计数和引用摘要，不输出用户名、学生姓名、联系方式或令牌。
注销冻结不是删除；本工具不自动修改、导出或删除个人信息。
"""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from .storage import has_reparse_component

SEAL_NAME = '.stage05f-governance-seal.json'
FORMAT = 'homework-stage05f-governance-v1'
SUBJECTS = {'administrator', 'student'}
MAX_METADATA_BYTES = 1024 * 1024

def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def _hash(value):
    return sha256(_canonical(value)).hexdigest()


def _file(path):
    if has_reparse_component(path) or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('治理路径必须是普通单链接文件')
    return path


def _json(path):
    _file(path)
    if path.stat().st_size > MAX_METADATA_BYTES:
        raise ValueError('治理元数据超过上限')
    return json.loads(path.read_text(encoding='utf-8'))


def _profile(root):
    from .preproduction import load_profile
    root = Path(root)
    if has_reparse_component(root):
        raise ValueError('治理目录不得包含链接')
    profile = load_profile(root)
    root = root.resolve()
    if not isinstance(profile, dict):
        raise ValueError('隔离档案格式无效')
    data = Path(profile['data_root'])
    if data != root / 'data' or not data.is_dir() or has_reparse_component(data):
        raise ValueError('治理数据必须位于本轮隔离目录')
    return root, profile, data


def _tree(data):
    result = {}
    for path in sorted(data.rglob('*')):
        if has_reparse_component(path):
            raise ValueError('治理数据包含链接')
        if path.is_dir():
            continue
        _file(path)
        if path.name.endswith(('-wal', '-shm', '-journal', '.partial')):
            raise ValueError('治理副本存在活动日志或未完成文件')
        with path.open('rb') as stream:
            from hashlib import file_digest
            result[path.relative_to(data).as_posix()] = {
                'size': path.stat().st_size, 'sha256': file_digest(stream, 'sha256').hexdigest()}
    if 'app.sqlite3' not in result:
        raise ValueError('治理副本缺数据库')
    return result


@contextmanager
def _database(data):
    from .db import _schema_contract
    from .operations_schema import operations_schema
    target = _file(data / 'app.sqlite3')
    with closing(sqlite3.connect(target.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        versions = [r[0] for r in conn.execute('SELECT version FROM schema_version')]
        if versions == [9]:
            schema = operations_schema()
        elif versions == [10]:
            from .username_schema import username_schema
            schema = username_schema()
        else:
            raise ValueError('治理只接受完整已知 v9/v10 副本')
        with closing(sqlite3.connect(':memory:')) as expected:
            expected.executescript(schema)
            if _schema_contract(conn) != _schema_contract(expected):
                raise ValueError('治理只接受完整已知 v9/v10 副本')
        if (conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok'
                or conn.execute('PRAGMA foreign_key_check').fetchone()):
            raise ValueError('治理数据库完整性无效')
        yield conn


def _frozen(conn, workspace_id):
    if not isinstance(workspace_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', workspace_id):
        raise ValueError('Workspace 标识无效')
    row = conn.execute('SELECT w.owner_user_id,w.status,u.status AS user_status FROM workspaces w '
                       'JOIN users u ON u.id=w.owner_user_id WHERE w.id=?', (workspace_id,)).fetchone()
    if row is None or row['status'] not in {'suspended', 'deletion_pending'} or row['user_status'] != row['status']:
        raise ValueError('治理申请必须使用明确冻结的目标账号副本')
    if conn.execute('SELECT 1 FROM auth_sessions WHERE user_id=? AND revoked_at IS NULL', (row['owner_user_id'],)).fetchone():
        raise ValueError('治理目标仍有未撤销会话')
    for table in ('workspace_tasks', 'account_exports'):
        if conn.execute(f"SELECT 1 FROM {table} WHERE workspace_id=? AND status IN ('queued','running')", (workspace_id,)).fetchone():
            raise ValueError('治理目标仍有未停止任务')
    for table in ('email_verification_tokens', 'password_reset_tokens'):
        if conn.execute(f'SELECT 1 FROM {table} WHERE used_at IS NULL AND revoked_at IS NULL AND account_id IN '
                        '(SELECT id FROM auth_accounts WHERE user_id=?)', (row['owner_user_id'],)).fetchone():
            raise ValueError('治理目标仍有未撤销邮件令牌')
    if conn.execute("SELECT 1 FROM auth_mail_delivery d JOIN auth_mail_tasks t ON t.id=d.task_id "
                    "JOIN auth_accounts a ON a.id=t.account_id WHERE a.user_id=? "
                    "AND d.status NOT IN ('sent','expired','superseded')", (row['owner_user_id'],)).fetchone():
        raise ValueError('治理目标仍有未停止发信任务')
    return row


def seal_snapshot(root, workspace_id, *, stopped=False):
    """仅显式停机后封存新合成 profile，不冻结账号、不复制或修改数据库。"""
    if stopped is not True:
        raise ValueError('必须明确确认合成副本已停写停发信')
    root, profile, data = _profile(root)
    from .preproduction import worker_lock
    with worker_lock(profile):
        tree = _tree(data)
        with _database(data) as conn:
            row = _frozen(conn, workspace_id)
            owner = row['owner_user_id']
        if tree != _tree(data):
            raise ValueError('封存期间副本发生变化')
        document = {'format': FORMAT, 'profile_id': profile['profile_id'],
                    'workspace_ref': _hash([profile['profile_id'], workspace_id]),
                    'owner_ref': _hash([profile['profile_id'], owner]),
                    'snapshot_sha256': _hash(tree), 'files': tree, 'stopped': True,
                    'synthetic_operator_assertion': True, 'production': False}
        destination = root / SEAL_NAME
        if has_reparse_component(destination):
            raise ValueError('封存标记路径无效')
        with destination.open('x', encoding='utf-8') as stream:
            json.dump(document, stream, ensure_ascii=False, sort_keys=True)
    return {key: value for key, value in document.items() if key != 'files'}


def inventory(root, workspace_id, *, subject='administrator', student_id=None):
    from .preproduction import worker_lock
    _, profile, _ = _profile(root)
    with worker_lock(profile):
        return _inventory(root, workspace_id, subject=subject, student_id=student_id)


def _inventory(root, workspace_id, *, subject='administrator', student_id=None):
    if subject not in SUBJECTS or (subject == 'student') != (student_id is not None):
        raise ValueError('治理对象范围无效')
    root, profile, data = _profile(root)
    seal = _json(root / SEAL_NAME)
    tree = _tree(data)
    if (seal.get('format') != FORMAT or seal.get('profile_id') != profile['profile_id']
            or seal.get('workspace_ref') != _hash([profile['profile_id'], workspace_id])
            or seal.get('stopped') is not True or seal.get('production') is not False
            or seal.get('snapshot_sha256') != _hash(tree) or seal.get('files') != tree):
        raise ValueError('治理封存证据不匹配或副本已改变')
    counts = {}
    with _database(data) as conn:
        row = _frozen(conn, workspace_id)
        if seal.get('owner_ref') != _hash([profile['profile_id'], row['owner_user_id']]):
            raise ValueError('治理账号归属发生变化')
        if subject == 'administrator':
            for table in ('course_tables', 'students', 'projects', 'project_roster_snapshot', 'submissions',
                          'drafts', 'project_exports', 'workspace_tasks', 'account_exports', 'account_closures',
                          'operations_audit', 'file_objects'):
                counts[table] = conn.execute(f'SELECT COUNT(*) FROM {table} WHERE workspace_id=?', (workspace_id,)).fetchone()[0]
            for table in ('auth_accounts', 'auth_sessions'):
                counts[table] = conn.execute(f'SELECT COUNT(*) FROM {table} WHERE user_id=?', (row['owner_user_id'],)).fetchone()[0]
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_recovery_codes'").fetchone():
                counts['auth_recovery_codes'] = conn.execute('SELECT COUNT(*) FROM auth_recovery_codes WHERE account_id IN '
                                                             '(SELECT id FROM auth_accounts WHERE user_id=?)', (row['owner_user_id'],)).fetchone()[0]
            byte_count = conn.execute('SELECT COALESCE(SUM(size_bytes),0) FROM file_objects WHERE workspace_id=?', (workspace_id,)).fetchone()[0]
            subject_ref = seal['owner_ref']
        else:
            if not isinstance(student_id, str) or not conn.execute('SELECT 1 FROM students WHERE workspace_id=? AND id=?', (workspace_id, student_id)).fetchone():
                raise ValueError('学生不属于申请范围')
            for table, column in (('students', 'id'), ('project_roster_snapshot', 'student_id'), ('submissions', 'student_id')):
                counts[table] = conn.execute(f'SELECT COUNT(*) FROM {table} WHERE workspace_id=? AND {column}=?', (workspace_id, student_id)).fetchone()[0]
            objects = conn.execute('SELECT DISTINCT f.id,f.size_bytes FROM file_objects f JOIN submissions s '
                                   'ON s.workspace_id=f.workspace_id AND s.file_object_id=f.id '
                                   'WHERE s.workspace_id=? AND s.student_id=?', (workspace_id, student_id)).fetchall()
            counts['file_objects'] = len(objects)
            counts['shared_containers_requiring_redaction'] = conn.execute('SELECT COUNT(DISTINCT course_table_id) FROM project_roster_snapshot WHERE workspace_id=? AND student_id=?', (workspace_id, student_id)).fetchone()[0]
            byte_count = sum(item['size_bytes'] for item in objects)
            subject_ref = _hash([profile['profile_id'], workspace_id, student_id])
    if tree != _tree(data):
        raise ValueError('盘点期间副本发生变化')
    return {'format': FORMAT, 'synthetic': True, 'production': False,
            'workspace_ref': seal['workspace_ref'], 'subject': subject, 'subject_ref': subject_ref,
            'snapshot_sha256': seal['snapshot_sha256'], 'counts': counts, 'file_bytes': byte_count,
            'business_data_modified': False, 'physical_deleted': False,
            'backup_scope': 'not_inspected_manual_manifest_required'}

