"""导出任务归属与执行重查底座；当前仍在请求内同步执行，没有后台 worker。"""
import json
from uuid import uuid4

from fastapi import HTTPException

from .tenancy import validate_context


def create_task(conn, context, project_id, payload, timestamp):
    validate_context(conn, context)
    if conn.execute('SELECT 1 FROM projects WHERE id=? AND workspace_id=? AND status!=?',
                    (project_id, context.workspace_id, 'draft')).fetchone() is None:
        raise HTTPException(404)
    task_id = uuid4().hex
    conn.execute('''INSERT INTO workspace_tasks
        (id,workspace_id,user_id,project_id,kind,status,payload_json,created_at,updated_at)
        VALUES (?,?,?,?,'project_export','queued',?,?,?)''',
        (task_id, context.workspace_id, context.user_id, project_id,
         json.dumps(payload, ensure_ascii=False, sort_keys=True), timestamp, timestamp))
    return task_id


def get_task(conn, context, task_id):
    validate_context(conn, context)
    row = conn.execute('''SELECT t.* FROM workspace_tasks t
        JOIN projects p ON p.id=t.project_id AND p.workspace_id=t.workspace_id
        WHERE t.id=? AND t.workspace_id=? AND t.user_id=? AND p.status!='draft' ''',
        (task_id, context.workspace_id, context.user_id)).fetchone()
    if row is None:
        raise HTTPException(404)
    return row


def run_task(conn, context, task_id, timestamp):
    task = get_task(conn, context, task_id)
    if task['status'] != 'queued':
        raise HTTPException(409, '导出任务状态已改变')
    conn.execute("UPDATE workspace_tasks SET status='running',updated_at=? WHERE id=? AND workspace_id=? AND user_id=?",
                 (timestamp, task_id, context.workspace_id, context.user_id))
    return get_task(conn, context, task_id)


def finish_task(conn, context, task_id, status, timestamp):
    if status not in {'ready', 'failed', 'cancelled'}:
        raise ValueError('无效任务终态')
    task = get_task(conn, context, task_id)
    if task['status'] != 'running':
        raise HTTPException(409, '导出任务状态已改变')
    conn.execute('UPDATE workspace_tasks SET status=?,updated_at=? WHERE id=? AND workspace_id=? AND user_id=?',
                 (status, timestamp, task_id, context.workspace_id, context.user_id))
