"""Stage05F 仅本机合成预生产入口；不授予 production 启用或迁移权限。"""
from contextlib import contextmanager
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

from .runtime import public_origin, SECURITY_HEADERS
from .storage import has_reparse_component

MARKER = '.stage05f-synthetic.json'
FORMAT = 'homework-stage05f-synthetic-v1'
FIELDS = {'format', 'synthetic', 'production', 'root', 'data_root', 'origin', 'profile_id',
          'created_at', 'workers', 'bind_host', 'mode'}


def _safe_path(path, *, regular=False):
    path = Path(os.path.abspath(path))
    if has_reparse_component(path):
        raise RuntimeError('Stage05F 路径不得包含链接或重解析点')
    if path.exists():
        info = path.stat()
        if (regular and not stat.S_ISREG(info.st_mode)) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            raise RuntimeError('Stage05F 文件必须为单链接普通文件')
    return path


def _allowed_root(root):
    root = _safe_path(root)
    repository_runtime = Path(__file__).resolve().parents[2] / 'runtime'
    temporary = Path(tempfile.gettempdir()).resolve()
    if (not re.fullmatch(r'stage05f-[A-Za-z0-9][A-Za-z0-9_-]{0,100}', root.name)
            or not (root.parent == repository_runtime or root.is_relative_to(temporary))):
        raise RuntimeError('Stage05F 仅允许独立 runtime/stage05f-* 或临时合成目录')
    return root


def _origin(value):
    result = public_origin(value)
    parsed = urlsplit(result or '')
    try:
        loopback = ipaddress.ip_address(parsed.hostname or '').is_loopback
    except ValueError:
        loopback = False
    # 固定数字 loopback 避免 DNS、hosts 或 localhost 名称解析差异。
    if result != value or parsed.scheme != 'https' or not loopback or parsed.hostname != '127.0.0.1':
        raise RuntimeError('Stage05F 必须使用规范的固定 HTTPS 数字 loopback Origin')
    return result


def single_worker_settings(environ=None, argv=None):
    environ = os.environ if environ is None else environ
    argv = sys.argv if argv is None else argv
    for name in ('WEB_CONCURRENCY', 'UVICORN_WORKERS'):
        if name in environ and environ[name] != '1':
            raise RuntimeError('Stage05F 必须使用单 worker，禁止复制进程内并发额度')
    if environ.get('GUNICORN_CMD_ARGS'):
        raise RuntimeError('Stage05F 不接受 Gunicorn 或隐式多 worker 参数')
    for index, arg in enumerate(argv):
        if arg in {'--reload', '--reload=True'}:
            raise RuntimeError('Stage05F 禁止自动重载')
        if arg in {'--workers', '-w'} and (index + 1 >= len(argv) or argv[index + 1] != '1'):
            raise RuntimeError('Stage05F 必须使用单 worker')
        if (arg.startswith('--workers=') and arg != '--workers=1') or re.fullmatch(r'-w\d+', arg) and arg != '-w1':
            raise RuntimeError('Stage05F 必须使用单 worker')


def prepare_profile(root, *, origin='https://127.0.0.1:18443'):
    """仅创建不存在的新目录；绝不把既有业务目录标记成合成数据。"""
    root, origin = _allowed_root(root), _origin(origin)
    single_worker_settings()
    root.mkdir(parents=True, exist_ok=False)
    profile = {'format': FORMAT, 'synthetic': True, 'production': False, 'root': str(root),
               'data_root': str(root / 'data'), 'origin': origin, 'profile_id': uuid4().hex,
               'created_at': datetime.now(timezone.utc).isoformat(), 'workers': 1,
               'bind_host': '127.0.0.1', 'mode': 'direct-tls'}
    with (root / MARKER).open('x', encoding='utf-8') as stream:
        json.dump(profile, stream, ensure_ascii=False, indent=2)
    return profile


def load_profile(root):
    root = _allowed_root(root)
    marker = _safe_path(root / MARKER, regular=True)
    try:
        if marker.stat().st_size > 8192:
            raise ValueError
        value = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise RuntimeError('Stage05F 缺少有效合成环境标记') from None
    if (not isinstance(value, dict) or set(value) != FIELDS or value['format'] != FORMAT
            or value['synthetic'] is not True or value['production'] is not False
            or value['root'] != str(root) or value['data_root'] != str(root / 'data')
            or type(value['workers']) is not int or value['workers'] != 1
            or value['bind_host'] != '127.0.0.1' or value['mode'] != 'direct-tls'
            or not isinstance(value['profile_id'], str) or not re.fullmatch(r'[a-f0-9]{32}', value['profile_id'])
            or not isinstance(value['created_at'], str)):
        raise RuntimeError('Stage05F 合成标记内容不符，拒绝启动')
    _origin(value['origin'])
    _safe_path(root / 'data')
    _safe_path(root / 'data' / 'files')
    _safe_path(root / 'data' / 'exports')
    _safe_path(root / 'data' / 'app.sqlite3', regular=True)
    for suffix in ('-wal', '-shm', '-journal'):
        _safe_path(root / 'data' / ('app.sqlite3' + suffix), regular=True)
    return value


def validate_profile(profile, *, data_root, origin, storage_root=None):
    if not isinstance(profile, dict) or not isinstance(profile.get('root'), str):
        raise RuntimeError('Stage05F 必须提供显式合成预生产 profile')
    current = load_profile(profile['root'])
    if profile != current or _safe_path(data_root) != Path(current['data_root']) or origin != current['origin']:
        raise RuntimeError('Stage05F profile、数据目录与固定 Origin 不匹配')
    if storage_root is not None and _safe_path(storage_root) != Path(current['data_root']) / 'files':
        raise RuntimeError('Stage05F 文件目录必须位于合成数据根内')
    single_worker_settings()
    return current


@contextmanager
def worker_lock(profile):
    """操作系统文件锁在崩溃后释放；第二应用/进程不能分摊同一数据集的额度。"""
    if profile is None:
        yield
        return
    path = _safe_path(Path(profile['root']) / '.stage05f-worker.lock', regular=True)
    stream = path.open('a+b')
    locked = False
    try:
        if not path.stat().st_size:
            stream.write(b'1')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            raise RuntimeError('Stage05F 数据目录已有 worker 占用，拒绝并行启动') from None
        yield
    finally:
        if locked:
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


class PreproductionBoundaryMiddleware:
    """直接 TLS 模式：数字固定 Host、HTTPS 与真实 loopback socket 都必须满足。"""
    def __init__(self, app, *, profile):
        self.app, self.authority = app, urlsplit(profile['origin']).netloc.encode('ascii')

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        peer = scope.get('client')
        try:
            loopback = bool(peer) and ipaddress.ip_address(peer[0]).is_loopback
        except ValueError:
            loopback = False
        hosts = [value for name, value in scope.get('headers', []) if name.lower() == b'host']
        status = 403 if not loopback else 400 if scope.get('scheme') != 'https' else 421 if hosts != [self.authority] else None
        if status:
            body = b'{"error":{"code":"preproduction_boundary","message":"Local isolated HTTPS only"}}'
            headers = [(b'content-type', b'application/json'), (b'content-length', str(len(body)).encode()),
                       (b'cache-control', b'no-store')]
            headers += [(key.lower().encode(), value.encode()) for key, value in SECURITY_HEADERS.items()]
            await send({'type': 'http.response.start', 'status': status, 'headers': headers})
            await send({'type': 'http.response.body', 'body': body})
            return
        # 此 profile 不经过代理；转发头绝不参与速率/身份判断。
        scope = dict(scope, headers=[(k, v) for k, v in scope.get('headers', [])
                                     if k.lower() not in {b'forwarded', b'x-forwarded-for', b'x-forwarded-proto', b'x-real-ip'}])
        async def secure_send(message):
            if message['type'] == 'http.response.start':
                headers = list(message.get('headers', []))
                if not any(key.lower() == b'strict-transport-security' for key, _ in headers):
                    headers.append((b'strict-transport-security', b'max-age=300'))
                message = {**message, 'headers': headers}
            await send(message)
        await self.app(scope, receive, secure_send)
