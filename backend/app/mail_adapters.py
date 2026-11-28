"""邮件 API 离线合同；未提供外网 transport，也没有解除邮件阶段门禁的配置项。

请求中的凭据、地址、令牌仅在内存使用。Mock 的 accepted 只说明合成响应合同通过，
不能证明真实 SMTP/API 接受，更不能证明收件箱送达。
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import math
import re
import ssl
import time
from types import MappingProxyType

from .mail_delivery import SMTPConfig, SMTPMailSink, MailDeliveryError, mail_content


def _timeout(value):
    if (isinstance(value, bool) or not isinstance(value, (float, int)) or
            not math.isfinite(value) or not 0 < value <= 30):
        raise ValueError('邮件超时须在 0 至 30 秒之间')


def _secret(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or not value.isascii() or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in value):
        raise ValueError('邮件凭证格式无效')


def _sender(value, domain_verified, local_test):
    from .auth import normalize_email
    if not isinstance(value, str) or any(c in value for c in '\r\n'):
        raise ValueError('发件地址无效')
    normalized, _ = normalize_email(value)
    if normalized != value or type(domain_verified) is not bool or not domain_verified:
        raise ValueError('须提供单一标准发件地址和域名验证标记')
    if local_test is not True:
        raise ValueError('Stage05F 邮件 API 只允许离线 Mock')


@dataclass(frozen=True)
class TencentSESConfig:
    sender: str = field(repr=False)
    secret_id: str = field(repr=False)
    secret_key: str = field(repr=False)
    verification_template_id: int
    reset_template_id: int
    changed_template_id: int
    region: str = 'ap-guangzhou'
    domain_verified: bool = False
    timeout: float = 5
    local_test: bool = True

    def validate(self):
        _sender(self.sender, self.domain_verified, self.local_test)
        _secret(self.secret_id)
        _secret(self.secret_key)
        _timeout(self.timeout)
        if self.region not in {'ap-guangzhou', 'ap-hongkong'}:
            raise ValueError('SES 地域不受支持')
        for value in (self.verification_template_id, self.reset_template_id, self.changed_template_id):
            if type(value) is not int or not 1 <= value <= 2 ** 53 - 1:
                raise ValueError('须配置已审核模板 ID；本地 ID 仅用于合同测试')
        return self


@dataclass(frozen=True)
class ResendConfig:
    sender: str = field(repr=False)
    api_key: str = field(repr=False)
    domain_verified: bool = False
    timeout: float = 5
    local_test: bool = True

    def validate(self):
        _sender(self.sender, self.domain_verified, self.local_test)
        _secret(self.api_key)
        _timeout(self.timeout)
        return self


@dataclass(frozen=True, repr=False)
class MailHTTPRequest:
    provider: str
    endpoint: str
    headers: dict = field(repr=False)
    body: bytes = field(repr=False)
    method: str = 'POST'

    def __post_init__(self):
        object.__setattr__(self, 'headers', MappingProxyType(dict(self.headers)))

    def __repr__(self):
        return f'MailHTTPRequest(provider={self.provider!r}, method={self.method!r})'


@dataclass(frozen=True)
class MailHTTPResponse:
    status: int
    body: bytes = field(repr=False)


class MailHTTPMockTransport:
    """有界纯内存响应脚本；没有 socket/HTTP 客户端，也不记录磁盘或日志。"""
    def __init__(self, responses):
        self._responses = list(responses)
        if not 1 <= len(self._responses) <= 100:
            raise ValueError('Mock 响应脚本须包含 1 至 100 条')
        if any(not isinstance(item, (MailHTTPResponse, Exception)) for item in self._responses):
            raise ValueError('Mock 响应类型无效')
        self.requests = []

    def request(self, request, *, timeout, context):
        _timeout(timeout)
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            raise MailDeliveryError('tls_failed')
        if len(self.requests) >= 100 or not self._responses:
            raise MailDeliveryError('provider_unavailable')
        self.requests.append(request)
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _tc3_headers(body, secret_id, secret_key, timestamp, region):
    """签名字节与发送字节完全一致；UTC 日期，不依赖宿主时区。"""
    host, content_type = 'ses.tencentcloudapi.com', 'application/json; charset=utf-8'
    date = datetime.fromtimestamp(timestamp, timezone.utc).strftime('%Y-%m-%d')
    signed_headers = 'content-type;host;x-tc-action'
    canonical_headers = f'content-type:{content_type}\nhost:{host}\nx-tc-action:sendemail\n'
    canonical = '\n'.join(('POST', '/', '', canonical_headers, signed_headers, sha256(body).hexdigest()))
    scope = date + '/ses/tc3_request'
    to_sign = '\n'.join(('TC3-HMAC-SHA256', str(timestamp), scope, sha256(canonical.encode()).hexdigest()))
    def sign(key, message):
        return hmac.new(key, message.encode('utf-8'), sha256).digest()
    key = sign(sign(sign(('TC3' + secret_key).encode(), date), 'ses'), 'tc3_request')
    signature = hmac.new(key, to_sign.encode(), sha256).hexdigest()
    return {'Host': host, 'Content-Type': content_type, 'X-TC-Action': 'SendEmail',
            'X-TC-Version': '2020-10-02', 'X-TC-Region': region, 'X-TC-Timestamp': str(timestamp),
            'Authorization': f'TC3-HMAC-SHA256 Credential={secret_id}/{scope}, SignedHeaders={signed_headers}, Signature={signature}'}


def _response_json(response):
    if (type(response) is not MailHTTPResponse or type(response.status) is not int or
            not 100 <= response.status <= 599 or not isinstance(response.body, bytes) or len(response.body) > 65536):
        raise MailDeliveryError('invalid_response')
    try:
        data = json.loads(response.body)
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (ValueError, UnicodeError, RecursionError):
        raise MailDeliveryError('invalid_response') from None


def _http_error(status, code):
    code = code if isinstance(code, str) else ''
    if status in {401, 403}:
        return 'authentication_failed'
    if code in {'daily_quota_exceeded', 'monthly_quota_exceeded', 'LimitExceeded',
                'FailedOperation.ExceedSendLimit', 'FailedOperation.InsufficientQuota',
                'FailedOperation.InsufficientBalance'}:
        return 'quota_exceeded'
    if status == 429 or code in {'RequestLimitExceeded', 'FailedOperation.FrequencyLimit'}:
        return 'rate_limited'
    if isinstance(code, str) and code.startswith(('AuthFailure', 'UnauthorizedOperation')):
        return 'authentication_failed'
    if status >= 500 or code in {'InternalError', 'ResourceUnavailable'}:
        return 'provider_unavailable'
    if code in {'FailedOperation.RejectedByRecipients', 'FailedOperation.EmailAddrInBlacklist'}:
        return 'recipient_rejected'
    return 'provider_rejected'


class APIMailSink:
    """供应商可配置，网络 transport 固定关闭；只有明确的纯内存 Mock 可验合同。"""
    def __init__(self, config, *, http_transport=None, clock=None):
        if type(config) not in {TencentSESConfig, ResendConfig}:
            raise ValueError('邮件 API 配置类型无效')
        self.config = config.validate()
        if http_transport is not None and type(http_transport) is not MailHTTPMockTransport:
            raise ValueError('Stage05F 仅接受内置离线 Mock transport')
        self.transport, self.clock = http_transport, clock or time.time

    def _request(self, message):
        recipient, title, text = mail_content(message)
        if isinstance(self.config, TencentSESConfig):
            template_id = {'verify_email': self.config.verification_template_id,
                           'password_reset': self.config.reset_template_id,
                           'password_changed': self.config.changed_template_id}[message['kind']]
            body = _json_bytes({'FromEmailAddress': self.config.sender, 'Destination': [recipient],
                                'Subject': title, 'Template': {'TemplateID': template_id,
                                'TemplateData': json.dumps({'link': message['link']}, ensure_ascii=False)},
                                'TriggerType': 1})
            timestamp = self.clock()
            if (isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or
                    not math.isfinite(timestamp) or not 0 <= timestamp <= 253402300799):
                raise MailDeliveryError('invalid_message')
            return MailHTTPRequest('tencent_ses', 'https://ses.tencentcloudapi.com/',
                                   _tc3_headers(body, self.config.secret_id, self.config.secret_key,
                                                int(timestamp), self.config.region), body)
        body = _json_bytes({'from': self.config.sender, 'to': [recipient], 'subject': title, 'text': text})
        # 同一内容重发的请求键稳定；恢复换新令牌后键也变化，旧令牌已由 MailDelivery 撤销。
        return MailHTTPRequest('resend', 'https://api.resend.com/emails',
                               {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.config.api_key,
                                'Idempotency-Key': 'auth-' + sha256(body).hexdigest()}, body)

    def send(self, message):
        if self.transport is None:
            raise MailDeliveryError('transport_disabled')
        try:
            request = self._request(message)
            response = self.transport.request(request, timeout=self.config.timeout, context=ssl.create_default_context())
        except MailDeliveryError:
            raise
        except ssl.SSLError:
            raise MailDeliveryError('tls_failed') from None
        except TimeoutError:
            raise MailDeliveryError('delivery_timeout') from None
        except Exception:
            raise MailDeliveryError('delivery_failed') from None
        data = _response_json(response)
        if request.provider == 'tencent_ses':
            data = data.get('Response')
            if not isinstance(data, dict):
                raise MailDeliveryError('invalid_response')
            error = data.get('Error')
            if error is not None or response.status != 200:
                code = error.get('Code') if isinstance(error, dict) else None
                raise MailDeliveryError(_http_error(response.status, code))
            identifier = data.get('MessageId')
        else:
            if response.status != 200:
                raise MailDeliveryError(_http_error(response.status, data.get('name')))
            identifier = data.get('id')
        if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_.@:-]{1,256}', identifier):
            raise MailDeliveryError('invalid_response')


def build_mail_sink(provider, config, *, http_transport=None, smtp_factory=None, clock=None):
    """通过既有 create_app(mail_sink=...) 注入，不改变认证模式或注册开关。"""
    if provider == 'smtp' and type(config) is SMTPConfig and http_transport is None and clock is None:
        return SMTPMailSink(config, smtp_factory=smtp_factory)
    expected = {'tencent_ses': TencentSESConfig, 'resend': ResendConfig}.get(provider)
    if expected is not None and type(config) is expected and smtp_factory is None:
        return APIMailSink(config, http_transport=http_transport, clock=clock)
    raise ValueError('邮件供应商与配置不匹配')
