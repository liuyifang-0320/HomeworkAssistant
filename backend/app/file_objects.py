"""受管对象账本；任何读取先验证 Workspace、引用、用途与完整性。"""
import hashlib
import re
from uuid import uuid4

from fastapi import HTTPException


def new_key(context, extension):
    return f'workspaces/{context.workspace_id}/{uuid4().hex}{extension}'


def register(conn, context, key, content, kind, timestamp, *, area='files'):
    return register_metadata(conn, context, key, len(content), hashlib.sha256(content).hexdigest(), kind, timestamp, area=area)


def register_metadata(conn, context, key, size, digest, kind, timestamp, *, area='files'):
    from .quotas import check_storage
    check_storage(conn, context.workspace_id, size, kind=kind)
    object_id = uuid4().hex
    conn.execute('''INSERT INTO file_objects
        (id,workspace_id,storage_area,storage_key,layout_version,kind,state,size_bytes,sha256,created_by,created_at)
        VALUES (?,?,?,?,2,?,'ready',?,?,?,?)''',
        (object_id, context.workspace_id, area, key, kind, size, digest, context.user_id, timestamp))
    return object_id


def authorized_object(conn, context, object_id, key, *, kind, area='files'):
    row = conn.execute('''SELECT * FROM file_objects WHERE id=? AND workspace_id=? AND storage_key=?
                          AND storage_area=? AND state='ready' ''',
                       (object_id, context.workspace_id, key, area)).fetchone()
    if row is None:
        raise HTTPException(404)
    if row['kind'] != kind:
        # 旧版本原始表与当前表可能共用一个不可变 .xls/.xlsx；迁移只登记一次真实对象。
        if not (kind == 'managed_excel' and row['kind'] == 'source_excel' and row['layout_version'] == 1):
            raise HTTPException(404)
    if row['layout_version'] == 2:
        if not key.startswith(f'workspaces/{context.workspace_id}/'):
            raise HTTPException(404)
    elif row['layout_version'] == 1:
        if not re.fullmatch(r'[a-f0-9]{32}\.(?:xlsx|xls|bin|zip)', key):
            raise HTTPException(404)
    else:
        raise HTTPException(404)
    return row


def read(conn, context, storage, object_id, key, *, kind):
    row = authorized_object(conn, context, object_id, key, kind=kind)
    try:
        content = storage.read(row['storage_key'])
    except (ValueError, FileNotFoundError):
        raise HTTPException(404) from None
    if len(content) != row['size_bytes'] or hashlib.sha256(content).hexdigest() != row['sha256']:
        raise HTTPException(404)
    return content


def usage(conn, context):
    totals = {'student_upload_bytes': 0, 'excel_bytes': 0, 'export_bytes': 0, 'other_bytes': 0}
    categories = {'submission': 'student_upload_bytes', 'source_excel': 'excel_bytes',
                  'managed_excel': 'excel_bytes', 'project_export': 'export_bytes'}
    for row in conn.execute('SELECT kind,SUM(size_bytes) AS size FROM file_objects WHERE workspace_id=? GROUP BY kind',
                            (context.workspace_id,)):
        totals[categories.get(row['kind'], 'other_bytes')] += row['size']
    return {**totals, 'total_bytes': sum(totals.values())}
