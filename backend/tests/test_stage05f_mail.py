"""Stage05F 邮件准备：纯内存 API 合同、受限 SMTP、真实业务令牌/会话边界。"""
from dataclasses import replace
from hashlib import sha256
import json
import smtplib
import ssl
from urllib.parse import parse_qs, urlsplit

import pytest

from app.account_lifecycle import set_workspace_status
from app.mail_adapters import (APIMailSink, MailHTTPRequest, MailHTTPResponse, MailHTTPMockTransport,
                               TencentSESConfig, ResendConfig, build_mail_sink)
from app.mail_delivery import SMTPConfig, SMTPMailSink, MailDeliveryError
from test_stage05e_services import operations_env, owner
from test_stage05d_security import PASSWORD, NEXT_PASSWORD, CONSENT, require, login


MESSAGE = {'kind': 'verify_email', 'to': 'a@example.test',
           'link': 'https://127.0.0.1/auth/verify-email#token=synthetic-in-memory'}
SES = TencentSESConfig('noreply@example.test', 'synthetic-id', 'synthetic-key', 101, 102, 103, domain_verified=True)
RESEND = ResendConfig('noreply@example.test', 'synthetic-api-key', domain_verified=True)


def response(provider='resend', *, status=200, error=None):
    data = {'id': 'synthetic-message-id'} if provider == 'resend' else {'Response': {'MessageId': 'synthetic-message-id', 'RequestId': 'synthetic-request-id'}}
    if error is not None:
        data = {'name': error, 'message': 'DO-NOT-LOG synthetic-in-memory'} if provider == 'resend' else {'Response': {'Error': {'Code': error, 'Message': 'DO-NOT-LOG synthetic-in-memory'}}}
    return MailHTTPResponse(status, json.dumps(data).encode())


def api_sink(config=RESEND, responses=None):
    mock = MailHTTPMockTransport(responses or [response('tencent_ses' if config is SES else 'resend')])
    return APIMailSink(config, http_transport=mock, clock=lambda: 1551113065), mock


def token_from(request):
    body = json.loads(request.body)
    link = (json.loads(body['Template']['TemplateData'])['link'] if request.provider == 'tencent_ses'
            else body['text'].split('\n\n')[1])
    return parse_qs(urlsplit(link).fragment)['token'][0]


@pytest.mark.parametrize('provider,config', [('smtp', SMTPConfig('127.0.0.1', 2525, 'noreply@example.test')),
                                          ('tencent_ses', SES), ('resend', RESEND)])
def test_factory_selects_explicit_matching_provider(provider, config):
    assert isinstance(build_mail_sink(provider, config), SMTPMailSink if provider == 'smtp' else APIMailSink)
    with pytest.raises(ValueError):
        build_mail_sink(provider, RESEND if provider != 'resend' else SES)
    with pytest.raises(ValueError):
        build_mail_sink('unknown', config)


@pytest.mark.parametrize('config', [SES, RESEND])
def test_api_default_is_hard_disabled_without_opening_network(monkeypatch, config):
    def prohibited(*args, **kwargs):
        pytest.fail('离线邮件合同不得建立网络连接')
    monkeypatch.setattr('socket.create_connection', prohibited)
    sink = APIMailSink(config)
    with pytest.raises(MailDeliveryError, match='^transport_disabled$'):
        sink.send(MESSAGE)
    with pytest.raises(ValueError, match='Mock'):
        APIMailSink(config, http_transport=lambda *args: response())
    with pytest.raises(ValueError, match='Mock'):
        APIMailSink(replace(config, local_test=False))


@pytest.mark.parametrize('config', [SES, RESEND])
@pytest.mark.parametrize('changes', [{'domain_verified':False}, {'sender':'a@example.test\r\nBcc:b@example.test'},
                                    {'timeout':float('nan')}, {'timeout':True}, {'timeout':31}])
def test_invalid_api_configuration_is_rejected(config, changes):
    with pytest.raises(Exception):
        APIMailSink(replace(config, **changes))


@pytest.mark.parametrize('changes', [{'secret_key':'x\r\ny'}, {'secret_id':''}, {'region':'ap-shanghai'},
                                    {'verification_template_id':0}, {'reset_template_id':True}, {'changed_template_id':None}])
def test_tencent_requires_key_region_and_all_reviewed_template_ids(changes):
    with pytest.raises(ValueError):
        APIMailSink(replace(SES, **changes))


def test_tencent_signed_template_contract_known_fixture():
    sink, mock = api_sink(SES)
    sink.send(MESSAGE)
    request = mock.requests[0]
    assert request.endpoint == 'https://ses.tencentcloudapi.com/' and request.method == 'POST'
    data = json.loads(request.body)
    assert data['Destination'] == ['a@example.test'] and data['TriggerType'] == 1
    assert data['Template']['TemplateID'] == 101 and 'Simple' not in data
    assert json.loads(data['Template']['TemplateData']) == {'link': MESSAGE['link']}
    headers = request.headers
    assert headers['X-TC-Action'] == 'SendEmail' and headers['X-TC-Version'] == '2020-10-02'
    assert headers['X-TC-Timestamp'] == '1551113065'
    assert 'Credential=synthetic-id/2019-02-25/ses/tc3_request' in headers['Authorization']
    assert 'SignedHeaders=content-type;host;x-tc-action' in headers['Authorization']
    # 独立按腾讯官方 TC3 规范准备的固定向量；任何载荷、日期、服务和签名头变化均须复核。
    assert headers['Authorization'].split('Signature=')[1] == '8c7e3fe8979b2f965a4771237150d004c5ef246738cba52dc427d2f2e102f370'
    with pytest.raises(TypeError):
        headers['Host'] = 'attacker.example.test'


@pytest.mark.parametrize('kind,template', [('verify_email',101), ('password_reset',102), ('password_changed',103)])
def test_tencent_message_kind_uses_corresponding_template(kind, template):
    sink, mock = api_sink(SES)
    sink.send({**MESSAGE, 'kind':kind})
    assert json.loads(mock.requests[0].body)['Template']['TemplateID'] == template


def test_resend_contract_idempotency_and_new_token_generation():
    sink, mock = api_sink(responses=[response()] * 3)
    sink.send(MESSAGE)
    sink.send(MESSAGE)
    sink.send({**MESSAGE, 'link': MESSAGE['link'] + '-new'})
    first, duplicate, fresh = mock.requests
    assert first.endpoint == 'https://api.resend.com/emails'
    assert first.headers['Authorization'] == 'Bearer synthetic-api-key'
    assert json.loads(first.body)['to'] == ['a@example.test']
    assert first.headers['Idempotency-Key'] == duplicate.headers['Idempotency-Key']
    assert first.headers['Idempotency-Key'] != fresh.headers['Idempotency-Key']
    assert 'synthetic-in-memory' not in first.headers['Idempotency-Key']


@pytest.mark.parametrize('config', [SES, RESEND])
def test_mock_proves_tls_context_verifies_certificates(config):
    sink, mock = api_sink(config)
    sink.send(MESSAGE)
    assert len(mock.requests) == 1
    with pytest.raises(MailDeliveryError, match='tls_failed'):
        mock.request(mock.requests[0], timeout=5, context=ssl._create_unverified_context())


@pytest.mark.parametrize('failure,expected', [(TimeoutError('sensitive raw token'), 'delivery_timeout'),
                                              (ssl.SSLError('sensitive raw token'), 'tls_failed'),
                                              (OSError('sensitive raw token'), 'delivery_failed')])
def test_api_failures_are_fixed_codes_and_do_not_echo_secrets(failure, expected, caplog):
    sink, _ = api_sink(responses=[failure])
    with pytest.raises(MailDeliveryError) as item:
        sink.send(MESSAGE)
    assert str(item.value) == expected and 'sensitive' not in repr(item.value)
    assert caplog.text == ''


@pytest.mark.parametrize('status,error,expected', [(429,'rate_limit_exceeded','rate_limited'),
    (429,'daily_quota_exceeded','quota_exceeded'), (429,'monthly_quota_exceeded','quota_exceeded'),
    (401,'validation_error','authentication_failed'), (403,'validation_error','authentication_failed'),
    (503,'service_unavailable','provider_unavailable'), (422,'validation_error','provider_rejected'),
    (302,'redirect','provider_rejected'), (409,'invalid_idempotent_request','provider_rejected')])
def test_resend_errors_are_classified_without_raw_response(status, error, expected):
    sink, _ = api_sink(responses=[response(status=status, error=error)])
    with pytest.raises(MailDeliveryError, match='^' + expected + '$'):
        sink.send(MESSAGE)


@pytest.mark.parametrize('code,expected', [('FailedOperation.InsufficientQuota','quota_exceeded'),
    ('FailedOperation.InsufficientBalance','quota_exceeded'), ('FailedOperation.ExceedSendLimit','quota_exceeded'),
    ('RequestLimitExceeded','rate_limited'), ('FailedOperation.FrequencyLimit','rate_limited'),
    ('AuthFailure.SignatureFailure','authentication_failed'), ('InternalError','provider_unavailable'),
    ('FailedOperation.RejectedByRecipients','recipient_rejected'), ('FailedOperation.InvalidTemplateID','provider_rejected')])
def test_tencent_error_in_http_200_is_never_false_success(code, expected):
    sink, _ = api_sink(SES, [response('tencent_ses', error=code)])
    with pytest.raises(MailDeliveryError, match='^' + expected + '$'):
        sink.send(MESSAGE)


@pytest.mark.parametrize('raw', [b'not json', b'[]', b'{}', b'{"id":""}', b'{"id":"bad\\nvalue"}', b'x' * 65537],
                         ids=['non-json','array','no-id','empty-id','header-injection','oversized'])
def test_http_200_malformed_or_oversized_response_is_not_accepted(raw):
    sink, _ = api_sink(responses=[MailHTTPResponse(200, raw)])
    with pytest.raises(MailDeliveryError, match='invalid_response'):
        sink.send(MESSAGE)


@pytest.mark.parametrize('changes', [{'to':'a@example.test\r\nBcc:b@example.test'}, {'to':None},
                                    {'link':'http://outside.example.test/auth/login'}, {'link':'javascript:evil'},
                                    {'link':'https://user:secret@example.test/'}, {'link':'https://example.test/\nsecret'},
                                    {'kind':'bulk_marketing'}, {'link':'x' * 2049}])
def test_message_injection_is_rejected_before_transport(changes):
    sink, mock = api_sink()
    with pytest.raises(MailDeliveryError, match='invalid_message'):
        sink.send({**MESSAGE, **changes})
    assert mock.requests == []


def test_all_sensitive_configuration_and_request_repr_are_redacted():
    sink, mock = api_sink()
    sink.send(MESSAGE)
    text = '\n'.join(repr(item) for item in (RESEND, SES, mock.requests[0], response(),
                                            MailDeliveryError('sensitive-provider-body')))
    for value in ('synthetic-api-key', 'synthetic-key', 'synthetic-id', 'a@example.test',
                  'noreply@example.test', MESSAGE['link'], 'sensitive-provider-body'):
        assert value not in text


def test_smtp_implicit_tls_and_starttls_order_use_verified_context():
    calls = []
    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            calls.append(('connect', kwargs))
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def ehlo(self): calls.append(('ehlo',))
        def starttls(self, *, context): calls.append(('starttls', context))
        def login(self, *args): calls.append(('login',))
        def send_message(self, mail): calls.append(('send',))
    for implicit in (False, True):
        calls.clear()
        cfg = SMTPConfig('127.0.0.1', 2525, 'noreply@example.test', username='local-user',
                         password='synthetic-local-secret', domain_verified=True,
                         starttls=not implicit, implicit_tls=implicit)
        SMTPMailSink(cfg, smtp_factory=FakeSMTP).send(MESSAGE)
        if implicit:
            context = calls[0][1]['context']
            assert [item[0] for item in calls] == ['connect','ehlo','login','send']
        else:
            context = calls[2][1]
            assert [item[0] for item in calls] == ['connect','ehlo','starttls','ehlo','login','send']
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert 'synthetic-local-secret' not in repr(cfg)


@pytest.mark.parametrize('failure,expected', [(TimeoutError('private'), 'delivery_timeout'),
    (ssl.SSLError('private'), 'tls_failed'), (smtplib.SMTPNotSupportedError('private'), 'tls_failed'),
    (smtplib.SMTPAuthenticationError(535, b'private'), 'authentication_failed'),
    (smtplib.SMTPDataError(452, b'private'), 'quota_exceeded'),
    (smtplib.SMTPDataError(421, b'private'), 'rate_limited'),
    (smtplib.SMTPDataError(451, b'private'), 'provider_unavailable')])
def test_smtp_errors_are_sanitized(failure, expected):
    def factory(*args, **kwargs):
        raise failure
    sink = SMTPMailSink(SMTPConfig('127.0.0.1',2525,'noreply@example.test'), smtp_factory=factory)
    with pytest.raises(MailDeliveryError, match='^' + expected + '$'):
        sink.send(MESSAGE)


@pytest.mark.parametrize('changes', [{'host':'smtp.qq.com'}, {'local_test':False}, {'timeout':float('nan')},
                                    {'timeout':True}, {'implicit_tls':True},
                                    {'starttls':False,'username':'x','password':'y','domain_verified':True}])
def test_smtp_stage_gate_and_tls_downgrade_cannot_be_disabled(changes):
    with pytest.raises(ValueError):
        replace(SMTPConfig('127.0.0.1',2525,'noreply@example.test'), **changes).validate()


def test_adapter_failure_retry_real_db_revokes_old_token_and_sent_never_replays(tmp_path):
    with operations_env(tmp_path) as env:
        sink, mock = api_sink(responses=[TimeoutError('never log raw response'), response()])
        env.app.state.auth.mail_sink = sink
        require(env.browser.post('/api/auth/register', json={'email':'mock@example.test',**CONSENT}),202)
        old = token_from(mock.requests[0])
        with env.db.connect() as conn:
            assert conn.execute('SELECT last_error_code FROM auth_mail_delivery').fetchone()[0] == 'delivery_timeout'
            assert conn.execute('SELECT status FROM auth_mail_tasks').fetchone()[0] == 'failed'
            assert conn.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0] == 0
        env.clock.advance(31)
        assert env.app.state.auth.mail_delivery.recover() == {'retried':1}
        fresh = token_from(mock.requests[1])
        assert old != fresh
        assert env.browser.post('/api/auth/verify-email',json={'token':old,'new_password':PASSWORD,**CONSENT}).status_code == 400
        assert env.browser.post('/api/auth/verify-email',json={'token':fresh,'new_password':PASSWORD,**CONSENT}).status_code == 200
        assert env.app.state.auth.mail_delivery.recover() == {'retried':0}
        raw = env.db.path.read_bytes()
        assert old.encode() not in raw and fresh.encode() not in raw and RESEND.api_key.encode() not in raw


def test_provider_quota_and_disabled_transport_stay_neutral_with_fixed_db_codes(tmp_path):
    with operations_env(tmp_path) as env:
        for index, failure_code in enumerate(('quota_exceeded','transport_disabled')):
            sink = api_sink(responses=[response(status=429,error='daily_quota_exceeded')])[0] if index == 0 else APIMailSink(RESEND)
            env.app.state.auth.mail_sink = sink
            result = require(env.browser.post('/api/auth/register',json={'email':f'quota{index}@example.test',**CONSENT}),202)
            assert failure_code not in json.dumps(result)
            with env.db.connect() as conn:
                assert conn.execute('SELECT last_error_code FROM auth_mail_delivery ORDER BY rowid DESC').fetchone()[0] == failure_code


@pytest.mark.parametrize('status', ['suspended','deletion_pending'])
def test_frozen_or_closed_workspace_cannot_send_retry_or_consume_old_reset(tmp_path, status):
    with operations_env(tmp_path) as env:
        context = owner(env)
        sink, mock = api_sink(responses=[response(), TimeoutError('private')])
        env.app.state.auth.mail_sink = sink
        require(env.browser.post('/api/auth/password/forgot',json={'email':'A@example.test'}),202)
        old = token_from(mock.requests[0])
        require(env.browser.post('/api/auth/password/forgot',json={'email':'A@example.test'}),202)
        set_workspace_status(env.db, context.workspace_id, status, actor='local-only',reason='合成邮件边界测试',clock=env.clock)
        env.clock.advance(31)
        assert env.app.state.auth.mail_delivery.recover() == {'retried':0}
        env.browser.refresh()
        assert env.browser.post('/api/auth/password/reset',json={'token':old,'new_password':NEXT_PASSWORD}).status_code == 400
        assert len(mock.requests) == 2


def test_change_password_revokes_sent_and_failed_reset_before_mail_recovery(tmp_path):
    with operations_env(tmp_path) as env:
        owner(env)
        sink, mock = api_sink(responses=[response(), TimeoutError('private'), response()])
        env.app.state.auth.mail_sink = sink
        require(env.browser.post('/api/auth/password/forgot',json={'email':'A@example.test'}),202)
        old = token_from(mock.requests[0])
        require(env.browser.post('/api/auth/password/forgot',json={'email':'A@example.test'}),202)
        require(env.browser.post('/api/auth/password/change',json={'current_password':PASSWORD,'new_password':NEXT_PASSWORD}),204)
        assert len(mock.requests) == 3  # 仅第三封为密码变更通知。
        env.clock.advance(31)
        assert env.app.state.auth.mail_delivery.recover() == {'retried':0}
        env.browser.refresh()
        assert env.browser.post('/api/auth/password/reset',json={'token':old,'new_password':PASSWORD}).status_code == 400
        require(login(env,'A@example.test',password=NEXT_PASSWORD),200)
