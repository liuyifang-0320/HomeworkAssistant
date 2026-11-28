"""Stage05E 本地运营配额：计费以全部受管对象为准，调用者必须持有写事务。"""
import math
import hashlib
import os
from pathlib import Path
import shutil
from uuid import uuid4
from datetime import datetime, timezone

from fastapi import HTTPException


# 仅供本地评审；公开政策和保存期限须另经 Leader 批准。
DEFAULT_POLICY = {'max_projects': 100, 'max_active_projects': 20,
                  'max_storage_bytes': 1024 * 1024 * 1024,
                  'writes_per_window': 300, 'window_seconds': 60}


def settings(value=None):
    result = {**DEFAULT_POLICY, **(value or {})}
    if set(result) != set(DEFAULT_POLICY):
        raise ValueError('未知 Workspace 配额设置')
    for key, item in result.items():
        if not isinstance(item, int) or isinstance(item, bool) or item < (1 if key in {'window_seconds', 'writes_per_window'} else 0):
            raise ValueError('Workspace 配额必须为有效整数')
        if item > 2**53 - 1:
            raise ValueError('Workspace 配额过大')
    return result


def enabled(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_quota_policies'").fetchone() is not None


def ensure_policy(conn, context, defaults=None):
    policy = settings(defaults)
    timestamp = datetime.now(timezone.utc).isoformat()
    conn.execute('''INSERT OR IGNORE INTO workspace_quota_policies
        (workspace_id,max_projects,max_active_projects,max_storage_bytes,writes_per_window,window_seconds,updated_at)
        VALUES (?,?,?,?,?,?,?)''', (context.workspace_id, *(policy[key] for key in DEFAULT_POLICY), timestamp))
    return policy_for(conn, context.workspace_id)


def policy_for(conn, workspace_id):
    row = conn.execute('SELECT * FROM workspace_quota_policies WHERE workspace_id=?', (workspace_id,)).fetchone()
    return {key: row[key] for key in DEFAULT_POLICY} if row else dict(DEFAULT_POLICY)


def set_policy(conn, workspace_id, changes, *, actor, reason):
    """受控本地运维入口；没有跨租户 HTTP 配置界面，调用者提交同一写事务和审计。"""
    if (not isinstance(changes, dict) or not changes or set(changes) - set(DEFAULT_POLICY) or
            not isinstance(actor, str) or not actor.strip() or len(actor) > 120 or
            not isinstance(reason, str) or not reason.strip() or len(reason) > 240):
        raise ValueError('配额调整必须提供有效字段、本地操作身份和原因')
    if not conn.in_transaction:
        raise ValueError('配额调整必须在受控事务中执行')
    if conn.execute('SELECT 1 FROM workspaces WHERE id=?', (workspace_id,)).fetchone() is None:
        raise ValueError('Workspace 不存在')
    updated = settings({**policy_for(conn, workspace_id), **changes})
    timestamp = datetime.now(timezone.utc).isoformat()
    conn.execute('''INSERT INTO workspace_quota_policies
        (workspace_id,max_projects,max_active_projects,max_storage_bytes,writes_per_window,window_seconds,updated_at)
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(workspace_id) DO UPDATE SET
        max_projects=excluded.max_projects,max_active_projects=excluded.max_active_projects,
        max_storage_bytes=excluded.max_storage_bytes,writes_per_window=excluded.writes_per_window,
        window_seconds=excluded.window_seconds,updated_at=excluded.updated_at''',
                 (workspace_id, *(updated[key] for key in DEFAULT_POLICY), timestamp))
    conn.execute('INSERT INTO operations_audit(id,workspace_id,actor,action,reason,created_at) VALUES(?,?,?,?,?,?)',
                 (uuid4().hex, workspace_id, actor.strip(), 'quota_policy_changed', reason.strip(), timestamp))
    return updated


def check_storage(conn, workspace_id, additional_bytes, *, kind=None):
    if not enabled(conn):
        return
    if not isinstance(additional_bytes, int) or isinstance(additional_bytes, bool) or additional_bytes < 0:
        raise ValueError('无效受管对象大小')
    row = conn.execute('''SELECT u.used_bytes,
        (SELECT COALESCE(SUM(f.size_bytes),0) FROM file_objects f WHERE f.workspace_id=u.workspace_id) AS measured,
        (SELECT COALESCE(SUM(f.size_bytes),0) FROM file_objects f WHERE f.workspace_id=u.workspace_id AND kind='account_export') AS account_export_bytes
        FROM workspace_usage u WHERE u.workspace_id=?''', (workspace_id,)).fetchone()
    if row is None or row['used_bytes'] != row['measured']:
        raise HTTPException(503, '容量账本需要核验，请稍后重试或联系管理员')
    # 权益导出使用独立有界临时预算；总账仍覆盖这些对象，避免满普通配额封死数据权益。
    if kind == 'account_export':
        return
    if row['used_bytes'] - row['account_export_bytes'] + additional_bytes > policy_for(conn, workspace_id)['max_storage_bytes']:
        raise HTTPException(413, 'Workspace 存储配额不足，请联系管理员')


def check_project_count(conn, workspace_id, *, additional_total=0, additional_active=0):
    row = conn.execute("SELECT COUNT(*) AS total,COALESCE(SUM(status='active'),0) AS active FROM projects WHERE workspace_id=?",
                       (workspace_id,)).fetchone()
    policy = policy_for(conn, workspace_id)
    if row['total'] + additional_total > policy['max_projects']:
        raise HTTPException(409, 'Workspace 项目数量已达上限，请先清理草稿或联系管理员')
    if row['active'] + additional_active > policy['max_active_projects']:
        raise HTTPException(409, 'Workspace 活跃项目已达上限，请先结束其他项目')


def consume_write(conn, context, *, bucket, timestamp):
    """独立事务提交计数后再执行业务，失败请求不能通过回滚重置预算。"""
    if bucket not in {'admin', 'public'}:
        raise ValueError('无效 Workspace 速率分区')
    if hasattr(timestamp, 'timestamp'):
        timestamp = timestamp.timestamp()
    policy = policy_for(conn, context.workspace_id)
    row = conn.execute('SELECT window_start,used_count FROM workspace_rate_limits WHERE workspace_id=? AND bucket=?',
                       (context.workspace_id, bucket)).fetchone()
    if row is None or timestamp >= row['window_start'] + policy['window_seconds']:
        conn.execute('''INSERT INTO workspace_rate_limits(workspace_id,bucket,window_start,used_count) VALUES(?,?,?,1)
            ON CONFLICT(workspace_id,bucket) DO UPDATE SET window_start=excluded.window_start,used_count=1''',
                     (context.workspace_id, bucket, timestamp))
        return
    if row['used_count'] >= policy['writes_per_window']:
        retry = max(1, math.ceil(row['window_start'] + policy['window_seconds'] - timestamp))
        raise HTTPException(429, 'Workspace 操作过于频繁，请稍后重试', headers={'Retry-After': str(retry)})
    conn.execute('UPDATE workspace_rate_limits SET used_count=used_count+1 WHERE workspace_id=? AND bucket=?',
                 (context.workspace_id, bucket))


def usage(conn, context):
    from .file_objects import usage as object_usage
    counts = conn.execute("SELECT COUNT(*) AS total,COALESCE(SUM(status='active'),0) AS active FROM projects WHERE workspace_id=?",
                          (context.workspace_id,)).fetchone()
    totals, policy = object_usage(conn, context), policy_for(conn, context.workspace_id)
    account_bytes = conn.execute("SELECT COALESCE(SUM(size_bytes),0) FROM file_objects WHERE workspace_id=? AND kind='account_export'",
                                 (context.workspace_id,)).fetchone()[0]
    ordinary = totals['total_bytes'] - account_bytes
    return {**totals, 'quota': policy, 'projects': dict(counts),
            'account_export_bytes': account_bytes, 'ordinary_used_bytes': ordinary,
            'remaining_bytes': max(0, policy['max_storage_bytes'] - ordinary),
            'quota_policy_version': 'local-review-v1'}


def check_physical(paths, additional_bytes, floor_bytes):
    """同一卷只判一次；在写锁内预留本次全部新增字节和操作系统安全余量。"""
    if (not isinstance(floor_bytes, int) or isinstance(floor_bytes, bool) or floor_bytes < 0 or
            not isinstance(additional_bytes, int) or additional_bytes < 0):
        raise ValueError('物理存储安全余量设置无效')
    checked = set()
    for path in paths:
        folder = Path(path)
        device = folder.stat().st_dev
        if device in checked:
            continue
        checked.add(device)
        if shutil.disk_usage(folder).free < floor_bytes + additional_bytes:
            raise HTTPException(507, '本机存储安全余量不足，请稍后重试或联系管理员')


def reconcile_storage(db, storage_root, export_root):
    """启动前受控对账：不删除未知文件；可信 Workspace 路径孤儿登记隔离并计费。

    单进程启动调用，不作为周期扫描；不跟随 reparse。未能确定归属的实物要求人工核查。
    """
    from .storage import has_reparse_component
    report = {'registered': 0, 'quarantined_orphans': 0, 'orphan_bytes': 0,
              'missing': 0, 'tampered': 0, 'unowned_files': 0, 'unowned_bytes': 0,
              'unsafe_paths': 0}
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        records = {(row['storage_area'], row['storage_key']): row for row in conn.execute('SELECT * FROM file_objects')}
        seen = set()
        timestamp = datetime.now(timezone.utc).isoformat()

        def audit(workspace_id, action, reason):
            conn.execute('INSERT INTO operations_audit(id,workspace_id,actor,action,reason,created_at) VALUES(?,?,?,?,?,?)',
                         (uuid4().hex, workspace_id, 'local-startup-reconciliation', action, reason, timestamp))

        for area, root in [('files', Path(storage_root)), ('exports', Path(export_root))]:
            if has_reparse_component(root):
                report['unsafe_paths'] += 1
                continue
            for directory, folders, filenames in os.walk(root, followlinks=False):
                safe_folders = []
                for folder in folders:
                    if has_reparse_component(Path(directory) / folder):
                        report['unsafe_paths'] += 1
                    else:
                        safe_folders.append(folder)
                folders[:] = safe_folders
                for name in filenames:
                    path = Path(directory) / name
                    if has_reparse_component(path):
                        report['unsafe_paths'] += 1
                        continue
                    key = path.relative_to(root).as_posix()
                    identity = (area, key)
                    seen.add(identity)
                    size = path.stat().st_size
                    with path.open('rb') as source:
                        digest = hashlib.file_digest(source, 'sha256').hexdigest()
                    existing = records.get(identity)
                    if existing:
                        report['registered'] += 1
                        if size != existing['size_bytes'] or digest != existing['sha256']:
                            report['tampered'] += 1
                            conn.execute("UPDATE file_objects SET state='quarantined' WHERE id=?", (existing['id'],))
                            audit(existing['workspace_id'], 'object_integrity_mismatch', '受管实物摘要不一致；保留原件并禁止读取')
                        continue
                    parts = key.split('/')
                    owner = (conn.execute('SELECT owner_user_id FROM workspaces WHERE id=?', (parts[1],)).fetchone()
                             if len(parts) == 3 and parts[0] == 'workspaces' else None)
                    if owner is None:
                        report['unowned_files'] += 1
                        report['unowned_bytes'] += size
                        continue
                    # 绕过普通额度判定只用于如实登记已经存在的孤儿，绝不减免超额账单。
                    conn.execute('''INSERT INTO file_objects
                        (id,workspace_id,storage_key,storage_area,layout_version,kind,state,size_bytes,sha256,created_by,created_at)
                        VALUES(?,?,?,?,2,'legacy_unclassified','quarantined',?,?,?,?)''',
                                 (uuid4().hex, parts[1], key, area, size, digest, owner['owner_user_id'], timestamp))
                    audit(parts[1], 'orphan_object_quarantined', '未登记实物已保留、隔离并计入总账；字节数=' + str(size))
                    report['quarantined_orphans'] += 1
                    report['orphan_bytes'] += size
        for identity, row in records.items():
            if identity not in seen and row['state'] != 'missing':
                conn.execute("UPDATE file_objects SET state='missing' WHERE id=?", (row['id'],))
                audit(row['workspace_id'], 'registered_object_missing', '受管实物缺失；保留账本记录并禁止读取')
                report['missing'] += 1
    return report
