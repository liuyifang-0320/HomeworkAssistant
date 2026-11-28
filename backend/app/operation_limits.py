"""本地运营模式的进程内入口容量保护；在读取请求体前拒绝繁忙请求。"""
import json
import re
from threading import BoundedSemaphore

from .runtime import SECURITY_HEADERS


def request_category(scope):
    if scope.get('method', '').upper() != 'POST':
        return None
    path = scope.get('path', '').rstrip('/')
    if re.fullmatch(r'/api/public/projects/[^/]+/submissions', path):
        return 'upload'
    if path in {'/api/admin/course-tables/import', '/api/admin/course-tables/import/preview',
                '/api/admin/course-tables/import/confirm'}:
        return 'import'
    if path == '/api/account/exports' or re.fullmatch(r'/api/admin/projects/[^/]+/exports', path):
        return 'export'
    return None


def heavy_request(scope):
    return request_category(scope) is not None


class OperationsCapacityMiddleware:
    """无队列、无跨线程 asyncio 锁。默认总16/重活4/导入1/导出1，仅本地评审初值。

    每个 ASGI 应用实例/进程独立计数；不能把多个 worker 各自的上限当成整机上限。
    ASGI 请求生命周期包含流式响应和 BackgroundTasks，下游退出才释放名额。
    """
    def __init__(self, app, *, max_requests=16, max_heavy_requests=4,
                 max_import_requests=1, max_export_requests=1, retry_after=1):
        for value in (max_requests, max_heavy_requests, max_import_requests, max_export_requests, retry_after):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError('请求容量和重试间隔必须为正整数')
        self.app = app
        self.max_requests, self.max_heavy_requests = max_requests, max_heavy_requests
        self.max_import_requests, self.max_export_requests = max_import_requests, max_export_requests
        self.retry_after = retry_after
        self.requests = BoundedSemaphore(max_requests)
        self.heavy = BoundedSemaphore(max_heavy_requests)
        self.imports = BoundedSemaphore(max_import_requests)
        self.exports = BoundedSemaphore(max_export_requests)
        self.busy_body = json.dumps({'error': {'code': 'capacity_busy',
                                              'message': '服务当前繁忙，请稍后重试'}},
                                    ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    async def busy(self, send):
        headers = [(b'content-type', b'application/json; charset=utf-8'),
                   (b'content-length', str(len(self.busy_body)).encode('ascii')),
                   (b'cache-control', b'no-store'),
                   (b'retry-after', str(self.retry_after).encode('ascii'))]
        headers.extend((key.lower().encode('ascii'), value.encode('ascii'))
                       for key, value in SECURITY_HEADERS.items())
        await send({'type': 'http.response.start', 'status': 503, 'headers': headers})
        await send({'type': 'http.response.body', 'body': self.busy_body})

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        if not self.requests.acquire(blocking=False):
            await self.busy(send)
            return
        acquired = [self.requests]
        try:
            category = request_category(scope)
            required = [self.heavy] if category is not None else []
            if category == 'import':
                required.append(self.imports)
            elif category == 'export':
                required.append(self.exports)
            for limiter in required:
                if not limiter.acquire(blocking=False):
                    # 繁忙响应不占已取得的名额；不读取正文、不进入框架解析或下游。
                    for previous in reversed(acquired):
                        previous.release()
                    acquired.clear()
                    await self.busy(send)
                    return
                acquired.append(limiter)
            await self.app(scope, receive, send)
        finally:
            for limiter in reversed(acquired):
                limiter.release()
