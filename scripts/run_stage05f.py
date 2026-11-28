"""Stage05F 本机 HTTPS 合成预生产。不会修改信任库、现有 runtime 或生产配置。"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.preproduction import (prepare_profile, load_profile, validate_profile, single_worker_settings,
                              _safe_path)


def create_local_certificate(profile):
    """自签名证书只落独立新 tls 目录，不导入系统证书库；调用方选择显式信任文件。"""
    profile = load_profile(profile['root'])
    directory = Path(profile['root']) / 'tls'
    directory.mkdir(exist_ok=False)
    certificate, key = directory / 'certificate.pem', directory / 'private-key.pem'
    shell = shutil.which('pwsh') if os.name == 'nt' else None
    if shell:
        script = r'''
$ErrorActionPreference = 'Stop'
$rsa = [System.Security.Cryptography.RSA]::Create(2048)
try {
    $request = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new('CN=Stage05F local synthetic', $rsa, [System.Security.Cryptography.HashAlgorithmName]::SHA256, [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
    $san = [System.Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()
    $san.AddIpAddress([System.Net.IPAddress]::Parse('127.0.0.1'))
    $request.CertificateExtensions.Add($san.Build())
    $request.CertificateExtensions.Add([System.Security.Cryptography.X509Certificates.X509BasicConstraintsExtension]::new($false, $false, 0, $true))
    $certificate = $request.CreateSelfSigned([DateTimeOffset]::UtcNow.AddMinutes(-5), [DateTimeOffset]::UtcNow.AddDays(2))
    try {
        [System.IO.File]::WriteAllText($env:STAGE05F_CERT_FILE, $certificate.ExportCertificatePem(), [System.Text.UTF8Encoding]::new($false))
        [System.IO.File]::WriteAllText($env:STAGE05F_KEY_FILE, $rsa.ExportPkcs8PrivateKeyPem(), [System.Text.UTF8Encoding]::new($false))
    } finally { $certificate.Dispose() }
} finally { $rsa.Dispose() }
'''
        env = {**os.environ, 'STAGE05F_CERT_FILE': str(certificate), 'STAGE05F_KEY_FILE': str(key)}
        result = subprocess.run([shell, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', script],
                                env=env, capture_output=True, text=True)
    else:
        executable = shutil.which('openssl')
        if not executable:
            raise RuntimeError('生成本机证书需要 PowerShell 7 或 OpenSSL；未修改系统证书库')
        result = subprocess.run([executable, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                                 '-keyout', str(key), '-out', str(certificate), '-days', '2',
                                 '-subj', '/CN=Stage05F local synthetic', '-addext', 'subjectAltName=IP:127.0.0.1'],
                                capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('本机合成证书生成失败；未导入证书库，未写任何既有证书')
    if os.name != 'nt':
        key.chmod(0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certificate), str(key))
    return {'certificate': str(certificate), 'private_key': str(key),
            'certificate_sha256': hashlib.sha256(certificate.read_bytes()).hexdigest(),
            'system_trust_modified': False}


def build_app(root, *, mail_sink=None, **overrides):
    """测试准备可注入内存/虚拟供应商；不提供开启注册或生产环境的参数。"""
    from app.main import create_app
    profile = load_profile(root)
    forbidden = {'data_dir', 'auth_enabled', 'operations_enabled', 'registration_enabled', 'auth_origin',
                 'auth_cookie_secure', 'app_env', 'preproduction_profile', 'public_base_url',
                 'storage', 'trusted_proxy_cidrs', 'admin_credentials', 'admin_token'}
    if forbidden.intersection(overrides):
        raise RuntimeError('Stage05F 启动器不允许覆盖隔离或安全门禁')
    return create_app(Path(profile['data_root']), app_env='preproduction', auth_enabled=True,
                      operations_enabled=True, registration_enabled=False, auth_origin=profile['origin'],
                      auth_cookie_secure=True, preproduction_profile=profile, public_base_url=profile['origin'],
                      trusted_proxy_cidrs='', frontend_dist=ROOT / 'frontend' / 'dist',
                      mail_sink=mail_sink, **overrides)


def serve_profile(root, *, mail_sink=None):
    import uvicorn
    from urllib.parse import urlsplit
    profile = load_profile(root)
    single_worker_settings()
    app = build_app(root, mail_sink=mail_sink)
    tls = Path(profile['root']) / 'tls'
    certificate, key = _safe_path(tls / 'certificate.pem', regular=True), _safe_path(tls / 'private-key.pem', regular=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certificate), str(key))
    uvicorn.run(app, host='127.0.0.1', port=urlsplit(profile['origin']).port or 443,
                workers=1, reload=False, proxy_headers=False, forwarded_allow_ips='',
                ssl_certfile=str(certificate), ssl_keyfile=str(key), ssl_version=ssl.PROTOCOL_TLS_SERVER,
                access_log=False, log_config=None, server_header=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description='仅本机合成数据 HTTPS 预生产；默认关闭注册')
    parser.add_argument('--root', type=Path, help='新的 runtime/stage05f-*，或 --serve-existing 的已标记合成根')
    parser.add_argument('--port', type=int, default=18443)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--serve-existing', action='store_true')
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error('本机端口必须在 1024–65535 范围')
    single_worker_settings()
    if args.serve_existing:
        if args.root is None or args.prepare_only:
            parser.error('--serve-existing 必须提供 root，且不能同时 prepare-only')
        serve_profile(args.root)
        return
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    root = args.root or ROOT / 'runtime' / ('stage05f-' + stamp + '-' + uuid4().hex[:8])
    profile = prepare_profile(root, origin='https://127.0.0.1:' + str(args.port))
    certificate = create_local_certificate(profile)
    print(json.dumps({'root': profile['root'], 'origin': profile['origin'], 'registration_enabled': False,
                      'production_enabled': False, 'synthetic': True, **certificate}, ensure_ascii=False))
    if not args.prepare_only:
        serve_profile(root)


if __name__ == '__main__':
    main()
