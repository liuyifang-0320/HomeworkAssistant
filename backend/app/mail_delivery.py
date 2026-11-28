"""可注入 SMTP 与不持久化明文令牌的邮件任务恢复。网络仍仅允许 loopback。"""
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import parseaddr
import ipaddress
import secrets
import smtplib
import ssl
import math
from urllib.parse import urlsplit
from uuid import uuid4


MAIL_ERROR_CODES = frozenset({'delivery_failed', 'transport_disabled', 'delivery_timeout',
                             'tls_failed', 'authentication_failed', 'rate_limited',
                             'quota_exceeded', 'recipient_rejected', 'provider_unavailable',
                             'provider_rejected', 'invalid_response', 'invalid_message'})


class MailDeliveryError(Exception):
    """仅允许固定错误码；不携带供应商正文、凭据、地址或邮件链接。"""
    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in MAIL_ERROR_CODES else 'delivery_failed'
        super().__init__(self.code)


def mail_content(message):
    from .auth import normalize_email
    titles = {'verify_email': '验证收作业助手邮箱', 'password_reset': '重置收作业助手密码',
              'password_changed': '收作业助手密码已变更'}
    if not isinstance(message, dict) or message.get('kind') not in titles:
        raise MailDeliveryError('invalid_message')
    recipient, link = message.get('to'), message.get('link')
    try:
        normalize_email(recipient)
        if not isinstance(recipient, str) or any(c in recipient for c in '\r\n'):
            raise ValueError()
        if not isinstance(link, str) or not 1 <= len(link) <= 2048 or any(c in link for c in '\r\n'):
            raise ValueError()
        parsed = urlsplit(link)
        loopback = parsed.hostname == 'localhost'
        if not loopback:
            try:
                loopback = ipaddress.ip_address(parsed.hostname or '').is_loopback
            except ValueError:
                pass
        if (not parsed.hostname or parsed.username or parsed.password or
                not (parsed.scheme == 'https' or parsed.scheme == 'http' and loopback)):
            raise ValueError()
    except Exception:
        raise MailDeliveryError('invalid_message') from None
    title = titles[message['kind']]
    return recipient, title, title + '\n\n' + link + '\n\n如非本人操作，请忽略。'


@dataclass(frozen=True)
class SMTPConfig:
    host: str
    port: int
    sender: str
    domain_verified: bool = False
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    starttls: bool = True
    timeout: float = 5
    local_test: bool = True
    implicit_tls: bool = False

    def validate(self):
        from .auth import normalize_email
        if any(c in self.sender for c in '\r\n') or parseaddr(self.sender)[1] != self.sender:
            raise ValueError('发件地址必须为单一邮箱')
        normalize_email(self.sender)
        if any(not isinstance(v, bool) for v in (self.domain_verified, self.starttls, self.local_test, self.implicit_tls)):
            raise ValueError('SMTP 开关须为布尔值')
        if any(v is not None and (not isinstance(v, str) or not 1 <= len(v) <= 1024) for v in (self.username, self.password)):
            raise ValueError('SMTP 凭证格式无效')
        if (not isinstance(self.port, int) or isinstance(self.port, bool) or not 1 <= self.port <= 65535 or
                not isinstance(self.timeout, (int, float)) or isinstance(self.timeout, bool) or
                not math.isfinite(self.timeout) or not 0 < self.timeout <= 30):
            raise ValueError('SMTP 端口或超时无效')
        try:
            loopback = self.host == 'localhost' or ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            loopback = False
        # 即使调用者提供真实凭证，本阶段适配器仍拒绝非本机服务端。
        if not self.local_test or not loopback:
            raise ValueError('Stage05F 只允许 loopback 虚拟 SMTP')
        if self.starttls and self.implicit_tls:
            raise ValueError('SMTP TLS 模式只能选择一种')
        if bool(self.username) != bool(self.password) or (self.username and not (self.starttls or self.implicit_tls)):
            raise ValueError('凭证须成对且必须启用 TLS')
        if self.username and not self.domain_verified:
            raise ValueError('使用凭证前必须有发件域名验证证明')
        return self


class SMTPMailSink:
    """生产形态适配接口，阶段门禁仍限本机；凭证由部署秘密存储注入，不写数据库/报告。"""
    def __init__(self, config: SMTPConfig, *, smtp_factory=None):
        self.config = config.validate()
        self.smtp_factory = smtp_factory or (smtplib.SMTP_SSL if config.implicit_tls else smtplib.SMTP)

    def send(self, message):
        recipient, title, text = mail_content(message)
        mail = EmailMessage()
        mail['From'], mail['To'], mail['Subject'] = self.config.sender, recipient, title
        mail.set_content(text)
        options = {'timeout': self.config.timeout}
        if self.config.implicit_tls:
            options['context'] = ssl.create_default_context()
        try:
            with self.smtp_factory(self.config.host, self.config.port, **options) as smtp:
                smtp.ehlo()
                if self.config.starttls:
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.ehlo()
                if self.config.username:
                    smtp.login(self.config.username, self.config.password)
                if smtp.send_message(mail):
                    raise MailDeliveryError('recipient_rejected')
        except MailDeliveryError:
            raise
        except (ssl.SSLError, smtplib.SMTPNotSupportedError):
            raise MailDeliveryError('tls_failed') from None
        except TimeoutError:
            raise MailDeliveryError('delivery_timeout') from None
        except smtplib.SMTPAuthenticationError:
            raise MailDeliveryError('authentication_failed') from None
        except smtplib.SMTPRecipientsRefused:
            raise MailDeliveryError('recipient_rejected') from None
        except smtplib.SMTPResponseException as error:
            code = ('quota_exceeded' if error.smtp_code == 452 else 'rate_limited' if error.smtp_code == 421
                    else 'provider_unavailable' if 400 <= error.smtp_code < 500 else 'provider_rejected')
            raise MailDeliveryError(code) from None
        except Exception:
            raise MailDeliveryError('delivery_failed') from None


class MailDelivery:
    """DB 仅摘要和投递元数据。重试/重启先撤销旧 secret，再生成新 secret；最多三次。"""
    def __init__(self, service):
        self.service = service

    def _eligible(self, conn, account, kind):
        if getattr(self.service, 'auth_method', 'email') != 'email':
            return False
        if kind == 'verify_email':
            return account['status'] == 'pending_verification' and self.service.registration_enabled
        if account['status'] != 'active' or not account['user_id']:
            return False
        return conn.execute("SELECT 1 FROM workspaces w JOIN users u ON u.id=w.owner_user_id WHERE u.id=? AND u.status='active' AND w.status='active'", (account['user_id'],)).fetchone() is not None

    def deliver(self, task_id, message):
        service = self.service
        table = 'email_verification_tokens' if message['kind'] == 'verify_email' else 'password_reset_tokens'
        try:
            service.mail_sink.send(message)
            with service.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                task = conn.execute('SELECT * FROM auth_mail_tasks WHERE id=?', (task_id,)).fetchone()
                if task['kind'] != 'password_changed':
                    from .auth import digest
                    current_token = conn.execute(f'SELECT token_hash FROM {table} WHERE id=?', (task['token_id'],)).fetchone()
                    if current_token is None or current_token['token_hash'] != digest(message['token']):
                        return  # 租约已被恢复进程换代；旧发送者不得确认新 secret。
                account = conn.execute('SELECT * FROM auth_accounts WHERE id=?', (task['account_id'],)).fetchone()
                eligible = self._eligible(conn, account, task['kind'])
                valid = task['kind'] == 'password_changed' or conn.execute(f'SELECT 1 FROM {table} WHERE id=? AND revoked_at IS NULL AND used_at IS NULL AND expires_at>?', (task['token_id'], service.now())).fetchone()
                if task['status'] != 'prepared' or not eligible or not valid:
                    conn.execute("UPDATE auth_mail_delivery SET status='superseded',lease_until=NULL,updated_at=? WHERE task_id=?", (service.now(), task_id))
                    return
                conn.execute("UPDATE auth_mail_tasks SET status='sent',updated_at=? WHERE id=?", (service.now(), task_id))
                conn.execute("UPDATE auth_mail_delivery SET status='sent',lease_until=NULL,last_error_code=NULL,updated_at=? WHERE task_id=?", (service.now(), task_id))
        except Exception as error:
            error_code = error.code if isinstance(error, MailDeliveryError) and error.code in MAIL_ERROR_CODES else 'delivery_failed'
            with service.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                task = conn.execute('SELECT * FROM auth_mail_tasks WHERE id=?', (task_id,)).fetchone()
                if task is None or task['status'] == 'sent':
                    return
                if task['kind'] != 'password_changed':
                    from .auth import digest
                    current_token = conn.execute(f'SELECT token_hash FROM {table} WHERE id=?', (task['token_id'],)).fetchone()
                    if current_token is None or current_token['token_hash'] != digest(message['token']):
                        return
                    conn.execute(f'UPDATE {table} SET revoked_at=? WHERE id=? AND used_at IS NULL', (service.now(), task['token_id']))
                conn.execute("UPDATE auth_mail_tasks SET status='failed',updated_at=? WHERE id=?", (service.now(), task_id))
                conn.execute("UPDATE auth_mail_delivery SET status='retry',lease_until=NULL,next_attempt_at=?,last_error_code=?,updated_at=? WHERE task_id=?", (service.now() + 30, error_code, service.now(), task_id))

    def issue(self, email, *, kind, register=None):
        from .auth import digest
        service, (display, normalized) = self.service, email
        token, token_id, task_id = secrets.token_urlsafe(32), uuid4().hex, uuid4().hex
        table = 'email_verification_tokens' if kind == 'verify_email' else 'password_reset_tokens'
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = service.now()
            account = conn.execute('SELECT * FROM auth_accounts WHERE email_normalized=?', (normalized,)).fetchone()
            if account is None and kind == 'verify_email' and register is not None:
                if not service.registration_enabled:
                    return
                account_id = uuid4().hex
                conn.execute("INSERT INTO auth_accounts(id,email_display,email_normalized,status,privacy_version,terms_version,created_at,updated_at) VALUES(?,?,?,'pending_verification',?,?,?,?)", (account_id, display, normalized, register.privacy_version, register.terms_version, now, now))
                account = conn.execute('SELECT * FROM auth_accounts WHERE id=?', (account_id,)).fetchone()
            if account is None or not self._eligible(conn, account, kind):
                return
            conn.execute(f'UPDATE {table} SET revoked_at=? WHERE account_id=? AND used_at IS NULL AND revoked_at IS NULL', (now, account['id']))
            conn.execute("UPDATE auth_mail_delivery SET status='superseded',lease_until=NULL,updated_at=? WHERE task_id IN (SELECT id FROM auth_mail_tasks WHERE account_id=? AND kind=?) AND status!='sent'", (now, account['id'], kind))
            expires = now + service.settings['verification_seconds' if kind == 'verify_email' else 'reset_seconds']
            conn.execute(f'INSERT INTO {table}(id,account_id,token_hash,created_at,expires_at) VALUES(?,?,?,?,?)', (token_id, account['id'], digest(token), now, expires))
            conn.execute("INSERT INTO auth_mail_tasks(id,account_id,kind,token_id,status,attempts,created_at,updated_at) VALUES(?,?,?,?,'prepared',1,?,?)", (task_id, account['id'], kind, token_id, now, now))
            conn.execute("INSERT INTO auth_mail_delivery(task_id,status,lease_until,next_attempt_at,expires_at,updated_at) VALUES(?,'sending',?,?,?,?)", (task_id, now + 60, now, expires, now))
        path = '/auth/verify-email' if kind == 'verify_email' else '/auth/reset-password'
        self.deliver(task_id, {'kind': kind, 'to': display, 'token': token, 'link': service.origin + path + '#token=' + token})

    def recover(self, *, limit=20):
        """由本地 worker 显式调用；抢占带租约，每次恢复使用新令牌，sent 永不盲重发。"""
        from .auth import digest
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError('恢复批量无效')
        service, deliveries = self.service, []
        if getattr(service, 'auth_method', 'email') != 'email':
            return {'retried': 0}
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = service.now()
            jobs = conn.execute("SELECT t.*,d.expires_at AS delivery_expires FROM auth_mail_tasks t JOIN auth_mail_delivery d ON d.task_id=t.id WHERE t.status!='sent' AND ((d.status='retry' AND d.next_attempt_at<=?) OR (d.status='sending' AND d.lease_until<=?)) ORDER BY t.created_at LIMIT ?", (now, now, limit)).fetchall()
            for task in jobs:
                account = conn.execute('SELECT * FROM auth_accounts WHERE id=?', (task['account_id'],)).fetchone()
                table = 'email_verification_tokens' if task['kind'] == 'verify_email' else 'password_reset_tokens'
                if task['kind'] != 'password_changed':
                    conn.execute(f'UPDATE {table} SET revoked_at=? WHERE id=? AND used_at IS NULL', (now, task['token_id']))
                if task['attempts'] >= 3 or now >= task['delivery_expires'] or not self._eligible(conn, account, task['kind']):
                    conn.execute("UPDATE auth_mail_delivery SET status='expired',lease_until=NULL,updated_at=? WHERE task_id=?", (now, task['id']))
                    conn.execute("UPDATE auth_mail_tasks SET status='failed',updated_at=? WHERE id=?", (now, task['id']))
                    continue
                message = {'kind': task['kind'], 'to': account['email_display'], 'link': service.origin + '/auth/login'}
                token_id = None
                if task['kind'] != 'password_changed':
                    token, token_id = secrets.token_urlsafe(32), uuid4().hex
                    conn.execute(f'INSERT INTO {table}(id,account_id,token_hash,created_at,expires_at) VALUES(?,?,?,?,?)', (token_id, account['id'], digest(token), now, task['delivery_expires']))
                    path = '/auth/verify-email' if task['kind'] == 'verify_email' else '/auth/reset-password'
                    message.update(token=token, link=service.origin + path + '#token=' + token)
                conn.execute("UPDATE auth_mail_tasks SET token_id=?,status='prepared',attempts=attempts+1,updated_at=? WHERE id=?", (token_id, now, task['id']))
                conn.execute("UPDATE auth_mail_delivery SET status='sending',lease_until=?,updated_at=? WHERE task_id=?", (now + 60, now, task['id']))
                deliveries.append((task['id'], message))
        for task_id, message in deliveries:
            self.deliver(task_id, message)
        return {'retried': len(deliveries)}

    def notify(self, user_id):
        service, task_id = self.service, uuid4().hex
        with service.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            account = conn.execute('SELECT * FROM auth_accounts WHERE user_id=?', (user_id,)).fetchone()
            if account is None or not self._eligible(conn, account, 'password_changed'):
                return
            now = service.now()
            conn.execute("INSERT INTO auth_mail_tasks(id,account_id,kind,status,attempts,created_at,updated_at) VALUES(?,?,'password_changed','prepared',1,?,?)", (task_id, account['id'], now, now))
            conn.execute("INSERT INTO auth_mail_delivery(task_id,status,lease_until,next_attempt_at,expires_at,updated_at) VALUES(?,'sending',?,?,?,?)", (task_id, now + 60, now, now + 86400, now))
        self.deliver(task_id, {'kind': 'password_changed', 'to': account['email_display'], 'link': service.origin + '/auth/login'})

    def summary(self):
        """可信本地投递观测：仅聚合状态与次数，不返回地址、链接、令牌或异常原文。"""
        with self.service.db.connect() as conn:
            counts = {row['status']: row['n'] for row in conn.execute('SELECT status,COUNT(*) AS n FROM auth_mail_delivery GROUP BY status')}
            attempts = conn.execute('SELECT COALESCE(SUM(attempts),0) FROM auth_mail_tasks').fetchone()[0]
        return {'delivery_counts': counts, 'attempts': attempts, 'plaintext_tokens_persisted': False}
