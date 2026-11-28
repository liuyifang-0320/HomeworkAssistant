"""Stage05C 的服务端可信身份；仅由部署配置、受控迁移或本地测试构造。"""
from dataclasses import dataclass
from typing import Callable

from fastapi import HTTPException


@dataclass(frozen=True)
class TenantContext:
    user_id: str
    workspace_id: str
    session_id: str | None = None
    auth_epoch: int | None = None
    auth_clock: Callable | None = None
    idle_seconds: float | None = None


def validate_context(conn, context: TenantContext, *, status_code=401):
    row = conn.execute('''SELECT 1 FROM workspaces w JOIN users u ON u.id=w.owner_user_id
                          WHERE w.id=? AND w.owner_user_id=? AND w.status='active' AND u.status='active' ''',
                       (context.workspace_id, context.user_id)).fetchone()
    if row is None:
        raise HTTPException(status_code, '管理员凭证无效')
    if context.session_id is not None:
        session = conn.execute('''SELECT s.revoked_at,s.auth_epoch,s.last_seen_at,s.absolute_expires_at,
                                 a.auth_epoch AS current_epoch,a.status FROM auth_sessions s
                                 JOIN auth_accounts a ON a.user_id=s.user_id
                                 WHERE s.id=? AND s.user_id=?''', (context.session_id, context.user_id)).fetchone()
        timestamp = context.auth_clock()
        if (session is None or session['revoked_at'] is not None or session['status'] != 'active' or
                session['auth_epoch'] != context.auth_epoch or session['current_epoch'] != context.auth_epoch or
                timestamp >= session['absolute_expires_at'] or timestamp >= session['last_seen_at'] + context.idle_seconds):
            raise HTTPException(status_code, '登录已失效，请重新登录')
    return context


def public_context(conn, token):
    row = conn.execute('''SELECT p.* FROM projects p
                          JOIN workspaces w ON w.id=p.workspace_id AND w.status='active'
                          JOIN users u ON u.id=w.owner_user_id AND u.status='active'
                          JOIN course_tables c ON c.id=p.course_table_id AND c.workspace_id=p.workspace_id
                          WHERE p.public_token=? AND p.status!='draft' ''', (token,)).fetchone()
    if row is None:
        raise HTTPException(404)
    owner = conn.execute('SELECT owner_user_id FROM workspaces WHERE id=?', (row['workspace_id'],)).fetchone()
    return row, TenantContext(owner['owner_user_id'], row['workspace_id'])
