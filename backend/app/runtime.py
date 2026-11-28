"""RC 配置、单进程限流与磁盘容量统计。"""
from collections import OrderedDict
from contextlib import closing
import ipaddress
import math
import os
from pathlib import Path
import re
import threading
import time
import tempfile
import sqlite3
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.routing import Match


DEFAULT_PROJECT_UPLOAD_LIMIT_BYTES = 1024 * 1024 * 1024
DEFAULT_PUBLIC_GET_RATE_LIMIT = 240
DEFAULT_PUBLIC_POST_RATE_LIMIT = 120
SECURITY_HEADERS = {
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'no-referrer',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
    'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'",
}


class FrontendRoute(APIRoute):
    def matches(self, scope):
        path = scope.get('path', '').removeprefix(scope.get('root_path', ''))
        if path == '/api' or path.startswith('/api/'):
            return Match.NONE, {}
        return super().matches(scope)


def public_origin(value: str | None) -> str | None:
    if value is None or value == '':
        return None
    error = 'PUBLIC_BASE_URL 配置无效：请填写完整的 http:// 或 https:// 公共地址，仅含域名或 IP 和可选端口，不含路径、账号、查询参数或片段'
    try:
        if not isinstance(value, str) or re.search(r'[\s\\\x00-\x1f\x7f]', value):
            raise ValueError
        parsed = urlsplit(value)
        if (parsed.scheme not in {'http', 'https'} or not parsed.netloc or
                parsed.username is not None or parsed.password is not None or
                parsed.path not in {'', '/'} or '?' in value or '#' in value):
            raise ValueError
        host, port = parsed.hostname, parsed.port
        if not host or '%' in host or parsed.netloc.endswith(':'):
            raise ValueError
        if ':' in host:
            if not re.fullmatch(r'\[[0-9a-fA-F:.]+\](?::[0-9]+)?', parsed.netloc):
                raise ValueError
            host = '[' + ipaddress.IPv6Address(host).compressed + ']'
        else:
            host = host.encode('idna').decode('ascii').lower()
            if len(host) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                                      for part in host.split('.')):
                raise ValueError
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        suffix = '' if port is None or port == {'http': 80, 'https': 443}[parsed.scheme] else ':' + str(port)
        return parsed.scheme + '://' + host + suffix
    except (ValueError, UnicodeError, TypeError):
        raise RuntimeError(error) from None


def positive_setting(name: str, value: int | str | None, default: int) -> int:
    candidate = os.getenv(name, str(default)) if value is None else str(value)
    if not re.fullmatch(r'[0-9]{1,19}', candidate) or not 1 <= int(candidate) <= 2**63 - 1:
        raise RuntimeError(f'{name} 配置无效：请填写大于 0 的整数')
    return int(candidate)


def trusted_proxy_networks(value: str | None):
    """信任必须显式配置；空配置不接受任何转发头。"""
    if not value:
        return ()
    try:
        entries = value.split(',')
        if len(entries) > 64 or any(not item.strip() for item in entries):
            raise ValueError
        return tuple(ipaddress.ip_network(item.strip(), strict=False) for item in entries)
    except ValueError:
        raise RuntimeError('TRUSTED_PROXY_CIDRS 配置无效：请填写逗号分隔的可信代理 IP/CIDR') from None


def client_ip(scope, networks):
    """只在 socket peer 可信时，从 XFF 右侧剥除可信代理；忽略其他代理头。"""
    peer = scope.get('client')
    raw_peer = peer[0] if peer else 'unknown'

    def parse(value):
        if '%' in value:
            raise ValueError
        address = ipaddress.ip_address(value)
        return address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped else address

    def trusted(address):
        return any(address in network for network in networks)

    try:
        address = parse(raw_peer)
    except ValueError:
        return raw_peer
    if not trusted(address):
        return str(address)
    values = [value for name, value in scope.get('headers', []) if name.lower() == b'x-forwarded-for']
    if not values:
        return str(address)
    try:
        # 同名头按顺序拼接；限制长度与跳数，畸形链全部回退到 socket peer。
        if sum(map(len, values)) > 2048:
            raise ValueError
        forwarded = b','.join(values).decode('ascii').split(',')
        if len(forwarded) > 32:
            raise ValueError
        chain = [parse(value.strip()) for value in forwarded] + [address]
    except (ValueError, UnicodeError):
        return str(address)
    while len(chain) > 1 and trusted(chain[-1]):
        chain.pop()
    return str(chain[-1])


def storage_write_probe(root: Path) -> None:
    """仅启动时创建独占临时文件，写入、落盘、读回后清理；绝不碰业务对象。"""
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(prefix='.startup-write-probe-', dir=root) as stream:
        stream.write(b'homework-storage-probe')
        stream.flush()
        os.fsync(stream.fileno())
        stream.seek(0)
        if stream.read() != b'homework-storage-probe':
            raise OSError('storage probe failed')


def database_readable(path: Path) -> bool:
    try:
        # mode=ro 防止 health 在路径缺失时意外创建一个新数据库。
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
            return conn.execute('SELECT version FROM schema_version LIMIT 1').fetchone() is not None
    except (sqlite3.Error, OSError):
        return False


def frontend_present(dist: Path) -> bool:
    index = dist / 'index.html'
    return index.is_file() and index.resolve().is_relative_to(dist)


class PublicRateLimiter:
    """固定时间窗口；容量满时共享溢出桶，避免攻击者淘汰现有 IP 的计数。"""
    def __init__(self, limit: int, window_seconds: int, max_clients: int = 4096, clock=time.monotonic):
        self.limit, self.window_seconds, self.max_clients = limit, window_seconds, max_clients
        self.clock = clock
        self.clients = OrderedDict()
        self.overflow = None
        self.lock = threading.Lock()

    def check(self, client: str) -> int | None:
        with self.lock:
            current = self.clock()
            while self.clients and next(iter(self.clients.values()))[0] + self.window_seconds <= current:
                self.clients.popitem(last=False)
            bucket = self.clients.get(client)
            if bucket is None:
                if len(self.clients) < self.max_clients:
                    bucket = [current, 0]
                    self.clients[client] = bucket
                else:
                    if self.overflow is None or self.overflow[0] + self.window_seconds <= current:
                        self.overflow = [current, 0]
                    bucket = self.overflow
            if bucket[1] >= self.limit:
                return max(1, math.ceil(bucket[0] + self.window_seconds - current))
            bucket[1] += 1
            return None


class RuntimeMiddleware:
    def __init__(self, app, state):
        self.app, self.state = app, state

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        path = scope.get('path', '')

        async def secure_send(message):
            if message['type'] == 'http.response.start':
                headers = list(message.get('headers', []))
                names = {name.lower() for name, _ in headers}
                for name, value in SECURITY_HEADERS.items():
                    if name.lower().encode() not in names:
                        headers.append((name.lower().encode(), value.encode()))
                if (path == '/api' or path.startswith('/api/')) and b'cache-control' not in names:
                    headers.append((b'cache-control', b'no-store'))
                message = {**message, 'headers': headers}
            await send(message)

        if path == '/api/public' or path.startswith('/api/public/'):
            peer = client_ip(scope, self.state.trusted_proxy_networks)
            if self.state.legacy_public_rate_limit:
                # 显式旧配置保留其已有语义；新部署默认使用读写独立的项目桶。
                limiter, key = self.state.public_rate_limiter, peer
            else:
                match = re.match(r'^/api/public/projects/([A-Za-z0-9_-]{1,128})(?:/|$)', path)
                project = match.group(1) if match else '_other'
                limiter = (self.state.public_get_rate_limiter if scope.get('method') in {'GET', 'HEAD'}
                           else self.state.public_post_rate_limiter)
                key = (project, peer)
            retry_after = limiter.check(key)
            if retry_after is not None:
                response = JSONResponse(status_code=429, content={'error': {
                    'code': 'rate_limited', 'message': '请求过于频繁，请稍后再试'}},
                    headers={'Retry-After': str(retry_after)})
                await response(scope, receive, secure_send)
                return
        await self.app(scope, receive, secure_send)


def disk_usage(data_root: Path, storage_root: Path) -> dict[str, int]:
    """统计受管文件目录和导出目录的真实文件；排除数据库/日志，不跟随链接。"""
    data_root, storage_root = data_root.resolve(), storage_root.resolve()
    export_root = (data_root / 'exports').resolve()
    totals = {'student_upload_bytes': 0, 'excel_bytes': 0, 'export_bytes': 0, 'other_bytes': 0}
    seen = set()
    for root in dict.fromkeys([storage_root, export_root]):
        for directory, directories, filenames in os.walk(root, followlinks=False):
            directory = Path(directory)
            directories[:] = [name for name in directories if not (directory / name).is_symlink()
                              and (directory / name).resolve().is_relative_to(root)]
            for name in filenames:
                path = directory / name
                if path.is_symlink():
                    continue
                resolved = path.resolve()
                if resolved in seen or not resolved.is_relative_to(root):
                    continue
                try:
                    if not path.is_file():
                        continue
                    size = path.stat().st_size
                except FileNotFoundError:
                    continue  # 同时发生的失败回滚可能移除本次临时对象。
                seen.add(resolved)
                category = 'other_bytes'
                if resolved.is_relative_to(export_root):
                    category = 'export_bytes'
                elif resolved.is_relative_to(storage_root):
                    if path.suffix.lower() == '.bin':
                        category = 'student_upload_bytes'
                    elif path.suffix.lower() in {'.xls', '.xlsx'}:
                        category = 'excel_bytes'
                totals[category] += size
    return {'total_bytes': sum(totals.values()), **totals}
