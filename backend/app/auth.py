"""本地 Stage05D 认证。凭据只取 HttpOnly Cookie，不接受 Workspace 客户端声明。"""
import hashlib
import hmac
import ipaddress
import secrets
import sqlite3
import threading
import time
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from email_validator import EmailNotValidError, validate_email
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .db import provision_workspace
from .tenancy import TenantContext, validate_context

POLICY_VERSION = 'local-review-v1'
DEFAULTS = {'session_idle_seconds': 1800, 'session_absolute_seconds': 43200, 'preauth_seconds': 600,
            'verification_seconds': 86400, 'reset_seconds': 1800, 'rate_window_seconds': 60,
            'rate_ip_limit': 30, 'rate_email_limit': 5, 'token_attempt_limit': 5,
            'reauth_seconds': 300}


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def csrf_for(secret):
    if not isinstance(secret, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', secret):
        fail(403, 'csrf_failed', '页面验证失败，请刷新页面')
    return hmac.new(secret.encode('ascii'), b'stage05d-csrf', hashlib.sha256).hexdigest()


class AuthError(Exception):
    def __init__(self, status, code, message, *, headers=None):
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}


def fail(status, code, message):
    raise AuthError(status, code, message)


def normalize_email(value):
    try:
        result = validate_email(value.strip(), allow_smtputf8=False, check_deliverability=False,
                                test_environment=True)
        # 库负责语法与 IDNA；本地部分保留其大小写，不合并点号或 +tag。
        return result.normalized, result.local_part + '@' + result.ascii_domain.lower()
    except (EmailNotValidError, AttributeError, UnicodeError):
        fail(422, 'invalid_input', '请输入有效邮箱地址，暂不支持国际化邮箱本地部分')


class PasswordManager:
    semaphore = threading.BoundedSemaphore(2)

    def __init__(self):
        self.hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1,
                                     hash_len=32, salt_len=16, type=Type.ID)

    @staticmethod
    def validate(password):
        try:
            valid = isinstance(password, str) and 15 <= len(password) <= 128 and len(password.encode('utf-8')) <= 512
        except UnicodeError:
            valid = False
        if not valid:
            fail(422, 'password_policy_failed', '密码需为 15–128 个字符，UTF-8 长度不超过 512 字节')
        # 本地离线常见弱口令集合；不会将密码交给任何外部服务。
        common = {'passwordpassword', 'password123456789', '123456789012345', '1234567890123456',
                  'qwertyuiopasdfgh', 'adminadminadmin', 'iloveyouiloveyou', '111111111111111',
                  '000000000000000', 'letmeinletmein123', 'correcthorsebatterystaple'}
        if password.casefold() in common or len(set(password)) < 4:
            fail(422, 'password_policy_failed', '请避免使用常见或重复的弱密码')

    def hash(self, password):
        if not self.semaphore.acquire(timeout=2):
            fail(503, 'auth_temporarily_unavailable', '认证服务繁忙，请稍后重试')
        try:
            return self.hasher.hash(password)
        finally:
            self.semaphore.release()

    def verify(self, encoded, password):
        if not self.semaphore.acquire(timeout=2):
            fail(503, 'auth_temporarily_unavailable', '认证服务繁忙，请稍后重试')
        try:
            try:
                return self.hasher.verify(encoded, password)
            except (VerifyMismatchError, VerificationError, InvalidHashError, UnicodeError):
                return False
        finally:
            self.semaphore.release()


class MemoryMailSink:
    """仅开发测试可读的进程内收件箱；无网络发送、无文件或日志明文落盘。"""
    def __init__(self):
        self.messages = []
        self.lock = threading.Lock()

    def send(self, message):
        with self.lock:
            self.messages.append(dict(message))


class StrictInput(BaseModel):
    model_config = ConfigDict(extra='forbid')


class EmailInput(StrictInput):
    email: str = Field(min_length=3, max_length=320)


class RegisterInput(EmailInput):
    privacy_version: str
    terms_version: str


class VerifyInput(StrictInput):
    token: str = Field(min_length=1, max_length=512)
    new_password: str = Field(max_length=512)
    privacy_version: str
    terms_version: str


class LoginInput(EmailInput):
    password: str = Field(max_length=512)


class ResetInput(StrictInput):
    token: str = Field(min_length=1, max_length=512)
    new_password: str = Field(max_length=512)


class PasswordInput(StrictInput):
    password: str = Field(max_length=512)


class ChangeInput(StrictInput):
    current_password: str = Field(max_length=512)
    new_password: str = Field(max_length=512)


class AuthService:
    def __init__(self, db, *, origin, secure=True, registration_enabled=False, mail_sink=None,
                 clock=None, settings=None, operations_enabled=False, auth_method='email',
                 client_ip_resolver=None):
        if auth_method not in {'email', 'username'}:
            raise ValueError('认证方式无效')
        if auth_method == 'username' and not operations_enabled:
            raise ValueError('用户名认证必须复用 Workspace 运营隔离')
        self.auth_method = auth_method
        parsed = urlsplit(origin or '')
        try:
            loopback = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname or '').is_loopback
        except ValueError:
            loopback = False
        if (not loopback or parsed.scheme not in {'http', 'https'} or parsed.username or parsed.password or
                parsed.path not in {'', '/'} or parsed.query or parsed.fragment):
            raise RuntimeError('本轮认证仅允许显式本机 loopback origin')
        if not secure and parsed.scheme != 'http':
            raise RuntimeError('非 Secure Cookie 仅允许显式 HTTP loopback 测试')
        self.db, self.origin, self.secure = db, origin.rstrip('/'), secure
        self.registration_enabled = registration_enabled
        self.client_ip_resolver = client_ip_resolver
        self.mail_sink = mail_sink if mail_sink is not None else MemoryMailSink()
        self.clock = clock or time.time
        self.settings = {**DEFAULTS, **(settings or {})}
        if any(not isinstance(v, (int, float)) or v <= 0 for v in self.settings.values()):
            raise RuntimeError('本地认证测试参数必须为正数')
        self.session_cookie = '__Host-szy_session' if secure else 'szy_session'
        self.preauth_cookie = '__Host-szy_preauth' if secure else 'szy_preauth'
        self.passwords = PasswordManager()
        self.dummy_hash = self.passwords.hash('本地哑元验证 only dummy secret 827416')
        self.operations_enabled = operations_enabled
        if operations_enabled:
            from .mail_delivery import MailDelivery
            self.mail_delivery = MailDelivery(self)

    def now(self):
        current = self.clock()
        return current.timestamp() if isinstance(current, datetime) else float(current)

    def limit(self, request, action, email=None):
        ip = (self.client_ip_resolver(request) if self.client_ip_resolver else
              request.client.host if request.client else 'unknown')
        keys = [(digest(action + ':ip:' + digest(ip)), self.settings['rate_ip_limit'])]
        if email is not None:
            keys.append((digest(action + ':email:' + digest(email)), self.settings['rate_email_limit']))
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            timestamp = self.now()
            conn.execute('DELETE FROM auth_rate_limits WHERE window_start<=?', (timestamp - self.settings['rate_window_seconds'],))
            if conn.execute('SELECT COUNT(*) FROM auth_rate_limits').fetchone()[0] + len(keys) > 10000:
                raise AuthError(429, 'rate_limited', '操作过于频繁，请稍后重试',
                                headers={'Retry-After': str(int(self.settings['rate_window_seconds']))})
            for key, maximum in keys:
                row = conn.execute('SELECT requests FROM auth_rate_limits WHERE key_hash=?', (key,)).fetchone()
                if row is not None and row['requests'] >= maximum:
                    raise AuthError(429, 'rate_limited', '操作过于频繁，请稍后重试',
                                    headers={'Retry-After': str(int(self.settings['rate_window_seconds']))})
            for key, _ in keys:
                conn.execute('''INSERT INTO auth_rate_limits(key_hash,window_start,requests) VALUES(?,?,1)
                                ON CONFLICT(key_hash) DO UPDATE SET requests=requests+1''', (key, timestamp))

    def check_origin(self, request):
        origin = request.headers.get('origin')
        if origin is None:
            referer = request.headers.get('referer', '')
            value = urlsplit(referer)
            origin = f'{value.scheme}://{value.netloc}' if value.scheme and value.netloc else None
        if origin != self.origin or request.headers.get('sec-fetch-site', 'same-origin') not in {'same-origin', 'none'}:
            fail(403, 'csrf_failed', '请求来源验证失败，请刷新页面')

    def cookie(self, response, name, value, max_age):
        response.set_cookie(name, value, max_age=int(max_age), path='/', secure=self.secure,
                            httponly=True, samesite='lax')

    def clear_cookies(self, response):
        for name in (self.session_cookie, self.preauth_cookie):
            response.delete_cookie(name, path='/', secure=self.secure, httponly=True, samesite='lax')

    def session(self, request, conn=None):
        raw = request.cookies.get(self.session_cookie, '')
        if not raw or len(raw) > 128:
            fail(401, 'authentication_required', '请先登录')
        if conn is None:
            with self.db.connect() as own:
                return self.session(request, own)
        identity_columns = 'a.username_display,a.identity_method,a.verified_at,' if self.auth_method == 'username' else ''
        row = conn.execute('''SELECT s.*,a.id AS account_id,a.email_display,''' + identity_columns + '''a.auth_epoch AS current_epoch,
                              a.status AS account_status,w.id AS workspace_id,u.status AS user_status,w.status AS workspace_status
                              FROM auth_sessions s JOIN auth_accounts a ON a.user_id=s.user_id
                              JOIN users u ON u.id=s.user_id JOIN workspaces w ON w.owner_user_id=s.user_id
                              WHERE s.token_hash=?''', (digest(raw),)).fetchone()
        timestamp = self.now()
        if (row is None or row['revoked_at'] is not None or row['auth_epoch'] != row['current_epoch'] or
                row['account_status'] != 'active' or row['user_status'] != 'active' or row['workspace_status'] != 'active' or
                timestamp >= row['absolute_expires_at'] or timestamp >= row['last_seen_at'] + self.settings['session_idle_seconds']):
            fail(401, 'authentication_required', '登录已失效，请重新登录')
        return row

    def context(self, request):
        with self.db.connect() as conn:
            row = self.session(request, conn)
            if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
                self.csrf(request, session=row, conn=conn)
            # 每次请求立即写活动时间，撤销和 epoch 仍在业务事务中二次检查。
            conn.execute('UPDATE auth_sessions SET last_seen_at=? WHERE id=? AND revoked_at IS NULL', (self.now(), row['id']))
        return TenantContext(row['user_id'], row['workspace_id'], row['id'], row['auth_epoch'],
                             self.now, self.settings['session_idle_seconds'])

    def csrf(self, request, *, session=None, conn=None):
        self.check_origin(request)
        if conn is None:
            with self.db.connect() as own:
                return self.csrf(request, session=session, conn=own)
        if session is not None:
            row = session
        else:
            raw = request.cookies.get(self.preauth_cookie, '')
            row = conn.execute('SELECT * FROM auth_preauth WHERE token_hash=?', (digest(raw),)).fetchone()
            if row is None or row['revoked_at'] is not None or self.now() >= row['expires_at']:
                fail(403, 'csrf_failed', '页面验证已失效，请刷新页面')
        supplied = request.headers.get('x-csrf-token', '')
        if not supplied or len(supplied) > 256 or not secrets.compare_digest(digest(supplied), row['csrf_hash']):
            fail(403, 'csrf_failed', '页面验证失败，请刷新页面')
        return row

    def anonymous(self, request, conn=None):
        if conn is None:
            with self.db.connect() as own:
                return self.anonymous(request, own)
        # 已登录浏览器也可发起重置等流程，绑定现有 session 的同步 token。
        if request.cookies.get(self.session_cookie):
            try:
                row = self.session(request, conn)
            except AuthError as exc:
                if exc.status != 401:
                    raise
                # 过期或损坏的会话不能把浏览器永久锁在登录页；仍要求独立、有效的 preauth CSRF。
            else:
                return self.csrf(request, session=row, conn=conn)
        return self.csrf(request, conn=conn)

    def token_attempt(self, request):
        raw = request.cookies.get(self.preauth_cookie, '')
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT id,token_attempts FROM auth_preauth WHERE token_hash=?', (digest(raw),)).fetchone()
            if row and row['token_attempts'] >= self.settings['token_attempt_limit']:
                fail(429, 'rate_limited', '验证尝试次数过多，请重新打开页面')
            if row:
                conn.execute('UPDATE auth_preauth SET token_attempts=token_attempts+1 WHERE id=?', (row['id'],))

    def check_policy(self, value):
        if value.privacy_version != POLICY_VERSION or value.terms_version != POLICY_VERSION:
            fail(422, 'invalid_input', '请确认当前本地评审版本的条款与隐私说明')

    def ensure_registration(self):
        if not self.registration_enabled:
            fail(403, 'registration_closed', '注册暂未开放')

    def issue_mail(self, email, *, kind, register=None):
        """先提交摘要任务，释放数据库锁后发送；失败撤 token，保留无业务权限的 pending 供有界重发。"""
        if self.auth_method != 'email':
            return
        if self.operations_enabled:
            return self.mail_delivery.issue(email, kind=kind, register=register)
        display, normalized = email
        token, token_id, task_id = secrets.token_urlsafe(32), uuid4().hex, uuid4().hex
        table = 'email_verification_tokens' if kind == 'verify_email' else 'password_reset_tokens'
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            timestamp = self.now()
            account = conn.execute('SELECT * FROM auth_accounts WHERE email_normalized=?', (normalized,)).fetchone()
            if kind == 'verify_email':
                if account is not None and account['status'] == 'active':
                    return
                if account is None:
                    if register is None:
                        return
                    account_id = uuid4().hex
                    conn.execute('''INSERT INTO auth_accounts(id,email_display,email_normalized,status,privacy_version,terms_version,created_at,updated_at)
                                    VALUES(?,?,?,'pending_verification',?,?,?,?)''',
                                 (account_id, display, normalized, register.privacy_version, register.terms_version, timestamp, timestamp))
                else:
                    account_id = account['id']
            else:
                if account is None or account['status'] != 'active':
                    return
                active = conn.execute('''SELECT 1 FROM users u JOIN workspaces w ON w.owner_user_id=u.id
                                         WHERE u.id=? AND u.status='active' AND w.status='active' ''', (account['user_id'],)).fetchone()
                if active is None:
                    return
                account_id = account['id']
            conn.execute(f'UPDATE {table} SET revoked_at=? WHERE account_id=? AND used_at IS NULL AND revoked_at IS NULL', (timestamp, account_id))
            expires = timestamp + self.settings['verification_seconds' if kind == 'verify_email' else 'reset_seconds']
            conn.execute(f'INSERT INTO {table}(id,account_id,token_hash,created_at,expires_at) VALUES(?,?,?,?,?)',
                         (token_id, account_id, digest(token), timestamp, expires))
            conn.execute('''INSERT INTO auth_mail_tasks(id,account_id,kind,token_id,status,attempts,created_at,updated_at)
                            VALUES(?,?,?,?,'prepared',1,?,?)''', (task_id, account_id, kind, token_id, timestamp, timestamp))
        path = '/auth/verify-email' if kind == 'verify_email' else '/auth/reset-password'
        try:
            self.mail_sink.send({'kind': kind, 'to': display, 'token': token,
                                 'link': self.origin + path + '#token=' + token})
            with self.db.connect() as conn:
                conn.execute("UPDATE auth_mail_tasks SET status='sent',updated_at=? WHERE id=?", (self.now(), task_id))
        except Exception:
            with self.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute(f'UPDATE {table} SET revoked_at=? WHERE id=? AND used_at IS NULL', (self.now(), token_id))
                conn.execute("UPDATE auth_mail_tasks SET status='failed',updated_at=? WHERE id=?", (self.now(), task_id))
            # 对存在与不存在邮箱始终使用相同公开响应；私有任务可供本地故障检查。
            return

    def notify_password_changed(self, user_id):
        if self.auth_method != 'email':
            return
        if self.operations_enabled:
            return self.mail_delivery.notify(user_id)
        timestamp, task_id = self.now(), uuid4().hex
        with self.db.connect() as conn:
            account = conn.execute('SELECT id,email_display FROM auth_accounts WHERE user_id=?', (user_id,)).fetchone()
            conn.execute('''INSERT INTO auth_mail_tasks(id,account_id,kind,status,attempts,created_at,updated_at)
                            VALUES(?,?,'password_changed','prepared',1,?,?)''', (task_id, account['id'], timestamp, timestamp))
        try:
            self.mail_sink.send({'kind': 'password_changed', 'to': account['email_display'],
                                 'link': self.origin + '/auth/login'})
            status = 'sent'
        except Exception:
            status = 'failed'
        with self.db.connect() as conn:
            conn.execute('UPDATE auth_mail_tasks SET status=?,updated_at=? WHERE id=?', (status, self.now(), task_id))

    def result(self, row, raw):
        user = {'id': row['user_id'], 'email': row['email_display'], 'email_verified': True}
        if self.auth_method == 'username':
            user.update(username=row['username_display'], identity_method=row['identity_method'],
                        email_verified=row['identity_method'] == 'email' and row['verified_at'] is not None)
        return {'user': user,
                'workspace': {'id': row['workspace_id']}, 'scope': 'full',
                'session_expires_at': datetime.fromtimestamp(row['absolute_expires_at'], timezone.utc).isoformat(),
                'csrf_token': csrf_for(raw)}

    def revoke_all(self, conn, user_id, timestamp):
        conn.execute('UPDATE auth_accounts SET auth_epoch=auth_epoch+1,updated_at=? WHERE user_id=?', (timestamp, user_id))
        conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL', (timestamp, user_id))
        conn.execute("UPDATE workspace_tasks SET status='cancelled',updated_at=? WHERE user_id=? AND status IN ('queued','running')",
                     (datetime.fromtimestamp(timestamp, timezone.utc).isoformat(), user_id))
        if self.operations_enabled:
            conn.execute("UPDATE account_exports SET status='cancelled',updated_at=?,error_code='sessions_revoked' WHERE user_id=? AND status IN ('queued','running')", (datetime.fromtimestamp(timestamp, timezone.utc).isoformat(), user_id))
            conn.execute('''UPDATE password_reset_tokens SET revoked_at=? WHERE account_id IN
                            (SELECT id FROM auth_accounts WHERE user_id=?) AND used_at IS NULL AND revoked_at IS NULL''', (timestamp, user_id))
            conn.execute("UPDATE auth_mail_delivery SET status='superseded',lease_until=NULL,updated_at=? WHERE task_id IN (SELECT t.id FROM auth_mail_tasks t JOIN auth_accounts a ON a.id=t.account_id WHERE a.user_id=? AND t.kind='password_reset') AND status!='sent'", (timestamp, user_id))


def install_auth(app, service):
    router = APIRouter(prefix='/api/auth')

    @app.exception_handler(AuthError)
    async def auth_error(request, exc):
        return JSONResponse(status_code=exc.status, content={'error': {'code': exc.code, 'message': exc.message,
                                                                     'request_id': uuid4().hex}},
                            headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', **exc.headers})

    @router.get('/csrf')
    def csrf(request: Request, response: Response):
        service.limit(request, 'csrf')
        # 明确跨站 GET 不创建 preauth；无 Origin 的顶层同源初始加载允许。
        if request.headers.get('origin') is not None or request.headers.get('sec-fetch-site') == 'cross-site':
            service.check_origin(request)
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
        raw_session = request.cookies.get(service.session_cookie)
        if raw_session:
            try:
                service.session(request)
                return {'csrf_token': csrf_for(raw_session), 'authenticated': True}
            except AuthError:
                service.clear_cookies(response)
        raw = request.cookies.get(service.preauth_cookie, '')
        with service.db.connect() as conn:
            row = conn.execute('SELECT * FROM auth_preauth WHERE token_hash=?', (digest(raw),)).fetchone()
            if row is None or row['revoked_at'] is not None or service.now() >= row['expires_at']:
                raw = secrets.token_urlsafe(32)
                conn.execute('INSERT INTO auth_preauth(id,token_hash,csrf_hash,created_at,expires_at) VALUES(?,?,?,?,?)',
                             (uuid4().hex, digest(raw), digest(csrf_for(raw)), service.now(), service.now() + service.settings['preauth_seconds']))
            service.cookie(response, service.preauth_cookie, raw, service.settings['preauth_seconds'])
        return {'csrf_token': csrf_for(raw), 'authenticated': False}

    @router.post('/register', status_code=202)
    def register(value: RegisterInput, request: Request):
        service.anonymous(request)
        service.ensure_registration()
        service.check_policy(value)
        email = normalize_email(value.email)
        service.limit(request, 'mail', email[1])
        service.passwords.verify(service.dummy_hash, 'uniform local mail request')
        service.issue_mail(email, kind='verify_email', register=value)
        return {'message': '如符合条件，验证邮件将发送'}

    @router.post('/verification/resend', status_code=202)
    def resend(value: EmailInput, request: Request):
        service.anonymous(request)
        service.ensure_registration()
        email = normalize_email(value.email)
        service.limit(request, 'mail', email[1])
        service.passwords.verify(service.dummy_hash, 'uniform local mail request')
        service.issue_mail(email, kind='verify_email')
        return {'message': '如符合条件，验证邮件将发送'}

    @router.post('/verify-email')
    def verify(value: VerifyInput, request: Request):
        service.anonymous(request)
        service.ensure_registration()
        service.check_policy(value)
        service.limit(request, 'verify')
        service.token_attempt(request)
        PasswordManager.validate(value.new_password)
        encoded = service.passwords.hash(value.new_password)
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            # KDF 与 SQLite 写锁等待可能很久，不能复用等待前的令牌时效/CSRF 判断。
            service.anonymous(request, conn)
            service.ensure_registration()
            timestamp = service.now()
            row = conn.execute('''SELECT t.id,t.account_id FROM email_verification_tokens t JOIN auth_accounts a ON a.id=t.account_id
                                  WHERE t.token_hash=? AND t.used_at IS NULL AND t.revoked_at IS NULL AND t.expires_at>?
                                  AND EXISTS(SELECT 1 FROM auth_mail_tasks m WHERE m.token_id=t.id AND m.status='sent')
                                  AND a.status='pending_verification' ''', (digest(value.token), timestamp)).fetchone()
            if row is None:
                fail(400, 'token_invalid_or_expired', '验证链接无效或已过期')
            user_id, workspace_id = uuid4().hex, uuid4().hex
            provision_workspace(conn, user_id, workspace_id)
            conn.execute('''UPDATE auth_accounts SET user_id=?,status='active',password_hash=?,verified_at=?,privacy_version=?,terms_version=?,updated_at=?
                            WHERE id=? AND status='pending_verification' ''',
                         (user_id, encoded, timestamp, value.privacy_version, value.terms_version, timestamp, row['account_id']))
            conn.execute('UPDATE email_verification_tokens SET used_at=? WHERE id=? AND used_at IS NULL', (timestamp, row['id']))
            conn.execute('UPDATE email_verification_tokens SET revoked_at=? WHERE account_id=? AND id!=? AND used_at IS NULL',
                         (timestamp, row['account_id'], row['id']))
        return {'verified': True, 'next': 'login'}

    @router.post('/login')
    def login(value: LoginInput, request: Request, response: Response):
        service.anonymous(request)
        email = normalize_email(value.email)
        service.limit(request, 'login', email[1])
        with service.db.connect() as conn:
            account = conn.execute('SELECT * FROM auth_accounts WHERE email_normalized=?', (email[1],)).fetchone()
        encoded = account['password_hash'] if account is not None and account['password_hash'] else service.dummy_hash
        valid = service.passwords.verify(encoded, value.password)
        if not valid or account is None or account['status'] != 'active':
            fail(401, 'invalid_credentials', '邮箱或密码不正确')
        upgraded = service.passwords.hash(value.password) if service.passwords.hasher.check_needs_rehash(encoded) else None
        raw, session_id = secrets.token_urlsafe(32), uuid4().hex
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            service.anonymous(request, conn)
            timestamp = service.now()
            current = conn.execute('SELECT * FROM auth_accounts WHERE id=?', (account['id'],)).fetchone()
            if current['password_hash'] != encoded or current['status'] != 'active':
                fail(401, 'invalid_credentials', '邮箱或密码不正确')
            owner = conn.execute('''SELECT w.id FROM workspaces w JOIN users u ON u.id=w.owner_user_id
                                    WHERE w.owner_user_id=? AND w.status='active' AND u.status='active' ''', (current['user_id'],)).fetchone()
            if owner is None:
                fail(401, 'invalid_credentials', '邮箱或密码不正确')
            old = request.cookies.get(service.session_cookie)
            if old:
                conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL', (timestamp, digest(old)))
            pre = request.cookies.get(service.preauth_cookie, '')
            conn.execute('UPDATE auth_preauth SET revoked_at=? WHERE token_hash=?', (timestamp, digest(pre)))
            conn.execute('''INSERT INTO auth_sessions(id,token_hash,user_id,csrf_hash,created_at,last_seen_at,absolute_expires_at,auth_epoch,scope,reauthenticated_at)
                            VALUES(?,?,?,?,?,?,?,?,'full',?)''',
                         (session_id, digest(raw), current['user_id'], digest(csrf_for(raw)), timestamp, timestamp,
                          timestamp + service.settings['session_absolute_seconds'], current['auth_epoch'], timestamp))
            if upgraded is not None:
                conn.execute('UPDATE auth_accounts SET password_hash=? WHERE id=? AND password_hash=?', (upgraded, current['id'], encoded))
            row = conn.execute('''SELECT s.*,a.email_display,w.id AS workspace_id FROM auth_sessions s
                                  JOIN auth_accounts a ON a.user_id=s.user_id JOIN workspaces w ON w.owner_user_id=s.user_id WHERE s.id=?''',
                               (session_id,)).fetchone()
        service.cookie(response, service.session_cookie, raw, service.settings['session_absolute_seconds'])
        response.delete_cookie(service.preauth_cookie, path='/', secure=service.secure, httponly=True, samesite='lax')
        response.headers['Cache-Control'] = 'no-store'
        return service.result(row, raw)

    @router.get('/me')
    def me(request: Request, response: Response):
        context = service.context(request)
        row = service.session(request)
        response.headers['Cache-Control'] = 'no-store'
        return service.result(row, request.cookies[service.session_cookie])

    @router.post('/logout', status_code=204)
    def logout(request: Request):
        # 过期 Cookie 仍须持有对应同步 CSRF，允许幂等退出但不接受跨站强制退出。
        service.check_origin(request)
        raw = request.cookies.get(service.session_cookie, '')
        if not raw or not secrets.compare_digest(digest(request.headers.get('x-csrf-token', '')), digest(csrf_for(raw))):
            fail(403, 'csrf_failed', '页面验证失败，请刷新页面')
        with service.db.connect() as conn:
            conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL', (service.now(), digest(raw)))
        response = Response(status_code=204, headers={'Cache-Control': 'no-store'})
        service.clear_cookies(response)
        return response

    @router.post('/password/forgot', status_code=202)
    def forgot(value: EmailInput, request: Request):
        service.anonymous(request)
        email = normalize_email(value.email)
        service.limit(request, 'mail', email[1])
        service.passwords.verify(service.dummy_hash, 'uniform local mail request')
        service.issue_mail(email, kind='password_reset')
        return {'message': '如符合条件，重置邮件将发送'}

    @router.post('/password/reset', status_code=204)
    def reset(value: ResetInput, request: Request):
        service.anonymous(request)
        service.limit(request, 'reset')
        service.token_attempt(request)
        PasswordManager.validate(value.new_password)
        encoded = service.passwords.hash(value.new_password)
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            service.anonymous(request, conn)
            timestamp = service.now()
            row = conn.execute('''SELECT t.id,t.account_id,a.user_id FROM password_reset_tokens t
                                  JOIN auth_accounts a ON a.id=t.account_id JOIN users u ON u.id=a.user_id
                                  JOIN workspaces w ON w.owner_user_id=u.id WHERE t.token_hash=? AND t.used_at IS NULL
                                  AND t.revoked_at IS NULL AND t.expires_at>? AND a.status='active' AND u.status='active' AND w.status='active'
                                  AND EXISTS(SELECT 1 FROM auth_mail_tasks m WHERE m.token_id=t.id AND m.status='sent') ''',
                               (digest(value.token), timestamp)).fetchone()
            if row is None:
                fail(400, 'token_invalid_or_expired', '重置链接无效或已过期')
            conn.execute('UPDATE auth_accounts SET password_hash=?,updated_at=? WHERE id=?', (encoded, timestamp, row['account_id']))
            conn.execute('UPDATE password_reset_tokens SET used_at=? WHERE id=?', (timestamp, row['id']))
            conn.execute('UPDATE password_reset_tokens SET revoked_at=? WHERE account_id=? AND id!=? AND used_at IS NULL',
                         (timestamp, row['account_id'], row['id']))
            service.revoke_all(conn, row['user_id'], timestamp)
        try:
            service.notify_password_changed(row['user_id'])
        except sqlite3.Error:
            pass  # 密码及撤会话已成功提交，通知故障不能把安全操作回滚。
        return Response(status_code=204, headers={'Cache-Control': 'no-store'})

    @router.get('/sessions')
    def sessions(request: Request, response: Response):
        row = service.session(request)
        with service.db.connect() as conn:
            rows = conn.execute('''SELECT id,created_at,last_seen_at,absolute_expires_at,device_label FROM auth_sessions
                                   WHERE user_id=? AND revoked_at IS NULL AND absolute_expires_at>? AND last_seen_at>?''',
                                (row['user_id'], service.now(), service.now() - service.settings['session_idle_seconds'])).fetchall()
        response.headers['Cache-Control'] = 'no-store'
        return [{'id': item['id'], 'created_at': item['created_at'], 'last_seen_at': item['last_seen_at'],
                 'current': item['id'] == row['id'], 'device_label': item['device_label']} for item in rows]

    @router.delete('/sessions/{session_id}', status_code=204)
    def revoke_session(session_id: str, request: Request):
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = service.session(request, conn)
            service.csrf(request, session=row, conn=conn)
            target = conn.execute('SELECT id FROM auth_sessions WHERE id=? AND user_id=?', (session_id, row['user_id'])).fetchone()
            if target is None:
                fail(404, 'not_found', '内容不存在或尚未开放')
            conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE id=?', (service.now(), session_id))
        response = Response(status_code=204, headers={'Cache-Control': 'no-store'})
        if session_id == row['id']:
            service.clear_cookies(response)
        return response

    @router.post('/reauthenticate', status_code=204)
    def reauthenticate(value: PasswordInput, request: Request):
        row = service.session(request)
        service.csrf(request, session=row)
        service.limit(request, 'reauthenticate', row['user_id'])
        with service.db.connect() as conn:
            account = conn.execute('SELECT password_hash FROM auth_accounts WHERE user_id=?', (row['user_id'],)).fetchone()
        if not service.passwords.verify(account['password_hash'], value.password):
            fail(401, 'invalid_credentials', '密码不正确')
        with service.db.connect() as conn:
            service.session(request, conn)
            conn.execute('UPDATE auth_sessions SET reauthenticated_at=? WHERE id=?', (service.now(), row['id']))
        return Response(status_code=204)

    @router.post('/logout-all', status_code=204)
    def logout_all(request: Request):
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = service.session(request, conn)
            service.csrf(request, session=row, conn=conn)
            if row['reauthenticated_at'] is None or row['reauthenticated_at'] + service.settings['reauth_seconds'] < service.now():
                fail(403, 'reauthentication_required', '请重新验证当前密码')
            service.revoke_all(conn, row['user_id'], service.now())
        response = Response(status_code=204, headers={'Cache-Control': 'no-store'})
        service.clear_cookies(response)
        return response

    @router.post('/password/change', status_code=204)
    def change(value: ChangeInput, request: Request):
        row = service.session(request)
        service.csrf(request, session=row)
        service.limit(request, 'change', row['user_id'])
        PasswordManager.validate(value.new_password)
        with service.db.connect() as conn:
            encoded = conn.execute('SELECT password_hash FROM auth_accounts WHERE user_id=?', (row['user_id'],)).fetchone()['password_hash']
        if not service.passwords.verify(encoded, value.current_password):
            fail(401, 'invalid_credentials', '密码不正确')
        new_hash = service.passwords.hash(value.new_password)
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            service.session(request, conn)
            if conn.execute('SELECT password_hash FROM auth_accounts WHERE user_id=?', (row['user_id'],)).fetchone()['password_hash'] != encoded:
                fail(401, 'invalid_credentials', '密码不正确')
            conn.execute('UPDATE auth_accounts SET password_hash=?,updated_at=? WHERE user_id=?', (new_hash, service.now(), row['user_id']))
            service.revoke_all(conn, row['user_id'], service.now())
        try:
            service.notify_password_changed(row['user_id'])
        except sqlite3.Error:
            pass
        response = Response(status_code=204, headers={'Cache-Control': 'no-store'})
        service.clear_cookies(response)
        return response

    if service.auth_method == 'username':
        email_routes = {'/api/auth/register', '/api/auth/login', '/api/auth/verification/resend',
                        '/api/auth/verify-email', '/api/auth/password/forgot', '/api/auth/password/reset'}
        router.routes[:] = [route for route in router.routes if route.path not in email_routes]
    app.include_router(router)
    if service.auth_method == 'username':
        from .username_auth import install_username_auth
        install_username_auth(app, service)
