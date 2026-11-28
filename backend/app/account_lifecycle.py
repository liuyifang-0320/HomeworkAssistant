"""本地账号权益工作流。注销为可审计冻结；具体保留/清理期限待 Leader 批准。"""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import Field

from .auth import StrictInput, fail
from .tenancy import TenantContext, validate_context
from .storage import has_reparse_component
from . import file_objects

POLICY = {'version': 'stage05e-local-draft-v1', 'public_policy_approved': False,
          'closure_mode': 'freeze_and_retain', 'automatic_deletion': False,
          'retention_days': None, 'backup_retention_days': None,
          'message': '注销确认后立即冻结访问，数据与备份保留；实际清理期限待 Leader 批准。'}


class BoundedOutput:
    def __init__(self, stream, maximum):
        self.stream, self.maximum = stream, maximum

    def write(self, content):
        if self.stream.tell() + len(content) > self.maximum:
            raise OSError('account_export_temporary_budget_exceeded')
        return self.stream.write(content)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def stamp():
    return datetime.now(timezone.utc).isoformat()


def public_identity(conn, user_id):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(auth_accounts)')}
    names = ['email_display', 'status', 'created_at', 'verified_at']
    if 'username_display' in columns:
        names += ['username_display', 'identity_method']
    return dict(conn.execute('SELECT ' + ','.join(names) + ' FROM auth_accounts WHERE user_id=?', (user_id,)).fetchone())


def audit(conn, workspace_id, actor, action, reason):
    if (not isinstance(actor, str) or not 1 <= len(actor) <= 128 or
            not isinstance(reason, str) or not 1 <= len(reason) <= 240 or
            any(ord(c) < 32 for c in actor + reason)):
        raise ValueError('审计操作人或理由无效')
    conn.execute('INSERT INTO operations_audit(id,workspace_id,actor,action,reason,created_at) VALUES(?,?,?,?,?,?)',
                 (uuid4().hex, workspace_id, actor, action, reason, stamp()))


def _freeze(conn, workspace_id, status, actor, reason, now):
    row = conn.execute('SELECT owner_user_id,status FROM workspaces WHERE id=?', (workspace_id,)).fetchone()
    if row is None:
        raise ValueError('Workspace 不存在')
    if status not in {'suspended', 'deletion_pending'} or row['status'] not in {'active', 'suspended', 'deletion_pending'}:
        raise ValueError('状态不可冻结')
    # 暂停不能覆盖已确认注销状态，避免普通恢复重新开放已注销链接。
    if row['status'] == 'deletion_pending' and status != 'deletion_pending':
        raise ValueError('注销冻结不可改为普通暂停')
    uid = row['owner_user_id']
    conn.execute('UPDATE users SET status=?,updated_at=? WHERE id=?', (status, stamp(), uid))
    conn.execute('UPDATE workspaces SET status=?,updated_at=? WHERE id=?', (status, stamp(), workspace_id))
    conn.execute('UPDATE auth_accounts SET auth_epoch=auth_epoch+1,updated_at=? WHERE user_id=?', (now, uid))
    conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL', (now, uid))
    conn.execute("UPDATE workspace_tasks SET status='cancelled',updated_at=? WHERE workspace_id=? AND status IN ('queued','running')", (stamp(), workspace_id))
    conn.execute("UPDATE account_exports SET status='cancelled',updated_at=?,error_code='workspace_frozen' WHERE workspace_id=? AND status IN ('queued','running')", (stamp(), workspace_id))
    for table in ('email_verification_tokens', 'password_reset_tokens'):
        conn.execute(f'UPDATE {table} SET revoked_at=? WHERE account_id IN (SELECT id FROM auth_accounts WHERE user_id=?) AND used_at IS NULL AND revoked_at IS NULL', (now, uid))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_recovery_codes'").fetchone():
        conn.execute('UPDATE auth_recovery_codes SET revoked_at=? WHERE account_id IN (SELECT id FROM auth_accounts WHERE user_id=?) AND used_at IS NULL AND revoked_at IS NULL', (now, uid))
    conn.execute("UPDATE auth_mail_delivery SET status='superseded',lease_until=NULL,updated_at=? WHERE task_id IN (SELECT t.id FROM auth_mail_tasks t JOIN auth_accounts a ON a.id=t.account_id WHERE a.user_id=?) AND status!='sent'", (now, uid))
    audit(conn, workspace_id, actor, 'account_' + status, reason)


def set_workspace_status(db, workspace_id, status, *, actor, reason, clock=None):
    """无 HTTP 路由。由本地可信运维入口调用，不授予跨租户读取或下载能力。"""
    import time
    now = (clock or time.time)()
    now = now.timestamp() if isinstance(now, datetime) else float(now)
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if status == 'active':
            row = conn.execute('SELECT owner_user_id,status FROM workspaces WHERE id=?', (workspace_id,)).fetchone()
            if row is None or row['status'] != 'suspended':
                raise ValueError('只可恢复普通暂停；注销需后续获批人工流程')
            conn.execute("UPDATE users SET status='active',updated_at=? WHERE id=?", (stamp(), row['owner_user_id']))
            conn.execute("UPDATE workspaces SET status='active',updated_at=? WHERE id=?", (stamp(), workspace_id))
            audit(conn, workspace_id, actor, 'account_resumed', reason)
        else:
            _freeze(conn, workspace_id, status, actor, reason, now)
    return {'workspace_id': workspace_id, 'status': status}


class ClosureConfirm(StrictInput):
    request_id: str = Field(min_length=1, max_length=128)
    password: str = Field(max_length=512)
    confirmation: str = Field(max_length=32)


class AccountLifecycle:
    def __init__(self, service, *, storage_getter, export_root, settings=None):
        settings = settings or {}
        if set(settings) - {'account_export_max_bytes', 'account_export_expiry_seconds'}:
            raise ValueError('未知生命周期配置；账号清理/备份保留政策尚未批准')
        self.export_cap = settings.get('account_export_max_bytes', 128 * 1024 * 1024)
        self.export_expiry = settings.get('account_export_expiry_seconds', 3600)
        if any(not isinstance(v, int) or isinstance(v, bool) or v <= 0 for v in (self.export_cap, self.export_expiry)):
            raise ValueError('本地导出临时预算及有效期须为正整数')
        self.auth, self.db = service, service.db
        self.storage_getter, self.export_root = storage_getter, Path(export_root)
        self.capacity_floor, self.capacity_guard = 256 * 1024 * 1024, lambda: None

    def path(self, workspace_id, name):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', workspace_id) or not re.fullmatch(r'[a-f0-9]{32}\.zip', name):
            raise ValueError('账号导出路径无效')
        target = self.export_root / 'workspaces' / workspace_id / name
        if has_reparse_component(target) or not target.resolve().is_relative_to(self.export_root.resolve()):
            raise ValueError('账号导出路径包含链接或越界')
        return target

    def status(self, conn, context, export_id):
        validate_context(conn, context)
        row = conn.execute('SELECT * FROM account_exports WHERE id=? AND workspace_id=? AND user_id=?', (export_id, context.workspace_id, context.user_id)).fetchone()
        if row is None:
            raise HTTPException(404)
        return row

    def public_job(self, row):
        status = 'expired' if row['status'] == 'ready' and self.auth.now() >= row['expires_at'] else row['status']
        result = {'id': row['id'], 'status': status, 'created_at': row['created_at'],
                  'filename': '我的收作业助手数据.zip', 'size_bytes': row['size_bytes'], 'sha256': row['sha256'], 'expires_at': row['expires_at']}
        if status == 'ready':
            result['download_url'] = '/api/account/exports/' + row['id'] + '/download'
        if row['error_code']:
            result['error_code'] = row['error_code']
        return result

    def run_export(self, export_id, context):
        """独立 worker 入口：短事务抓快照；ZIP 无写锁；发布事务重查账户/会话与配额。"""
        temporary = destination = None
        owns_temporary = owns_destination = False
        try:
            self.capacity_guard()
            with self.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                job = self.status(conn, context, export_id)
                if job['status'] != 'queued':
                    return
                conn.execute("UPDATE account_exports SET status='running',updated_at=? WHERE id=?", (stamp(), export_id))
                data = {'format_version': 1, 'workspace_id': context.workspace_id, 'policy': POLICY,
                        'account': public_identity(conn, context.user_id)}
                for table in ('course_tables', 'students', 'projects', 'project_roster_snapshot', 'submissions', 'drafts', 'project_exports', 'file_objects', 'operations_audit'):
                    data[table] = [dict(r) for r in conn.execute(f'SELECT * FROM {table} WHERE workspace_id=?', (context.workspace_id,))]
                objects = [r for r in data['file_objects'] if r['kind'] != 'account_export']
            destination = self.path(context.workspace_id, export_id + '.zip')
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_suffix('.partial')
            if has_reparse_component(temporary):
                raise ValueError('导出暂存路径无效')
            from . import quotas
            quotas.check_physical([self.export_root], min(self.export_cap, sum(o['size_bytes'] for o in objects) + 1024 * 1024), self.capacity_floor)
            with temporary.open('xb') as stream:
                owns_temporary = True
                output = BoundedOutput(stream, self.export_cap)
                with ZipFile(output, 'w', compression=ZIP_DEFLATED) as archive:
                    self._write_archive(archive, output, data, objects, context)
            size = temporary.stat().st_size
            if size > self.export_cap:
                raise ValueError('自有数据导出超过本地临时预算')
            with temporary.open('rb') as source:
                sha = hashlib.file_digest(source, 'sha256').hexdigest()
            with self.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                job = self.status(conn, context, export_id)
                if job['status'] != 'running':
                    return
                if self.auth.now() >= job['expires_at']:
                    conn.execute("UPDATE account_exports SET status='expired',updated_at=? WHERE id=?", (stamp(), export_id))
                    return
                allocated = conn.execute("SELECT COALESCE(SUM(size_bytes),0) FROM file_objects WHERE kind='account_export'").fetchone()[0]
                if allocated + size > self.export_cap:
                    raise ValueError('全局自有数据临时预算已满')
                quotas.check_physical([self.export_root], 0, self.capacity_floor)
                quotas.ensure_policy(conn, context)
                object_id = file_objects.register_metadata(conn, context, 'workspaces/' + context.workspace_id + '/' + export_id + '.zip', size, sha, 'account_export', stamp(), area='exports')
                # 保留 O_EXCL；如发布后事务失败，finally 回收本次创建且未登记实物。
                import os
                os.link(temporary, destination)
                owns_destination = True
                conn.execute("UPDATE account_exports SET status='ready',file_object_id=?,storage_name=?,sha256=?,size_bytes=?,updated_at=? WHERE id=?", (object_id, 'workspaces/' + context.workspace_id + '/' + export_id + '.zip', sha, size, stamp(), export_id))
                audit(conn, context.workspace_id, context.user_id, 'account_export_ready', '本人异步导出完成')
            owns_destination = False
        except Exception:
            with self.db.connect() as conn:
                conn.execute("UPDATE account_exports SET status='failed',updated_at=?,error_code='export_failed' WHERE id=? AND workspace_id=? AND user_id=? AND status IN ('queued','running')", (stamp(), export_id, context.workspace_id, context.user_id))
        finally:
            if owns_temporary:
                temporary.unlink(missing_ok=True)
            if owns_destination:
                destination.unlink(missing_ok=True)

    def _write_archive(self, archive, output, data, objects, context):
        # 保守按未压缩源大小加固定元数据预算预检，实际输出仍有写入上限。
        if sum(obj['size_bytes'] for obj in objects if obj['state'] == 'ready') > self.export_cap:
            raise ValueError('自有数据导出超过本地受控临时预算，需人工处理')
        metadata = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode()
        manifest = {'我的数据.json': {'size': len(metadata), 'sha256': hashlib.sha256(metadata).hexdigest()}}
        archive.writestr('我的数据.json', metadata)
        for obj in objects:
            if obj['state'] != 'ready':
                continue
            if obj['storage_area'] == 'files':
                content = self.storage_getter().read(obj['storage_key'])
            else:
                key = obj['storage_key']
                if obj['layout_version'] == 2:
                    prefix = 'workspaces/' + context.workspace_id + '/'
                    if not key.startswith(prefix):
                        raise ValueError('导出对象归属错误')
                    path = self.path(context.workspace_id, key[len(prefix):])
                else:
                    if not re.fullmatch(r'[a-f0-9]{32}\.zip', key):
                        raise ValueError('历史对象路径无效')
                    path = self.export_root / key
                    if has_reparse_component(path):
                        raise ValueError('历史对象路径包含链接')
                content = path.read_bytes()
            if len(content) != obj['size_bytes'] or hashlib.sha256(content).hexdigest() != obj['sha256']:
                raise ValueError('对象完整性不匹配')
            member = 'files/' + obj['id'] + Path(obj['storage_key']).suffix
            archive.writestr(member, content)
            manifest[member] = {'size': len(content), 'sha256': hashlib.sha256(content).hexdigest()}
            if output.tell() > self.export_cap:
                raise ValueError('自有数据导出超过本地临时预算')
        archive.writestr('MANIFEST.json', json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode())

    def recover_exports(self, *, run_queued=True):
        """重启无法重放内存快照，旧 running 标记失败；仅 queued 由可信身份重新执行。"""
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            interrupted = conn.execute("SELECT id,workspace_id FROM account_exports WHERE status='running'").fetchall()
            conn.execute("UPDATE account_exports SET status='failed',error_code='worker_interrupted',updated_at=? WHERE status='running'", (stamp(),))
            queued = conn.execute("SELECT id,user_id,workspace_id FROM account_exports WHERE status='queued'").fetchall()
        for row in interrupted:
            path = self.path(row['workspace_id'], row['id'] + '.zip')
            with self.db.connect() as conn:
                referenced = conn.execute("SELECT 1 FROM file_objects WHERE storage_area='exports' AND storage_key=?", ('workspaces/' + row['workspace_id'] + '/' + row['id'] + '.zip',)).fetchone()
            if not referenced:
                path.unlink(missing_ok=True)
            partial = path.with_suffix('.partial')
            if not has_reparse_component(partial):
                partial.unlink(missing_ok=True)
        if run_queued:
            for row in queued:
                self.run_export(row['id'], TenantContext(row['user_id'], row['workspace_id']))
        return {'queued_processed': len(queued) if run_queued else 0}

    def cleanup_expired_exports(self):
        """仅清理可重建的短期权益 ZIP，不删业务、账号或备份；期限为本地评审参数。"""
        removed = 0
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute("SELECT * FROM account_exports WHERE (expires_at<=? AND status='ready') OR (status='expired' AND file_object_id IS NOT NULL)", (self.auth.now(),)).fetchall()
            for row in rows:
                conn.execute("UPDATE account_exports SET status='expired',updated_at=? WHERE id=?", (stamp(), row['id']))
        for row in rows:
            try:
                self.path(row['workspace_id'], row['id'] + '.zip').unlink(missing_ok=True)
            except OSError:
                continue  # 保留账本与引用，下次重试；临时空间不会被虚报为释放。
            with self.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('UPDATE account_exports SET file_object_id=NULL WHERE id=?', (row['id'],))
                conn.execute('DELETE FROM file_objects WHERE id=? AND workspace_id=? AND kind=?', (row['file_object_id'], row['workspace_id'], 'account_export'))
                removed += 1
        return {'expired': removed}


def install_operations(app, service, *, storage_getter, export_root, settings=None):
    lifecycle = AccountLifecycle(service, storage_getter=storage_getter, export_root=export_root, settings=settings)
    lifecycle.capacity_floor = getattr(app.state, 'capacity_floor_bytes', 256 * 1024 * 1024)
    def capacity_guard():
        report = getattr(app.state, 'capacity_reconciliation', {})
        if report.get('unowned_files') or report.get('unsafe_paths'):
            raise HTTPException(503, '存储实物对账需要人工核验，已暂停新增文件')
    lifecycle.capacity_guard = capacity_guard
    app.state.lifecycle = lifecycle
    router = APIRouter(prefix='/api/account')

    @router.get('/summary')
    def summary(request: Request, response: Response):
        context = service.context(request)
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            validate_context(conn, context)
            from . import quotas
            quotas.ensure_policy(conn, context, getattr(app.state, 'quota_defaults', None))
            row = conn.execute('SELECT email_display FROM auth_accounts WHERE user_id=?', (context.user_id,)).fetchone()
            result = {'email': row['email_display'], 'workspace_id': context.workspace_id, 'status': 'active',
                      'usage': quotas.usage(conn, context), 'retention_policy': {**POLICY, 'export_temporary_cap_bytes': lifecycle.export_cap, 'export_expiry_seconds': lifecycle.export_expiry, 'export_parameters_are_local_review_only': True}}
            if getattr(service, 'auth_method', 'email') == 'username':
                identity = public_identity(conn, context.user_id)
                result.update(username=identity['username_display'], identity_method='username')
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.post('/exports', status_code=202)
    def create_export(request: Request, background: BackgroundTasks, response: Response):
        context = service.context(request)
        service.limit(request, 'account-export', context.user_id)
        lifecycle.capacity_guard()
        lifecycle.cleanup_expired_exports()
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            validate_context(conn, context)
            # 一个账号只允许一个正在进行的导出；另设每 60 秒 3 次的持久任务节流。
            active = conn.execute("SELECT * FROM account_exports WHERE status IN ('queued','running')").fetchone()
            if active and active['workspace_id'] == context.workspace_id and active['user_id'] == context.user_id:
                return lifecycle.public_job(active)
            recent = conn.execute('SELECT COUNT(*) FROM account_exports WHERE workspace_id=? AND created_at>?', (context.workspace_id, datetime.fromtimestamp(service.now() - 60, timezone.utc).isoformat())).fetchone()[0]
            if active or recent >= 3:
                fail(429, 'rate_limited', '导出正在进行或操作频繁，请稍后重试')
            from . import quotas
            quotas.ensure_policy(conn, context, getattr(app.state, 'quota_defaults', None))
            export_id, now = uuid4().hex, stamp()
            conn.execute("INSERT INTO account_exports(id,workspace_id,user_id,status,created_at,updated_at,expires_at) VALUES(?,?,?,'queued',?,?,?)", (export_id, context.workspace_id, context.user_id, now, now, service.now() + lifecycle.export_expiry))
            audit(conn, context.workspace_id, context.user_id, 'account_export_requested', '本人申请导出自己的数据')
            result = lifecycle.public_job(lifecycle.status(conn, context, export_id))
        background.add_task(lifecycle.run_export, export_id, context)
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.get('/exports/{export_id}')
    def export_status(export_id: str, request: Request, response: Response):
        context = service.context(request)
        with service.db.connect() as conn:
            result = lifecycle.public_job(lifecycle.status(conn, context, export_id))
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.get('/exports/{export_id}/download')
    def download(export_id: str, request: Request):
        context = service.context(request)
        with service.db.connect() as conn:
            row = lifecycle.status(conn, context, export_id)
            if row['status'] != 'ready':
                raise HTTPException(404)
            if service.now() >= row['expires_at']:
                raise HTTPException(404)
            obj = file_objects.authorized_object(conn, context, row['file_object_id'], row['storage_name'], kind='account_export', area='exports')
            try:
                path = lifecycle.path(context.workspace_id, export_id + '.zip')
                size = path.stat().st_size
                with path.open('rb') as source:
                    actual_sha = hashlib.file_digest(source, 'sha256').hexdigest()
            except (ValueError, OSError):
                raise HTTPException(404) from None
            if size != obj['size_bytes'] or actual_sha != obj['sha256']:
                raise HTTPException(404)
            # 读文件可能耗时；实际开始响应前再次开新事务检查即时冻结和撤销。
        with service.db.connect() as conn:
            validate_context(conn, context)
            final = lifecycle.status(conn, context, export_id)
            if final['status'] != 'ready' or service.now() >= final['expires_at'] or final['file_object_id'] != row['file_object_id']:
                raise HTTPException(404)
            file_objects.authorized_object(conn, context, final['file_object_id'], final['storage_name'], kind='account_export', area='exports')
        return FileResponse(path, media_type='application/zip', filename='account-data.zip', headers={'Cache-Control': 'no-store'})

    @router.post('/closure/request', status_code=202)
    def closure_request(request: Request, response: Response):
        context = service.context(request)
        service.limit(request, 'closure-request', context.user_id)
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            validate_context(conn, context)
            conn.execute("UPDATE account_closures SET status='cancelled' WHERE user_id=? AND status='requested'", (context.user_id,))
            request_id, now = uuid4().hex, service.now()
            conn.execute("INSERT INTO account_closures(id,workspace_id,user_id,status,policy_version,created_at,expires_at) VALUES(?,?,?,'requested',?,?,?)", (request_id, context.workspace_id, context.user_id, POLICY['version'], now, now + 600))
            audit(conn, context.workspace_id, context.user_id, 'closure_requested', '本人申请注销，等待再次密码确认')
        response.headers['Cache-Control'] = 'no-store'
        return {'request_id': request_id, 'confirmation': '注销并冻结', 'retention_policy': POLICY}

    @router.post('/closure/confirm', status_code=202)
    def closure_confirm(value: ClosureConfirm, request: Request):
        context = service.context(request)
        service.limit(request, 'closure', context.user_id)
        with service.db.connect() as conn:
            account = conn.execute('SELECT id,password_hash FROM auth_accounts WHERE user_id=?', (context.user_id,)).fetchone()
        if value.confirmation != '注销并冻结' or not service.passwords.verify(account['password_hash'], value.password):
            fail(401, 'invalid_credentials', '密码或确认文字不正确')
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            validate_context(conn, context)
            current = conn.execute('SELECT password_hash FROM auth_accounts WHERE id=?', (account['id'],)).fetchone()
            if current['password_hash'] != account['password_hash']:
                fail(401, 'invalid_credentials', '密码已变更，请重试')
            now = service.now()
            row = conn.execute("SELECT id FROM account_closures WHERE id=? AND user_id=? AND workspace_id=? AND status='requested' AND expires_at>?", (value.request_id, context.user_id, context.workspace_id, now)).fetchone()
            if row is None:
                fail(400, 'closure_request_expired', '注销申请无效或已过期，请重新申请')
            conn.execute("UPDATE account_closures SET status='confirmed',confirmed_at=? WHERE id=?", (now, row['id']))
            _freeze(conn, context.workspace_id, 'deletion_pending', context.user_id, '本人密码再次确认注销；保留期限待批准', now)
        response = Response(status_code=202, media_type='application/json', content=json.dumps({'status': 'deletion_pending', 'retention_policy': POLICY}, ensure_ascii=False), headers={'Cache-Control': 'no-store'})
        service.clear_cookies(response)
        return response

    app.include_router(router)
    return lifecycle
