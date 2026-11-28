"""用户名注册即登录与一次性恢复码；不引入邮箱或第二套业务身份。"""
from datetime import datetime, timezone
import hashlib
import secrets
import sqlite3
import unicodedata
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from pydantic import Field

from .auth import StrictInput, PasswordManager, POLICY_VERSION, csrf_for, digest, fail
from .db import provision_workspace


def normalize_username(value):
    if not isinstance(value, str):
        fail(422, 'invalid_username', '用户名需为 3–32 个字母、数字、下划线或短横线')
    display = unicodedata.normalize('NFKC', value)
    if not 3 <= len(display) <= 32 or any(not (c.isalnum() or c in '_-') for c in display):
        fail(422, 'invalid_username', '用户名需为 3–32 个字母、数字、下划线或短横线')
    return display, unicodedata.normalize('NFKC', display.casefold())


def recovery_digest(value):
    return hashlib.sha256(('username-recovery-v1:' + value).encode('utf-8')).hexdigest()


def new_recovery(conn, account_id, timestamp):
    """256 bit 随机原文仅返回内存；代码在撤销/使用前长期有效，无猜测保留政策。"""
    raw = secrets.token_urlsafe(32)
    conn.execute('UPDATE auth_recovery_codes SET revoked_at=? WHERE account_id=? AND used_at IS NULL AND revoked_at IS NULL',
                 (timestamp, account_id))
    conn.execute('INSERT INTO auth_recovery_codes(id,account_id,code_hash,created_at) VALUES(?,?,?,?)',
                 (uuid4().hex, account_id, recovery_digest(raw), timestamp))
    return raw


def active_owner(conn, account):
    if account is None or account['status'] != 'active' or account['identity_method'] != 'username':
        return None
    return conn.execute("""SELECT w.id FROM workspaces w JOIN users u ON u.id=w.owner_user_id
                           WHERE w.owner_user_id=? AND w.status='active' AND u.status='active'""",
                        (account['user_id'],)).fetchone()


def start_session(conn, service, request, account, workspace_id, raw, timestamp):
    old = request.cookies.get(service.session_cookie)
    if old:
        conn.execute('UPDATE auth_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL',
                     (timestamp, digest(old)))
    pre = request.cookies.get(service.preauth_cookie, '')
    conn.execute('UPDATE auth_preauth SET revoked_at=? WHERE token_hash=?', (timestamp, digest(pre)))
    session_id = uuid4().hex
    conn.execute("""INSERT INTO auth_sessions(id,token_hash,user_id,csrf_hash,created_at,last_seen_at,absolute_expires_at,auth_epoch,scope,reauthenticated_at)
                    VALUES(?,?,?,?,?,?,?,?,'full',?)""",
                 (session_id, digest(raw), account['user_id'], digest(csrf_for(raw)), timestamp, timestamp,
                  timestamp + service.settings['session_absolute_seconds'], account['auth_epoch'], timestamp))
    return conn.execute('''SELECT s.*,a.email_display,a.username_display,a.identity_method,a.verified_at,
                            w.id AS workspace_id FROM auth_sessions s JOIN auth_accounts a ON a.user_id=s.user_id
                            JOIN workspaces w ON w.owner_user_id=s.user_id WHERE s.id=? AND w.id=?''',
                         (session_id, workspace_id)).fetchone()


def session_response(service, response, row, raw):
    service.cookie(response, service.session_cookie, raw, service.settings['session_absolute_seconds'])
    response.delete_cookie(service.preauth_cookie, path='/', secure=service.secure, httponly=True, samesite='lax')
    response.headers.update({'Cache-Control':'no-store', 'Referrer-Policy':'no-referrer'})
    return service.result(row, raw)


def confirm_password(password, confirmation):
    if password != confirmation:
        fail(422, 'password_confirmation_mismatch', '两次输入的密码不一致')
    PasswordManager.validate(password)


class UsernameRegisterInput(StrictInput):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(max_length=512)
    confirm_password: str = Field(max_length=512)
    privacy_version: str = POLICY_VERSION
    terms_version: str = POLICY_VERSION


class UsernameLoginInput(StrictInput):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(max_length=512)


class RecoveryResetInput(StrictInput):
    username: str = Field(min_length=1, max_length=128)
    recovery_code: str = Field(min_length=1, max_length=256)
    new_password: str = Field(max_length=512)
    confirm_password: str = Field(max_length=512)


class RecoveryRotateInput(StrictInput):
    password: str = Field(max_length=512)


def install_username_auth(app, service):
    router = APIRouter(prefix='/api/auth')

    @router.post('/register', status_code=201)
    def register(value: UsernameRegisterInput, request: Request, response: Response):
        service.anonymous(request)
        service.ensure_registration()
        service.check_policy(value)
        display, normalized = normalize_username(value.username)
        service.limit(request, 'username_register', normalized)
        confirm_password(value.password, value.confirm_password)
        encoded = service.passwords.hash(value.password)
        raw, account_id, user_id, workspace_id = secrets.token_urlsafe(32), uuid4().hex, uuid4().hex, uuid4().hex
        try:
            with service.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                service.anonymous(request, conn)
                service.ensure_registration()
                timestamp = service.now()
                if conn.execute('SELECT 1 FROM auth_accounts WHERE username_normalized=?', (normalized,)).fetchone():
                    fail(409, 'username_unavailable', '该用户名不可用，请换一个')
                provision_workspace(conn, user_id, workspace_id, datetime.fromtimestamp(timestamp, timezone.utc).isoformat())
                conn.execute("""INSERT INTO auth_accounts(id,user_id,username_display,username_normalized,identity_method,status,
                                password_hash,privacy_version,terms_version,created_at,updated_at)
                                VALUES(?,?,?,?,'username','active',?,?,?,?,?)""",
                             (account_id,user_id,display,normalized,encoded,value.privacy_version,value.terms_version,timestamp,timestamp))
                recovery = new_recovery(conn, account_id, timestamp)
                account = conn.execute('SELECT * FROM auth_accounts WHERE id=?', (account_id,)).fetchone()
                row = start_session(conn, service, request, account, workspace_id, raw, timestamp)
        except sqlite3.IntegrityError:
            # 原子事务确保错误不留下孤儿用户/Workspace 或可用恢复码。
            fail(409, 'username_unavailable', '该用户名不可用，请换一个')
        return {**session_response(service, response, row, raw), 'recovery_code':recovery}

    @router.post('/login')
    def login(value: UsernameLoginInput, request: Request, response: Response):
        service.anonymous(request)
        _, normalized = normalize_username(value.username)
        service.limit(request, 'username_login', normalized)
        with service.db.connect() as conn:
            account = conn.execute("SELECT * FROM auth_accounts WHERE username_normalized=? AND identity_method='username'", (normalized,)).fetchone()
        encoded = account['password_hash'] if account is not None else service.dummy_hash
        valid = service.passwords.verify(encoded, value.password)
        if not valid or account is None:
            fail(401, 'invalid_credentials', '用户名或密码不正确')
        upgraded = service.passwords.hash(value.password) if service.passwords.hasher.check_needs_rehash(encoded) else None
        raw = secrets.token_urlsafe(32)
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            service.anonymous(request, conn)
            timestamp = service.now()
            current = conn.execute('SELECT * FROM auth_accounts WHERE id=?', (account['id'],)).fetchone()
            owner = active_owner(conn, current)
            if owner is None or current['password_hash'] != encoded:
                fail(401, 'invalid_credentials', '用户名或密码不正确')
            row = start_session(conn, service, request, current, owner['id'], raw, timestamp)
            if upgraded is not None:
                conn.execute('UPDATE auth_accounts SET password_hash=? WHERE id=? AND password_hash=?', (upgraded,current['id'],encoded))
        return session_response(service, response, row, raw)

    @router.post('/recovery/reset')
    def recover(value: RecoveryResetInput, request: Request, response: Response):
        service.anonymous(request)
        _, normalized = normalize_username(value.username)
        service.limit(request, 'username_recovery', normalized)
        service.token_attempt(request)
        confirm_password(value.new_password, value.confirm_password)
        # 有效/无效用户名均承担相同的 KDF；恢复码比对只在写锁内进行，防止并发消费。
        encoded = service.passwords.hash(value.new_password)
        try:
            code_hash = recovery_digest(value.recovery_code)
        except UnicodeError:
            code_hash = recovery_digest('invalid-recovery-code')
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            service.anonymous(request, conn)
            timestamp = service.now()
            account = conn.execute("SELECT * FROM auth_accounts WHERE username_normalized=? AND identity_method='username'", (normalized,)).fetchone()
            owner = active_owner(conn, account)
            code = conn.execute('''SELECT * FROM auth_recovery_codes WHERE account_id=? AND code_hash=?
                                   AND used_at IS NULL AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)''',
                                (account['id'] if account else '', code_hash, timestamp)).fetchone()
            if owner is None or code is None:
                fail(401, 'invalid_recovery', '用户名或恢复码不正确，或账号当前不可恢复')
            conn.execute('UPDATE auth_recovery_codes SET used_at=? WHERE id=? AND used_at IS NULL AND revoked_at IS NULL', (timestamp,code['id']))
            conn.execute('UPDATE auth_accounts SET password_hash=?,updated_at=? WHERE id=?', (encoded,timestamp,account['id']))
            service.revoke_all(conn, account['user_id'], timestamp)
            recovery = new_recovery(conn, account['id'], timestamp)
        service.clear_cookies(response)
        response.headers.update({'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
        return {'recovery_code':recovery, 'next':'login'}

    @router.post('/recovery/rotate')
    def rotate(value: RecoveryRotateInput, request: Request, response: Response):
        row = service.session(request)
        service.csrf(request, session=row)
        service.limit(request, 'username_recovery_rotate', row['user_id'])
        with service.db.connect() as conn:
            account = conn.execute('SELECT * FROM auth_accounts WHERE user_id=?', (row['user_id'],)).fetchone()
        if (account['identity_method'] != 'username' or
                not service.passwords.verify(account['password_hash'], value.password)):
            fail(401, 'invalid_credentials', '密码不正确')
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = service.session(request, conn)
            service.csrf(request, session=current, conn=conn)
            account_now = conn.execute('SELECT * FROM auth_accounts WHERE id=?', (account['id'],)).fetchone()
            if active_owner(conn, account_now) is None or account_now['password_hash'] != account['password_hash']:
                fail(401, 'invalid_credentials', '密码不正确')
            recovery = new_recovery(conn, account['id'], service.now())
        response.headers.update({'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
        return {'recovery_code':recovery}

    app.include_router(router)
