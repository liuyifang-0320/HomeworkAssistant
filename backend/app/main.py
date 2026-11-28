import json
import logging
import os
import re
import secrets
import hashlib
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, UploadFile, Response, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException

from .db import Database, LEGACY_USER_ID, LEGACY_WORKSPACE_ID
from .tenancy import TenantContext, validate_context, public_context
from . import file_objects, workspace_tasks, quotas
from .importer import parse_workbook, preview_workbook, append_assignment, mark_submission
from .schemas import TableInput, DraftInput, ProjectInput, StatusInput, ExportInput, ImportSelection
from . import exporter
from .storage import FileStorage, FileSystemStorage, has_reparse_component
from .submission import (MAX_FILE_SIZE, parse_fields, check_request_id,
                         original_name_and_extension, normalized_filename,
                         request_fingerprint, receipt_result)
from .runtime import (DEFAULT_PROJECT_UPLOAD_LIMIT_BYTES, SECURITY_HEADERS,
                      public_origin, positive_setting, PublicRateLimiter,
                      RuntimeMiddleware, FrontendRoute,
                      DEFAULT_PUBLIC_GET_RATE_LIMIT, DEFAULT_PUBLIC_POST_RATE_LIMIT,
                      trusted_proxy_networks, client_ip, storage_write_probe,
                      database_readable, frontend_present)


def create_app(data_dir: Path | None = None, admin_token: str | None = None,
               storage: FileStorage | None = None, *, frontend_dist: Path | None = None,
               public_base_url: str | None = None, public_rate_limit: int | None = None,
               public_rate_window_seconds: int | None = None,
               project_upload_limit_bytes: int | None = None,
               public_get_rate_limit: int | None = None,
               public_post_rate_limit: int | None = None,
               trusted_proxy_cidrs: str | None = None, app_env: str | None = None,
               admin_credentials: dict[str, TenantContext] | None = None,
               auth_enabled: bool = False, registration_enabled: bool = False,
               auth_method: str = 'username',
               auth_origin: str | None = None, auth_cookie_secure: bool = True,
               mail_sink=None, auth_clock=None, auth_settings=None,
               operations_enabled: bool | None = None, quota_settings: dict | None = None,
               operations_settings: dict | None = None, capacity_settings: dict | None = None,
               operations_request_limits: dict | None = None,
               preproduction_profile: dict | None = None) -> FastAPI:
    root = Path(data_dir or os.getenv('APP_DATA_DIR', 'runtime')).resolve()
    token = admin_token if admin_token is not None else os.getenv('ADMIN_TOKEN', '')
    credential_contexts = dict(admin_credentials or {})
    if auth_method not in {'username', 'email'}:
        raise ValueError('认证方式必须为 username 或可选 email')
    if auth_enabled and auth_method == 'username':
        if operations_enabled is False:
            raise ValueError('用户名账号必须保留 Workspace 运营隔离与基础配额')
        operations_enabled = True
    else:
        operations_enabled = bool(operations_enabled)
    preproduction = None
    if (app_env if app_env is not None else os.getenv('APP_ENV', 'development')) == 'preproduction':
        from .preproduction import validate_profile
        if (not auth_enabled or not operations_enabled or registration_enabled or not auth_cookie_secure
                or admin_credentials or storage is not None):
            raise RuntimeError('Stage05F 预生产必须启用会话与运营隔离、Secure Cookie，关闭注册且禁止附加旧凭证或外置 storage')
        preproduction = validate_profile(preproduction_profile, data_root=data_dir or root,
                                         origin=auth_origin, storage_root=os.getenv('APP_STORAGE_DIR'))
        if public_origin(public_base_url if public_base_url is not None else os.getenv('PUBLIC_BASE_URL')) != auth_origin:
            raise RuntimeError('Stage05F PUBLIC_BASE_URL 必须匹配固定 HTTPS Origin')
        if trusted_proxy_cidrs or os.getenv('TRUSTED_PROXY_CIDRS'):
            raise RuntimeError('Stage05F 直接 TLS 入口不接受代理头；可信代理链须另行验收')
    elif preproduction_profile is not None:
        raise RuntimeError('Stage05F profile 仅允许显式 preproduction 环境')
    if operations_enabled and not auth_enabled:
        raise ValueError('运营能力必须使用管理员安全会话认证')
    quota_defaults = quotas.settings(quota_settings)
    capacity = {'free_floor_bytes': 256 * 1024 * 1024, **(capacity_settings or {})}
    if (set(capacity) != {'free_floor_bytes'} or not isinstance(capacity['free_floor_bytes'], int) or
            isinstance(capacity['free_floor_bytes'], bool) or not 0 <= capacity['free_floor_bytes'] <= 2**53 - 1):
        raise ValueError('物理存储安全余量设置无效')
    db = Database(root / 'app.sqlite3', auth_enabled=auth_enabled, operations_enabled=operations_enabled,
                  auth_method=auth_method if auth_enabled else 'email')
    configured_dist = frontend_dist if frontend_dist is not None else os.getenv('APP_FRONTEND_DIST')
    dist = Path(configured_dist or Path(__file__).resolve().parents[2] / 'frontend' / 'dist').resolve()

    @asynccontextmanager
    async def lifespan(app):
        from .preproduction import worker_lock, validate_profile
        if preproduction is not None:
            validate_profile(preproduction, data_root=root, origin=auth_origin, storage_root=os.getenv('APP_STORAGE_DIR'))
        with worker_lock(preproduction):
            if not auth_enabled and len(token) < 32:
                raise RuntimeError('请设置至少 32 个字符的 ADMIN_TOKEN')
            environment = app_env if app_env is not None else os.getenv('APP_ENV', 'development')
            if environment not in {'development', 'production', 'preproduction'}:
                raise RuntimeError('APP_ENV 配置无效：请使用 development、production 或受控 preproduction')
            if environment == 'preproduction' and preproduction is None:
                raise RuntimeError('Stage05F 必须提供显式合成预生产 profile')
            if auth_enabled and environment == 'production':
                raise RuntimeError('Stage05D 认证仅允许本地 development，禁止生产启用')
            if admin_credentials and environment != 'development':
                raise RuntimeError('附加管理员凭证映射仅允许本地 development 隔离测试')
            app.state.public_base_url = public_origin(public_base_url if public_base_url is not None else os.getenv('PUBLIC_BASE_URL'))
            if environment == 'production' and (not app.state.public_base_url or not app.state.public_base_url.startswith('https://')):
                raise RuntimeError('正式环境 PUBLIC_BASE_URL 必须为有效的 https:// 公共地址')
            app.state.project_upload_limit_bytes = positive_setting('PROJECT_UPLOAD_LIMIT_BYTES', project_upload_limit_bytes, DEFAULT_PROJECT_UPLOAD_LIMIT_BYTES)
            window = positive_setting('PUBLIC_RATE_WINDOW_SECONDS', public_rate_window_seconds, 60)
            app.state.trusted_proxy_networks = trusted_proxy_networks(
                trusted_proxy_cidrs if trusted_proxy_cidrs is not None else os.getenv('TRUSTED_PROXY_CIDRS'))
            app.state.legacy_public_rate_limit = public_rate_limit is not None or 'PUBLIC_RATE_LIMIT' in os.environ
            app.state.public_get_rate_limiter = PublicRateLimiter(
                positive_setting('PUBLIC_GET_RATE_LIMIT', public_get_rate_limit, DEFAULT_PUBLIC_GET_RATE_LIMIT), window)
            app.state.public_post_rate_limiter = PublicRateLimiter(
                positive_setting('PUBLIC_POST_RATE_LIMIT', public_post_rate_limit, DEFAULT_PUBLIC_POST_RATE_LIMIT), window)
            app.state.public_rate_limiter = (PublicRateLimiter(positive_setting('PUBLIC_RATE_LIMIT', public_rate_limit, 60), window)
                                             if app.state.legacy_public_rate_limit else app.state.public_get_rate_limiter)
            if (configured_dist is not None or environment == 'production') and not frontend_present(dist):
                raise RuntimeError('APP_FRONTEND_DIST 配置无效：目录中找不到有效的 index.html，请先构建前端或检查目录设置')
            db.initialize()
            app.state.storage = storage or FileSystemStorage(Path(os.getenv('APP_STORAGE_DIR', str(root / 'files'))))
            app.state.storage_root = Path(getattr(app.state.storage, 'root', root / 'files'))
            try:
                storage_write_probe(app.state.storage_root)
                storage_write_probe(root / 'exports')
            except OSError:
                raise RuntimeError('数据文件目录无法写入，请检查 storage 和 exports 的目录权限后重启') from None
            app.state.storage_startup_checked = True
            migrate_table_schema()
            migrate_submission_sizes()
            if operations_enabled:
                # 先回收已登记权益任务的可信暂存，再核实物，避免把可重建临时文件重复算作孤儿。
                app.state.lifecycle.cleanup_expired_exports()
                app.state.lifecycle.recover_exports(run_queued=False)
                app.state.capacity_reconciliation = quotas.reconcile_storage(db, app.state.storage_root, root / 'exports')
                if not (app.state.capacity_reconciliation['unowned_files'] or app.state.capacity_reconciliation['unsafe_paths']):
                    app.state.lifecycle.recover_exports()
                if auth_method == 'email':
                    app.state.auth.mail_delivery.recover()
            yield
    app = FastAPI(title='HomeworkAssistant', version='1.0.0', lifespan=lifespan)
    app.state.db = db
    app.state.operations_enabled = bool(operations_enabled)
    app.state.quota_defaults = quota_defaults
    app.state.capacity_floor_bytes = capacity['free_floor_bytes']
    if operations_enabled:
        from .operation_limits import OperationsCapacityMiddleware
        limits = {'max_requests': 16, 'max_heavy_requests': 4, 'max_import_requests': 1, 'max_export_requests': 1,
                  **(operations_request_limits or {})}
        if set(limits) != {'max_requests', 'max_heavy_requests', 'max_import_requests', 'max_export_requests'}:
            raise ValueError('未知运营并发参数')
        app.add_middleware(OperationsCapacityMiddleware, **limits)
    app.add_middleware(RuntimeMiddleware, state=app.state)
    if preproduction is not None:
        from .preproduction import PreproductionBoundaryMiddleware
        app.add_middleware(PreproductionBoundaryMiddleware, profile=preproduction)
    bearer = HTTPBearer(auto_error=False)

    def require_admin(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        if auth_enabled:
            context = app.state.auth.context(request)
            if operations_enabled and request.method not in {'GET', 'HEAD', 'OPTIONS'} and not getattr(request.state, 'workspace_rate_checked', False):
                enforce_workspace_rate(context, 'admin')
                request.state.workspace_rate_checked = True
            return context
        context = None
        configured = {**credential_contexts, token: TenantContext(LEGACY_USER_ID, LEGACY_WORKSPACE_ID)}
        if credentials is not None:
            for configured_token, candidate in configured.items():
                if len(configured_token) >= 32 and secrets.compare_digest(credentials.credentials.encode(), configured_token.encode()):
                    context = candidate
        if context is None or not isinstance(context, TenantContext):
            raise HTTPException(401, '管理员凭证无效', headers={'WWW-Authenticate': 'Bearer'})
        with db.connect() as conn:
            return validate_context(conn, context)

    def enforce_workspace_rate(context, bucket):
        if not operations_enabled:
            return
        with db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            validate_context(conn, context)
            quotas.ensure_policy(conn, context, quota_defaults)
            quotas.consume_write(conn, context, bucket=bucket,
                                  timestamp=auth_clock() if auth_clock else datetime.now(timezone.utc))

    def check_capacity(additional_bytes):
        if operations_enabled:
            reconciliation = app.state.capacity_reconciliation
            if reconciliation['unowned_files'] or reconciliation['unsafe_paths']:
                raise HTTPException(503, '存储实物对账需要人工核验，已暂停新增文件')
            quotas.check_physical([app.state.storage_root, root / 'exports'], additional_bytes,
                                  app.state.capacity_floor_bytes)

    @contextmanager
    def tenant_connection(context, *, write=False):
        # 将身份状态检查纳入同一 SQLite 事务，避免凭证通过后资源读取/写入期间换归属。
        with db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            validate_context(conn, context)
            if write and operations_enabled:
                quotas.ensure_policy(conn, context, quota_defaults)
            yield conn

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        codes = {401: 'unauthorized', 404: 'not_found', 405: 'method_not_allowed', 409: 'conflict', 413: 'file_too_large', 422: 'invalid_input'}
        messages = {404: '内容不存在或尚未开放', 405: '此操作尚未开放'}
        return JSONResponse(status_code=exc.status_code, content={'error': {
            'code': codes.get(exc.status_code, 'request_failed'),
            'message': messages.get(exc.status_code, str(exc.detail))}}, headers={'Cache-Control': 'no-store', **(exc.headers or {})})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        detail = next((item['msg'].removeprefix('Value error, ') for item in exc.errors()
                       if item['type'] == 'value_error'), '请求内容不符合要求，请检查必填项和文件')
        return JSONResponse(status_code=422, content={'error': {'code': 'invalid_input', 'message': detail}})

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        if auth_enabled and isinstance(exc, sqlite3.Error):
            return JSONResponse(status_code=503, content={'error': {'code': 'auth_temporarily_unavailable',
                                'message': '认证服务暂时不可用，请稍后重试', 'request_id': uuid4().hex}},
                                headers={**SECURITY_HEADERS, 'Cache-Control': 'no-store'})
        logging.getLogger(__name__).exception('请求处理失败')
        return JSONResponse(status_code=500, content={'error': {'code': 'internal_error', 'message': '服务暂时不可用，请稍后重试'}},
                            headers={**SECURITY_HEADERS, 'Cache-Control': 'no-store'})

    @app.get('/api/health')
    def health():
        checks = {'database': database_readable(db.path),
                  'storage': app.state.storage_startup_checked and app.state.storage_root.is_dir() and (root / 'exports').is_dir(),
                  'frontend': frontend_present(dist)}
        healthy = all(checks.values())
        return JSONResponse(status_code=200 if healthy else 503,
                            content={'status': 'ok' if healthy else 'unavailable', 'stage': '04A', 'checks': checks})

    @app.get('/api/config')
    def public_config():
        result = {'public_base_url': app.state.public_base_url, 'auth_enabled': bool(auth_enabled),
                  'registration_enabled': bool(auth_enabled and app.state.auth.registration_enabled)}
        if auth_enabled:
            result.update(auth_enabled=True, registration_enabled=app.state.auth.registration_enabled,
                          privacy_version='local-review-v1', terms_version='local-review-v1')
        if operations_enabled:
            result['operations_enabled'] = True
        if auth_enabled and auth_method == 'username':
            result.update(auth_method='username', email_auth_enabled=False, recovery_code_enabled=True)
        return result

    admin = [Depends(require_admin)]

    @app.get('/api/admin/storage', dependencies=admin)
    def storage_info(context: TenantContext = Depends(require_admin)):
        with tenant_connection(context, write=operations_enabled) as conn:
            return {**(quotas.usage(conn, context) if operations_enabled else file_objects.usage(conn, context)),
                    'project_upload_limit_bytes': app.state.project_upload_limit_bytes}

    def now():
        return datetime.now(timezone.utc).isoformat()

    def dump(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    def cleanup_unreferenced(keys):
        # 异常清理只针对本次生成的对象；若不能确认未被引用，保留孤儿比误删可靠。
        for key in keys:
            try:
                with db.connect() as conn:
                    referenced = conn.execute("SELECT 1 FROM file_objects WHERE storage_area='files' AND storage_key=?", (key,)).fetchone()
                    if not referenced:
                        referenced = conn.execute('SELECT 1 FROM course_tables WHERE storage_key=? OR source_storage_key=?', (key, key)).fetchone()
                    if not referenced:
                        referenced = conn.execute('SELECT 1 FROM submissions WHERE storage_path=?', (key,)).fetchone()
                if not referenced:
                    app.state.storage.delete(key)
            except Exception:
                logging.getLogger(__name__).warning('未引用版本清理失败，已保留以便后续检查')

    def migrate_table_schema():
        with db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            tables = conn.execute("SELECT * FROM course_tables WHERE fields_json='[]'").fetchall()
            for table in tables:
                if table['storage_key'] is None:
                    fields = [{'name': '学号', 'key': 'no'}, {'name': '姓名', 'key': 'name'}]
                    conn.execute('UPDATE course_tables SET fields_json=? WHERE id=?', (dump(fields), table['id']))
                    continue
                owner = conn.execute('SELECT owner_user_id FROM workspaces WHERE id=?', (table['workspace_id'],)).fetchone()
                context = TenantContext(owner['owner_user_id'], table['workspace_id'])
                content = file_objects.read(conn, context, app.state.storage, table['current_file_object_id'], table['storage_key'], kind='managed_excel')
                parsed = parse_workbook(content, Path(table['storage_key']).suffix)
                # 旧版 .xls 暂保留原始存储；最终创建时再生成 xlsx 管理版本。
                conn.execute('UPDATE course_tables SET fields_json=?,import_notice=? WHERE id=?',
                             (dump(parsed['fields']), parsed['import_notice'], table['id']))
            for table in conn.execute("SELECT * FROM course_tables WHERE excel_locator_json='{}'").fetchall():
                fields = json.loads(table['fields_json'])
                names = [field['name'] for field in fields]
                locator = {'version': 0, 'sheet': table['active_sheet'], 'header_row': 1,
                           'columns': [{'column': index + 1, 'name': name, 'field_name': name,
                                        'kind': 'identity' if name in {'学号', '姓名'} else 'linked_field'} for index, name in enumerate(names)],
                           'student_no_column': names.index('学号') + 1, 'name_column': names.index('姓名') + 1,
                           'student_rows': {}}
                conn.execute('UPDATE course_tables SET excel_locator_json=? WHERE id=?', (dump(locator), table['id']))

    def migrate_submission_sizes():
        with db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for row in conn.execute('SELECT id,workspace_id,storage_path,file_object_id FROM submissions WHERE size_bytes IS NULL').fetchall():
                try:
                    owner = conn.execute('SELECT owner_user_id FROM workspaces WHERE id=?', (row['workspace_id'],)).fetchone()
                    context = TenantContext(owner['owner_user_id'], row['workspace_id'])
                    size = len(file_objects.read(conn, context, app.state.storage, row['file_object_id'], row['storage_path'], kind='submission'))
                except Exception:
                    raise RuntimeError('历史提交文件无法读取，无法恢复项目累计容量；请检查数据目录和文件权限后重启，原有数据已保留') from None
                conn.execute('UPDATE submissions SET size_bytes=? WHERE id=?', (size, row['id']))

    def get_draft(project_id, context):
        with tenant_connection(context) as conn:
            row = conn.execute("SELECT p.id,p.name,p.status,p.created_at,d.updated_at,d.draft_payload_json FROM projects p JOIN drafts d ON d.project_id=p.id AND d.workspace_id=p.workspace_id WHERE p.id=? AND p.workspace_id=? AND d.owner_id=? AND p.status='draft'", (project_id, context.workspace_id, context.user_id)).fetchone()
        if row is None:
            raise HTTPException(404)
        return draft_result(row)

    def draft_result(row):
        result = dict(row)
        result['payload'] = json.loads(result.pop('draft_payload_json'))
        return result

    def validate_draft_references(conn, value, context):
        # 草稿 JSON 是未定形的 UI 状态，嵌套引用也不能成为跨租户数据的入口。
        references = {'courseId': 'course_tables', 'course_table_id': 'course_tables',
                      'table_id': 'course_tables', 'draft_id': 'projects', 'project_id': 'projects',
                      'projectId': 'projects', 'student_id': 'students', 'studentId': 'students',
                      'file_object_id': 'file_objects'}
        if isinstance(value, list):
            for item in value:
                validate_draft_references(conn, item, context)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key in {'workspace_id', 'workspaceId', 'user_id', 'userId', 'owner_id', 'ownerId'}:
                    raise HTTPException(422, '草稿不能指定身份或 Workspace')
                if key in references and item:
                    if not isinstance(item, str) or conn.execute(
                            f'SELECT 1 FROM {references[key]} WHERE id=? AND workspace_id=?',
                            (item, context.workspace_id)).fetchone() is None:
                        raise HTTPException(404)
                validate_draft_references(conn, item, context)

    @app.post('/api/admin/projects/drafts', dependencies=admin, status_code=201)
    def create_draft(payload: DraftInput | None = None, context: TenantContext = Depends(require_admin)):
        project_id, timestamp = uuid4().hex, now()
        with tenant_connection(context, write=True) as conn:
            validate_draft_references(conn, payload.payload if payload else {}, context)
            if operations_enabled:
                quotas.check_project_count(conn, context.workspace_id, additional_total=1)
            conn.execute('INSERT INTO projects(id,workspace_id,public_token,created_at,updated_at) VALUES (?,?,?,?,?)',
                         (project_id, context.workspace_id, secrets.token_urlsafe(32), timestamp, timestamp))
            conn.execute('INSERT INTO drafts(project_id,workspace_id,owner_id,draft_payload_json,updated_at) VALUES (?,?,?,?,?)',
                         (project_id, context.workspace_id, context.user_id, dump(payload.payload if payload else {}), timestamp))
        return get_draft(project_id, context)

    @app.get('/api/admin/projects/drafts/current', dependencies=admin)
    def current_draft(context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            row = conn.execute("SELECT p.id FROM drafts d JOIN projects p ON p.id=d.project_id AND p.workspace_id=d.workspace_id WHERE p.status='draft' AND d.owner_id=? AND d.workspace_id=? ORDER BY d.updated_at DESC,p.rowid DESC LIMIT 1", (context.user_id, context.workspace_id)).fetchone()
        return get_draft(row['id'], context) if row else None

    @app.get('/api/admin/projects/drafts/{project_id}', dependencies=admin)
    def read_draft(project_id: str, context: TenantContext = Depends(require_admin)):
        return get_draft(project_id, context)

    @app.put('/api/admin/projects/drafts/{project_id}', dependencies=admin)
    def update_draft(project_id: str, payload: DraftInput, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context, write=True) as conn:
            row = conn.execute("SELECT p.id,p.name,p.status,p.created_at,d.updated_at,d.draft_payload_json FROM projects p JOIN drafts d ON d.project_id=p.id AND d.workspace_id=p.workspace_id WHERE p.id=? AND p.workspace_id=? AND d.owner_id=? AND p.status='draft'", (project_id, context.workspace_id, context.user_id)).fetchone()
            if row is None:
                raise HTTPException(404)
            if payload.expected_updated_at is not None and payload.expected_updated_at != row['updated_at']:
                raise HTTPException(409, '草稿已在其他窗口更新，请刷新后恢复最新草稿')
            validate_draft_references(conn, payload.payload, context)
            timestamp = now()
            conn.execute('UPDATE drafts SET draft_payload_json=?,updated_at=? WHERE project_id=? AND workspace_id=? AND owner_id=?', (dump(payload.payload), timestamp, project_id, context.workspace_id, context.user_id))
            conn.execute('UPDATE projects SET updated_at=? WHERE id=? AND workspace_id=?', (timestamp, project_id, context.workspace_id))
            result = draft_result(row)
            result.update(payload=payload.payload, updated_at=timestamp)
        # 返回本次保存的版本，避免提交后另一请求更新导致响应串到下一版本。
        return result

    @app.delete('/api/admin/projects/drafts/{project_id}', dependencies=admin, status_code=204)
    def delete_draft(project_id: str, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context, write=True) as conn:
            row = conn.execute('SELECT status FROM projects WHERE id=? AND workspace_id=?', (project_id, context.workspace_id)).fetchone()
            if row is None:
                raise HTTPException(404)
            if row['status'] != 'draft':
                raise HTTPException(409, '已创建的项目不能作为草稿删除')
            conn.execute('DELETE FROM drafts WHERE project_id=? AND workspace_id=? AND owner_id=?', (project_id, context.workspace_id, context.user_id))
            conn.execute('DELETE FROM projects WHERE id=? AND workspace_id=?', (project_id, context.workspace_id))

    @app.get('/api/admin/projects', dependencies=admin)
    def list_projects(context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            ids = [row['id'] for row in conn.execute("SELECT id FROM projects WHERE workspace_id=? AND status!='draft' ORDER BY created_at DESC", (context.workspace_id,))]
        return [project_detail(project_id, context) for project_id in ids]

    @app.get('/api/admin/projects/{project_id}', dependencies=admin)
    def project_detail(project_id: str, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            row = conn.execute("SELECT * FROM projects WHERE id=? AND workspace_id=? AND status!='draft'", (project_id, context.workspace_id)).fetchone()
            if row is None:
                raise HTTPException(404)
            snapshots = [dict(s) for s in conn.execute('SELECT student_id,student_no_snapshot AS student_no,name_snapshot AS name,extra_fields_snapshot FROM project_roster_snapshot WHERE project_id=? AND workspace_id=? ORDER BY rowid', (project_id, context.workspace_id))]
            submissions = [dict(s) for s in conn.execute('SELECT id,student_id,original_filename,normalized_filename,submitted_at,late,version_no,metadata_json FROM submissions WHERE project_id=? AND workspace_id=? AND active_version=1 ORDER BY submitted_at DESC,id', (project_id, context.workspace_id))]
        project = dict(row)
        project.pop('creation_payload_json')
        for field in ['allowed_extensions', 'naming_tokens', 'submission_fields', 'custom_fields', 'schema_snapshot']:
            project[field] = json.loads(project.pop(field + '_json'))
        for student in snapshots:
            student['extra_fields'] = json.loads(student.pop('extra_fields_snapshot'))
        project['roster_snapshot'] = snapshots
        for submission in submissions:
            submission['metadata'] = json.loads(submission.pop('metadata_json'))
            submission['late'] = bool(submission['late'])
        project['submissions'] = submissions
        project['allow_resubmit'] = bool(project['allow_resubmit'])
        return project

    @app.get('/api/admin/projects/{project_id}/submissions/{submission_id}/file', dependencies=admin)
    def download_submission(project_id: str, submission_id: str, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            row = conn.execute('''SELECT s.* FROM submissions s JOIN projects p ON p.id=s.project_id AND p.workspace_id=s.workspace_id
                                  WHERE s.project_id=? AND s.id=? AND s.workspace_id=?''',
                               (project_id, submission_id, context.workspace_id)).fetchone()
            if row is None:
                raise HTTPException(404)
            content = file_objects.read(conn, context, app.state.storage, row['file_object_id'], row['storage_path'], kind='submission')
        return Response(content, media_type='application/octet-stream',
                        headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(row['normalized_filename']),
                                 'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store'})

    def export_file_path(storage_name):
        if not re.fullmatch(r'(?:workspaces/[A-Za-z0-9_-]{1,128}/)?[a-f0-9]{32}\.zip', storage_name):
            raise HTTPException(404)
        directory = root / 'exports'
        candidate = directory / storage_name
        if has_reparse_component(candidate):
            raise HTTPException(404)
        directory = directory.resolve()
        path = candidate.resolve()
        if not path.is_relative_to(directory) or path == directory:
            raise HTTPException(404)
        return path

    def export_result(row):
        return {**json.loads(row['preview_json']), 'export_id': row['id'],
                'sha256': row['sha256'], 'size_bytes': row['size_bytes']}

    @app.get('/api/admin/projects/{project_id}/exports/preview', dependencies=admin)
    def preview_export(project_id: str, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            snapshot = exporter.snapshot_from_connection(conn, project_id, now(), context)
            if snapshot is None:
                raise HTTPException(404)
        return snapshot['preview']

    @app.post('/api/admin/projects/{project_id}/exports', dependencies=admin, status_code=201)
    def create_export(project_id: str, payload: ExportInput, response: Response, context: TenantContext = Depends(require_admin)):
        temporary, destination, export_id = None, None, None
        try:
            with tenant_connection(context, write=True) as conn:
                # 与提交共用写事务锁；生成期间版本和状态不会变化，重复点击也不会生成半包。
                snapshot = exporter.snapshot_from_connection(conn, project_id, now(), context)
                if snapshot is None:
                    raise HTTPException(404)
                if snapshot['preview']['snapshot_id'] != payload.snapshot_id:
                    raise HTTPException(409, '提交情况已变化，请刷新打包预览后重试')
                existing = conn.execute('SELECT * FROM project_exports WHERE project_id=? AND snapshot_id=? AND workspace_id=? AND user_id=?',
                                        (project_id, payload.snapshot_id, context.workspace_id, context.user_id)).fetchone()
                if existing is not None:
                    obj = file_objects.authorized_object(conn, context, existing['file_object_id'], existing['storage_name'], kind='project_export', area='exports')
                    path = export_file_path(existing['storage_name'])
                    if not path.is_file():
                        raise OSError('导出文件不可用')
                    if path.stat().st_size != obj['size_bytes'] or exporter.file_sha256(path) != obj['sha256']:
                        raise HTTPException(404)
                    response.status_code = 200
                    result = export_result(existing)
                else:
                    export_id = uuid4().hex
                    storage_name = f'workspaces/{context.workspace_id}/{export_id}.zip'
                    destination = export_file_path(storage_name)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    temporary = destination.with_suffix('.tmp')
                    # ZIP 无法预知压缩后大小；先按输入原件及目录元数据保守判定，再核验实际大小。
                    source_bytes = conn.execute('''SELECT COALESCE(SUM(f.size_bytes),0) FROM submissions s
                        JOIN file_objects f ON f.id=s.file_object_id AND f.workspace_id=s.workspace_id
                        WHERE s.project_id=? AND s.workspace_id=? AND s.active_version=1''',
                                                (project_id, context.workspace_id)).fetchone()[0]
                    check_capacity(source_bytes + 1024 * 1024)
                    task_id = workspace_tasks.create_task(conn, context, project_id, {'snapshot_id': payload.snapshot_id}, now())
                    workspace_tasks.run_task(conn, context, task_id, now())
                    exporter.write_archive(temporary, snapshot, app.state.storage)
                    digest = exporter.file_sha256(temporary)
                    size = temporary.stat().st_size
                    check_capacity(0)
                    quotas.check_storage(conn, context.workspace_id, size)
                    os.replace(temporary, destination)
                    object_id = file_objects.register_metadata(conn, context, storage_name, size, digest, 'project_export', now(), area='exports')
                    conn.execute('INSERT INTO project_exports(id,workspace_id,user_id,project_id,snapshot_id,storage_name,file_object_id,preview_json,sha256,size_bytes,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                                 (export_id, context.workspace_id, context.user_id, project_id, payload.snapshot_id, storage_name, object_id, dump(snapshot['preview']), digest, size, now()))
                    workspace_tasks.finish_task(conn, context, task_id, 'ready', now())
                    result = {**snapshot['preview'], 'export_id': export_id, 'sha256': digest, 'size_bytes': size}
            return result
        except Exception:
            # 仅清理这次尝试生成的文件；不触碰其他导出、提交对象或课程长期主表。
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).warning('本次导出临时文件清理失败，未开放下载')
            if destination is not None:
                try:
                    with tenant_connection(context) as conn:
                        referenced = conn.execute('SELECT 1 FROM project_exports WHERE id=?', (export_id,)).fetchone()
                    if not referenced:
                        destination.unlink(missing_ok=True)
                except Exception:
                    logging.getLogger(__name__).warning('本次导出清理失败，已保留对象待检查')
            raise

    @app.get('/api/admin/projects/{project_id}/exports/{export_id}/file', dependencies=admin)
    def download_export(project_id: str, export_id: str, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            row = conn.execute('''SELECT e.* FROM project_exports e JOIN projects p ON p.id=e.project_id AND p.workspace_id=e.workspace_id
                                  WHERE e.project_id=? AND e.id=? AND e.workspace_id=? AND e.user_id=?''',
                               (project_id, export_id, context.workspace_id, context.user_id)).fetchone()
            if row is None:
                raise HTTPException(404)
            obj = file_objects.authorized_object(conn, context, row['file_object_id'], row['storage_name'], kind='project_export', area='exports')
            path = export_file_path(row['storage_name'])
        if not path.is_file():
            raise HTTPException(404)
        if path.stat().st_size != obj['size_bytes'] or exporter.file_sha256(path) != obj['sha256']:
            raise HTTPException(404)
        return FileResponse(path, media_type='application/zip',
                            headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(json.loads(row['preview_json'])['zip_name']),
                                     'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store'})

    @app.patch('/api/admin/projects/{project_id}', dependencies=admin)
    def set_project_status(project_id: str, payload: StatusInput, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context, write=True) as conn:
            if operations_enabled and payload.status == 'active':
                project = conn.execute("SELECT status FROM projects WHERE id=? AND workspace_id=? AND status!='draft'",
                                       (project_id, context.workspace_id)).fetchone()
                if project is None:
                    raise HTTPException(404)
                if project['status'] != 'active':
                    quotas.check_project_count(conn, context.workspace_id, additional_active=1)
            result = conn.execute("UPDATE projects SET status=?,updated_at=? WHERE id=? AND workspace_id=? AND status!='draft'", (payload.status, now(), project_id, context.workspace_id))
            if result.rowcount != 1:
                raise HTTPException(404)
        return project_detail(project_id, context)

    @app.post('/api/admin/projects', dependencies=admin, status_code=201)
    def create_project(payload: ProjectInput, response: Response, context: TenantContext = Depends(require_admin)):
        request_json = dump(payload.model_dump(mode='json'))
        new_key = None
        try:
            with tenant_connection(context, write=True) as conn:
                project = conn.execute('SELECT * FROM projects WHERE id=? AND workspace_id=?', (payload.draft_id, context.workspace_id)).fetchone()
                if project is None:
                    raise HTTPException(404)
                # 重放成功请求同样先核验全部资源引用，再进入幂等内容比较。
                table = conn.execute('SELECT * FROM course_tables WHERE id=? AND workspace_id=?', (payload.course_table_id, context.workspace_id)).fetchone()
                if table is None:
                    raise HTTPException(404)
                if project['status'] != 'draft':
                    if project['creation_payload_json'] != request_json:
                        raise HTTPException(409, '该草稿已创建项目，不能重复创建或修改创建配置')
                    response.status_code = 200
                else:
                    owned_draft = conn.execute('SELECT 1 FROM drafts WHERE project_id=? AND workspace_id=? AND owner_id=?',
                                               (project['id'], context.workspace_id, context.user_id)).fetchone()
                    if owned_draft is None:
                        raise HTTPException(404)
                    if operations_enabled:
                        quotas.check_project_count(conn, context.workspace_id, additional_active=1)
                    if table['storage_key'] is None:
                        raise HTTPException(422, '请先导入 Excel 收作业表')
                    fields = json.loads(table['fields_json'])
                    field_names = [field['name'] for field in fields]
                    assignments = json.loads(table['assignment_columns_json'])
                    locator = json.loads(table['excel_locator_json']) or None
                    legacy = json.loads(table['legacy_assignment_columns_json'])
                    all_headers = ([item['name'] for item in locator['columns']] if locator else field_names) + assignments
                    if payload.assignment_column_name in all_headers + field_names:
                        raise HTTPException(409, '收作业表已存在同名列，请更换本次作业列名称')
                    if any(field not in field_names for field in payload.submission_fields):
                        raise HTTPException(422, '提交字段必须来自当前收作业表')
                    custom_names = [field.name for field in payload.custom_fields]
                    custom_ids = [field.id for field in payload.custom_fields]
                    if len(set(custom_names)) != len(custom_names) or len(set(custom_ids)) != len(custom_ids):
                        raise HTTPException(422, '自由字段名称和标识不能重复')
                    if set(custom_names) & set(all_headers + field_names + [payload.assignment_column_name]):
                        raise HTTPException(422, '自由字段不能与收作业表列或本次作业列重名')
                    selected = set(field_names + custom_names)
                    if any(token not in selected | {'空格', '_', '-'} for token in payload.naming_tokens):
                        raise HTTPException(422, '命名规则只能使用收作业表字段、自由字段和分隔符')
                    if not any(token in selected for token in payload.naming_tokens):
                        raise HTTPException(422, '命名规则至少需要一个字段 Token')
                    students = conn.execute('SELECT * FROM students WHERE course_table_id=? AND workspace_id=? AND active=1 ORDER BY rowid', (table['id'], context.workspace_id)).fetchall()
                    if not students:
                        raise HTTPException(422, '收作业表没有学生，请导入有效名单')
                    content = file_objects.read(conn, context, app.state.storage, table['current_file_object_id'], table['storage_key'], kind='managed_excel')
                    if table['storage_key'].endswith('.xls'):
                        content = parse_workbook(content, '.xls')['content']
                    try:
                        updated_content = append_assignment(content, table['active_sheet'], all_headers, payload.assignment_column_name, locator)
                    except ValueError as exc:
                        raise HTTPException(409, str(exc)) from exc
                    new_key = file_objects.new_key(context, '.xlsx')
                    quotas.check_storage(conn, context.workspace_id, len(updated_content))
                    check_capacity(len(updated_content))
                    app.state.storage.put(new_key, updated_content)
                    timestamp = now()
                    object_id = file_objects.register(conn, context, new_key, updated_content, 'managed_excel', timestamp)
                    conn.execute('UPDATE course_tables SET storage_key=?,current_file_object_id=?,assignment_columns_json=?,updated_at=? WHERE id=? AND workspace_id=?',
                                 (new_key, object_id, dump(assignments + [payload.assignment_column_name]), timestamp, table['id'], context.workspace_id))
                    conn.execute("UPDATE projects SET name=?,status='active',course_table_id=?,assignment_column_name=?,note=?,deadline=?,allow_resubmit=?,allowed_extensions_json=?,naming_tokens_json=?,export_path=?,submission_fields_json=?,custom_fields_json=?,schema_snapshot_json=?,creation_payload_json=?,created_at=?,updated_at=? WHERE id=? AND workspace_id=?",
                                 (payload.name, table['id'], payload.assignment_column_name, payload.note, payload.deadline.isoformat(), payload.allow_resubmit,
                                  dump(payload.allowed_extensions), dump(payload.naming_tokens), payload.export_path,
                                  dump(payload.submission_fields), dump([field.model_dump() for field in payload.custom_fields]),
                                  dump(fields), request_json, timestamp, timestamp, project['id'], context.workspace_id))
                    conn.executemany('INSERT INTO project_roster_snapshot(project_id,workspace_id,course_table_id,student_id,student_no_snapshot,name_snapshot,extra_fields_snapshot) VALUES (?,?,?,?,?,?,?)',
                                     [(project['id'], context.workspace_id, table['id'], s['id'], s['student_no'], s['name'], s['extra_fields_json']) for s in students])
                    conn.execute('DELETE FROM drafts WHERE project_id=? AND workspace_id=? AND owner_id=?', (project['id'], context.workspace_id, context.user_id))
        except Exception:
            if new_key is not None:
                cleanup_unreferenced([new_key])
            raise
        return project_detail(payload.draft_id, context)

    def save_table(name, students, source=None, parsed=None, content=None, *, context, request_id=None, fingerprint=None, response=None):
        table_id, timestamp = uuid4().hex, now()
        keys, source_key, key, source_object_id, current_object_id = [], None, None, None, None
        fields = parsed['fields'] if parsed else [{'name': '学号', 'key': 'no'}, {'name': '姓名', 'key': 'name'}]
        if parsed is not None and 'locator' not in parsed:
            names = [field['name'] for field in fields]
            parsed['locator'] = {'version': 0, 'sheet': parsed['sheet'], 'header_row': 1,
                                 'columns': [{'column': index + 1, 'name': label, 'field_name': label,
                                              'kind': 'identity' if label in {'学号', '姓名'} else 'linked_field'} for index, label in enumerate(names)],
                                 'student_no_column': names.index('学号') + 1, 'name_column': names.index('姓名') + 1,
                                 'student_rows': {student['student_no'] + '\u0000' + student['name']: index + 2 for index, student in enumerate(students)}}
        try:
            with tenant_connection(context, write=True) as conn:
                if request_id:
                    existing = conn.execute('SELECT id,import_fingerprint FROM course_tables WHERE import_request_id=? AND workspace_id=?', (request_id, context.workspace_id)).fetchone()
                    if existing:
                        if existing['import_fingerprint'] != fingerprint:
                            raise HTTPException(409, '同一导入请求的内容已改变，请重新确认')
                        if response is not None:
                            response.status_code = 200
                        return table_detail(existing['id'], context)
                if parsed is not None:
                    quotas.check_storage(conn, context.workspace_id, len(content) + len(parsed['content']))
                    check_capacity(len(content) + len(parsed['content']))
                    source_key = file_objects.new_key(context, Path(source).suffix.lower())
                    keys.append(source_key)
                    app.state.storage.put(source_key, content)
                    source_object_id = file_objects.register(conn, context, source_key, content, 'source_excel', timestamp)
                    # Original upload and managed workbook are always separate immutable objects.
                    key = file_objects.new_key(context, '.xlsx')
                    keys.append(key)
                    app.state.storage.put(key, parsed['content'])
                    current_object_id = file_objects.register(conn, context, key, parsed['content'], 'managed_excel', timestamp)
                conn.execute('INSERT INTO course_tables(id,workspace_id,name,source_filename,active_sheet,storage_key,source_storage_key,current_file_object_id,source_file_object_id,fields_json,import_notice,created_at,updated_at,excel_locator_json,legacy_assignment_columns_json,legacy_marks_json,import_request_id,import_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                             (table_id, context.workspace_id, name, source, parsed['sheet'] if parsed else None, key, source_key, current_object_id, source_object_id,
                              dump(fields), parsed['import_notice'] if parsed else '', timestamp, timestamp,
                              dump(parsed.get('locator', {}) if parsed else {}), dump(parsed.get('legacy_assignment_columns', []) if parsed else []),
                              dump(parsed.get('legacy_marks', []) if parsed else []), request_id, fingerprint))
                conn.executemany('INSERT INTO students(id,workspace_id,course_table_id,stable_key,student_no,name,extra_fields_json) VALUES (?,?,?,?,?,?,?)',
                                 [(uuid4().hex, context.workspace_id, table_id, uuid4().hex, s['student_no'], s['name'], json.dumps(s['extra_fields'], ensure_ascii=False)) for s in students])
        except Exception:
            cleanup_unreferenced(keys)
            raise
        return table_detail(table_id, context)

    def read_import(file, name):
        if not name.strip():
            raise HTTPException(422, '收作业表名称不能为空')
        filename = (file.filename or '').replace('\\', '/').rsplit('/', 1)[-1]
        extension = Path(filename).suffix.lower()
        if extension not in {'.xlsx', '.xls'}:
            raise HTTPException(422, '仅支持 .xlsx 或 .xls 文件')
        content = file.file.read(5 * 1024 * 1024 + 1)
        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(413, '文件不能超过 5 MB')
        return filename, extension, content

    def read_selection(raw):
        if raw is None:
            return None
        if len(raw.encode('utf-8')) > 50 * 1024:
            raise ValueError('导入配置过大')
        return ImportSelection.model_validate_json(raw).model_dump()

    @app.post('/api/admin/course-tables/import/preview', dependencies=admin)
    def preview_import(file: UploadFile = File(...), name: str = Form(..., min_length=1, max_length=120),
                       selection: str | None = Form(default=None), context: TenantContext = Depends(require_admin)):
        try:
            filename, extension, content = read_import(file, name)
            try:
                result, parsed = preview_workbook(content, extension, read_selection(selection))
                return result
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        finally:
            file.file.close()

    @app.post('/api/admin/course-tables/import/confirm', dependencies=admin, status_code=201)
    def confirm_import(response: Response, file: UploadFile = File(...),
                       name: str = Form(..., min_length=1, max_length=120),
                       selection: str = Form(...), request_id: str = Form(...), context: TenantContext = Depends(require_admin)):
        try:
            filename, extension, content = read_import(file, name)
            try:
                check_request_id(request_id)
                config = read_selection(selection)
                result, parsed = preview_workbook(content, extension, config)
                if config['columns'] != result['selection']['columns']:
                    raise ValueError('请确认每一列的用途后导入')
                if result['anomalies']:
                    raise ValueError('导入存在异常，请修正后重新预览：' + result['anomalies'][0]['message'])
                if not result['can_confirm'] or (result['warnings'] and not config['acknowledge_warnings']):
                    raise ValueError('请确认工作簿兼容性提示后导入')
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            fingerprint = hashlib.sha256(dump({'sha256': result['source_sha256'], 'name': name.strip(),
                                               'filename': filename, 'selection': config}).encode()).hexdigest()
            parsed['legacy_marks'] = [{'column': column['column'], 'name': column['name'], 'mark_count': column['mark_count']}
                                      for column in result['columns'] if column['kind'] == 'legacy_assignment']
            return save_table(name.strip(), parsed['students'], filename, parsed, content,
                              context=context, request_id=request_id, fingerprint=fingerprint, response=response)
        finally:
            file.file.close()

    @app.post('/api/admin/course-tables', dependencies=admin, status_code=201)
    def create_table(payload: TableInput, context: TenantContext = Depends(require_admin)):
        return save_table(payload.name, [], context=context)

    @app.post('/api/admin/course-tables/import', dependencies=admin, status_code=201)
    def import_table(file: UploadFile = File(...), name: str = Form(..., min_length=1, max_length=120), context: TenantContext = Depends(require_admin)):
        try:
            if not name.strip():
                raise HTTPException(422, '收作业表名称不能为空')
            filename = (file.filename or '').replace('\\', '/').rsplit('/', 1)[-1]
            extension = Path(filename).suffix.lower()
            if extension not in {'.xlsx', '.xls'}:
                raise HTTPException(422, '仅支持 .xlsx 或 .xls 文件')
            content = file.file.read(5 * 1024 * 1024 + 1)
            if len(content) > 5 * 1024 * 1024:
                raise HTTPException(413, '文件不能超过 5 MB')
            try:
                parsed = parse_workbook(content, extension)
                if extension == '.xlsx':
                    preview, _ = preview_workbook(content, extension)
                    if (preview['selection']['header_row'] != 1 or preview['warnings'] or
                            sum(len(item['header_candidates']) for item in preview['sheets']) != 1):
                        raise ValueError('请先使用导入预览确认工作表、表头行和列映射')
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return save_table(name.strip(), parsed['students'], filename, parsed, content, context=context)
        finally:
            file.file.close()

    @app.get('/api/admin/course-tables', dependencies=admin)
    def list_tables(context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            ids = [row['id'] for row in conn.execute('SELECT id FROM course_tables WHERE workspace_id=? ORDER BY created_at DESC', (context.workspace_id,))]
        return [table_detail(table_id, context) for table_id in ids]

    @app.get('/api/admin/course-tables/{table_id}/workbook', dependencies=admin)
    def download_workbook(table_id: str, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            row = conn.execute('SELECT name,storage_key,current_file_object_id FROM course_tables WHERE id=? AND workspace_id=?', (table_id, context.workspace_id)).fetchone()
            if row is None or row['storage_key'] is None:
                raise HTTPException(404)
            content = file_objects.read(conn, context, app.state.storage, row['current_file_object_id'], row['storage_key'], kind='managed_excel')
        extension = Path(row['storage_key']).suffix
        media = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' if extension == '.xlsx' else 'application/vnd.ms-excel'
        return Response(content, media_type=media,
                        headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(row['name'] + extension)})

    @app.get('/api/admin/course-tables/{table_id}', dependencies=admin)
    def table_detail(table_id: str, context: TenantContext = Depends(require_admin)):
        with tenant_connection(context) as conn:
            row = conn.execute('SELECT id,name,source_filename,active_sheet,fields_json,assignment_columns_json,import_notice,created_at,updated_at,excel_locator_json,legacy_assignment_columns_json,legacy_marks_json FROM course_tables WHERE id=? AND workspace_id=?', (table_id, context.workspace_id)).fetchone()
            if row is None:
                raise HTTPException(404)
            students = [dict(s) for s in conn.execute('SELECT id,stable_key,student_no,name,extra_fields_json,active FROM students WHERE course_table_id=? AND workspace_id=? ORDER BY rowid', (table_id, context.workspace_id))]
        for student in students:
            student['extra_fields'] = json.loads(student.pop('extra_fields_json'))
        table = dict(row)
        table['fields'] = json.loads(table.pop('fields_json'))
        table['assignment_columns'] = json.loads(table.pop('assignment_columns_json'))
        table['excel_locator'] = json.loads(table.pop('excel_locator_json'))
        table['legacy_assignment_columns'] = json.loads(table.pop('legacy_assignment_columns_json'))
        table['legacy_marks'] = json.loads(table.pop('legacy_marks_json'))
        return {**table, 'students': students, 'student_count': len(students)}

    @app.get('/api/public/projects/{token}')
    def public_project(token: str):
        with db.connect() as conn:
            row, _ = public_context(conn, token)
        result = {key: row[key] for key in ['id', 'name', 'status', 'note', 'deadline']}
        result['allow_resubmit'] = bool(row['allow_resubmit'])
        for field in ['allowed_extensions', 'submission_fields', 'custom_fields', 'schema_snapshot']:
            result[field] = json.loads(row[field + '_json'])
        result['submission_fields'] = ['学号', '姓名']
        result['schema_snapshot'] = [field for field in result['schema_snapshot'] if field['name'] in {'学号', '姓名'}]
        result['max_file_size'] = MAX_FILE_SIZE
        return result

    @app.get('/api/public/projects/{token}/receipts/{receipt_token}')
    def public_receipt(token: str, receipt_token: str):
        with db.connect() as conn:
            project, context = public_context(conn, token)
            row = conn.execute('''SELECT s.* FROM submissions s
                                  JOIN project_roster_snapshot r ON r.project_id=s.project_id AND r.student_id=s.student_id AND r.workspace_id=s.workspace_id
                                  WHERE s.project_id=? AND s.workspace_id=? AND s.receipt_token=?''',
                               (project['id'], context.workspace_id, receipt_token)).fetchone()
            if row is not None:
                file_objects.authorized_object(conn, context, row['file_object_id'], row['storage_path'], kind='submission')
        if row is None:
            raise HTTPException(404)
        return receipt_result(row, include_active=True)

    @app.post('/api/public/projects/{token}/submissions', status_code=201)
    def submit_file(token: str, response: Response, file: UploadFile = File(...),
                    fields: str = Form(...), request_id: str = Form(...)):
        new_keys = []
        try:
            if operations_enabled:
                with db.connect() as conn:
                    _, rate_context = public_context(conn, token)
                enforce_workspace_rate(rate_context, 'public')
            content = file.file.read(MAX_FILE_SIZE + 1)
            if len(content) > MAX_FILE_SIZE:
                raise HTTPException(413, '文件不能超过 20 MB')
            if not content:
                raise HTTPException(422, '不能提交空文件')
            with db.connect() as conn:
                # 串行读取当前 Excel 指针、提交版本及项目状态，避免并发提交丢失勾选或覆盖版本。
                conn.execute('BEGIN IMMEDIATE')
                project, context = public_context(conn, token)
                if operations_enabled:
                    quotas.ensure_policy(conn, context, quota_defaults)
                try:
                    check_request_id(request_id)
                    values = parse_fields(fields, project)
                    original, extension = original_name_and_extension(file.filename, json.loads(project['allowed_extensions_json']))
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                fingerprint = request_fingerprint(values, original, content)
                previous_request = conn.execute('SELECT * FROM submissions WHERE project_id=? AND workspace_id=? AND request_id=?',
                                                (project['id'], context.workspace_id, request_id)).fetchone()
                if previous_request is not None:
                    file_objects.authorized_object(conn, context, previous_request['file_object_id'], previous_request['storage_path'], kind='submission')
                    if previous_request['request_fingerprint'] != fingerprint:
                        raise HTTPException(409, '同一提交请求的内容已改变，请重新发起提交')
                    response.status_code = 200
                    return receipt_result(previous_request)
                if project['status'] != 'active':
                    raise HTTPException(409, '本项目已结束，暂时不能提交')
                # 身份只由项目花名册快照中的学号 + 姓名联合决定，与命名 Token、自由字段无关。
                student = conn.execute('''SELECT r.* FROM project_roster_snapshot r
                    JOIN students s ON s.id=r.student_id AND s.workspace_id=r.workspace_id AND s.course_table_id=r.course_table_id
                    WHERE r.project_id=? AND r.workspace_id=? AND r.course_table_id=? AND r.student_no_snapshot=? AND r.name_snapshot=?''',
                    (project['id'], context.workspace_id, project['course_table_id'], values['学号'], values['姓名'])).fetchone()
                if student is None:
                    raise HTTPException(422, '学号与姓名未匹配，请检查后重试或联系管理员')
                snapshot_values = json.loads(student['extra_fields_snapshot'])
                linked_names = {field['name'] for field in json.loads(project['schema_snapshot_json'])
                                if field['name'] not in {'学号', '姓名'}}
                used_fields = set(json.loads(project['submission_fields_json'])) | set(json.loads(project['naming_tokens_json']))
                for field in linked_names & used_fields:
                    if field not in {'学号', '姓名'}:
                        values[field] = snapshot_values.get(field, '')
                if any(token not in {'空格', '_', '-'} and not values.get(token)
                       for token in json.loads(project['naming_tokens_json'])):
                    raise HTTPException(422, '花名册中的命名字段为空，请联系管理员补充后重试')
                previous = conn.execute('SELECT MAX(version_no) AS version_no FROM submissions WHERE project_id=? AND workspace_id=? AND student_id=?',
                                        (project['id'], context.workspace_id, student['student_id'])).fetchone()['version_no']
                if previous is not None and not project['allow_resubmit']:
                    raise HTTPException(409, '你已提交，本项目不允许重复提交')
                used_bytes = conn.execute('SELECT COALESCE(SUM(size_bytes),0) FROM submissions WHERE project_id=? AND workspace_id=?',
                                          (project['id'], context.workspace_id)).fetchone()[0]
                if used_bytes + len(content) > app.state.project_upload_limit_bytes:
                    raise HTTPException(413, '本项目累计提交容量已达上限，请联系管理员')
                table = conn.execute('SELECT * FROM course_tables WHERE id=? AND workspace_id=?', (project['course_table_id'], context.workspace_id)).fetchone()
                if table is None:
                    raise HTTPException(404)
                locator = json.loads(table['excel_locator_json']) or None
                headers = ([item['name'] for item in locator['columns']] if locator else
                           [field['name'] for field in json.loads(table['fields_json'])]) + json.loads(table['assignment_columns_json'])
                try:
                    excel = mark_submission(file_objects.read(conn, context, app.state.storage, table['current_file_object_id'], table['storage_key'], kind='managed_excel'), table['active_sheet'], headers,
                                            project['assignment_column_name'], student['student_no_snapshot'], student['name_snapshot'], locator)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
                filename = normalized_filename(json.loads(project['naming_tokens_json']), values, extension)
                quotas.check_storage(conn, context.workspace_id, len(content) + len(excel))
                check_capacity(len(content) + len(excel))
                submission_id, file_key, excel_key = uuid4().hex, file_objects.new_key(context, '.bin'), file_objects.new_key(context, '.xlsx')
                timestamp = now()
                late = datetime.fromisoformat(timestamp) > datetime.fromisoformat(project['deadline'])
                version_no = (previous or 0) + 1
                receipt_token = secrets.token_urlsafe(32)
                # 所有写入都是新对象；任何失败只清理本次对象，旧文件与旧 Excel 始终可用。
                new_keys.append(file_key)
                app.state.storage.put(file_key, content)
                file_object_id = file_objects.register(conn, context, file_key, content, 'submission', timestamp)
                new_keys.append(excel_key)
                app.state.storage.put(excel_key, excel)
                excel_object_id = file_objects.register(conn, context, excel_key, excel, 'managed_excel', timestamp)
                conn.execute('UPDATE submissions SET active_version=0 WHERE project_id=? AND workspace_id=? AND student_id=? AND active_version=1',
                             (project['id'], context.workspace_id, student['student_id']))
                conn.execute('INSERT INTO submissions(id,workspace_id,project_id,student_id,original_filename,normalized_filename,storage_path,file_object_id,submitted_at,late,active_version,version_no,metadata_json,receipt_token,request_id,request_fingerprint,size_bytes) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)',
                             (submission_id, context.workspace_id, project['id'], student['student_id'], original, filename, file_key, file_object_id,
                              timestamp, late, version_no, dump(values), receipt_token, request_id, fingerprint, len(content)))
                conn.execute('UPDATE course_tables SET storage_key=?,current_file_object_id=?,updated_at=? WHERE id=? AND workspace_id=?', (excel_key, excel_object_id, timestamp, table['id'], context.workspace_id))
                result = {'receipt_token': receipt_token, 'submitted_at': timestamp, 'late': late, 'version_no': version_no}
            return result
        except Exception:
            cleanup_unreferenced(new_keys)
            raise
        finally:
            file.file.close()

    if auth_enabled:
        from .auth import AuthService, install_auth
        app.state.auth = AuthService(db, origin=auth_origin, secure=auth_cookie_secure,
                                     registration_enabled=registration_enabled, mail_sink=mail_sink,
                                     clock=auth_clock, settings=auth_settings, operations_enabled=operations_enabled,
                                     auth_method=auth_method,
                                     client_ip_resolver=lambda request: client_ip(
                                         request.scope, app.state.trusted_proxy_networks))
        install_auth(app, app.state.auth)
        if operations_enabled:
            from .account_lifecycle import install_operations
            install_operations(app, app.state.auth, storage_getter=lambda: app.state.storage,
                               export_root=root / 'exports', settings=operations_settings)

    frontend_router = APIRouter(route_class=FrontendRoute)

    @frontend_router.api_route('/{frontend_path:path}', methods=['GET', 'HEAD'], include_in_schema=False)
    def frontend(frontend_path: str):
        parts = frontend_path.split('/')
        if (frontend_path == 'api' or frontend_path.startswith('api/') or
                '\\' in frontend_path or ':' in frontend_path or
                any(part in {'.', '..'} or part.startswith('.') for part in parts if part)):
            raise HTTPException(404)
        target = (dist / frontend_path).resolve()
        if not target.is_relative_to(dist):
            raise HTTPException(404)
        if target.is_file():
            return FileResponse(target, headers={'Cache-Control': 'no-cache'})
        # 资源丢失必须真实 404，避免将 HTML 当成脚本；仅已知前端路由回退首页。
        known_route = (frontend_path in {'', 'admin', 'admin/', 'admin/tables', 'admin/projects/new'} or
                       (auth_enabled and frontend_path in {'auth/login', 'auth/register', 'auth/verify-email',
                                                           'auth/forgot-password', 'auth/reset-password', 'admin/account'}) or
                       re.fullmatch(r'admin/projects/[A-Za-z0-9_-]+(?:/share)?/?', frontend_path) or
                       re.fullmatch(r's/[A-Za-z0-9_-]+/?', frontend_path))
        if not known_route:
            raise HTTPException(404)
        index = dist / 'index.html'
        if not index.is_file() or not index.resolve().is_relative_to(dist):
            raise HTTPException(404)
        return FileResponse(index, headers={'Cache-Control': 'no-store' if auth_enabled and frontend_path.startswith('auth/') else 'no-cache'})

    app.include_router(frontend_router)
    return app


app = create_app()
