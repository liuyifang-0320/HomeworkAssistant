"""入口容量使用真实并发 ASGI 任务与多线程 event loop，不触及生产。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event, Lock

import pytest

from app.operation_limits import OperationsCapacityMiddleware, heavy_request, request_category


HEAVY = '/api/public/projects/synthetic-project/submissions'


def scope(path=HEAVY, method='POST', **values):
    return {'type': 'http', 'path': path, 'method': method, **values}


async def call(app, request=None, *, receive=None, send=None):
    messages = []
    async def default_receive():
        return {'type': 'http.request', 'body': b'synthetic-multipart', 'more_body': False}
    async def default_send(message):
        messages.append(message)
    await app(request or scope(), receive or default_receive, send or default_send)
    return messages


async def ok(scope, receive, send):
    await receive()
    await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    await send({'type': 'http.response.body', 'body': b'ok'})


def status(messages):
    return messages[0]['status']


@pytest.mark.parametrize('request_scope,expected', [
    (scope(), True),
    (scope('/api/public/projects/project/submissions/'), True),
    (scope('/api/admin/course-tables/import'), True),
    (scope('/api/admin/course-tables/import/preview'), True),
    (scope('/api/admin/course-tables/import/confirm'), True),
    (scope('/api/admin/projects/id/exports'), True),
    (scope('/api/account/exports'), True),
    (scope('/api/public/projects/project', 'GET'), False),
    (scope('/api/admin/projects/id/exports/preview', 'GET'), False),
    (scope('/api/admin/projects/id/exports/export/file', 'GET'), False),
    (scope('/api/account/exports/id/download', 'GET'), False),
    (scope('/api/admin/course-tables', 'GET'), False),
    (scope('/api/admin/projects/drafts'), False),
    (scope('/api/auth/login'), False),
    (scope('/api/admin/course-tables/import/not-a-route'), False),
])
def test_heavy_routes_include_real_body_and_archive_work_but_not_downloads(request_scope, expected):
    assert heavy_request(request_scope) is expected


@pytest.mark.parametrize('values', [{'max_requests': 0}, {'max_requests': True},
                                   {'max_heavy_requests': -1}, {'max_heavy_requests': 1.5},
                                   {'max_import_requests': 0}, {'max_export_requests': True},
                                   {'retry_after': 0}, {'retry_after': '1'}])
def test_invalid_settings_fail_before_requests(values):
    with pytest.raises(ValueError):
        OperationsCapacityMiddleware(ok, **values)


def test_default_and_custom_settings():
    middleware = OperationsCapacityMiddleware(ok)
    assert middleware.max_requests == 16 and middleware.max_heavy_requests == 4
    assert middleware.max_import_requests == middleware.max_export_requests == 1
    assert status(asyncio.run(call(OperationsCapacityMiddleware(ok, max_requests=1)))) == 200


@pytest.mark.parametrize('path,method,maximum', [(HEAVY, 'POST', 4),
                                                ('/api/admin/projects', 'GET', 16),
                                                ('/api/admin/course-tables/import/preview', 'POST', 1),
                                                ('/api/admin/projects/id/exports', 'POST', 1)])
def test_default_limits_bound_actual_downstream_concurrency(path, method, maximum):
    async def scenario():
        admitted, release = asyncio.Event(), asyncio.Event()
        counts = {'active': 0, 'peak': 0, 'calls': 0}
        async def handler(request, receive, send):
            counts['active'] += 1
            counts['calls'] += 1
            counts['peak'] = max(counts['peak'], counts['active'])
            if counts['active'] == maximum:
                admitted.set()
            try:
                await release.wait()
                await ok(request, receive, send)
            finally:
                counts['active'] -= 1
        middleware = OperationsCapacityMiddleware(handler)
        pending = [asyncio.create_task(call(middleware, scope(path, method))) for _ in range(maximum)]
        try:
            await asyncio.wait_for(admitted.wait(), 3)
            assert status(await call(middleware, scope(path, method))) == 503
            assert counts['calls'] == counts['peak'] == maximum
        finally:
            release.set()
        completed = await asyncio.wait_for(asyncio.gather(*pending), 3)
        assert [status(item) for item in completed] == [200] * maximum
        assert counts['active'] == 0
    asyncio.run(scenario())


@pytest.mark.parametrize('held,rejected', [
    ('/api/admin/course-tables/import/preview', '/api/admin/course-tables/import/confirm'),
    ('/api/admin/course-tables/import', '/api/admin/course-tables/import/preview'),
    ('/api/admin/projects/id/exports', '/api/account/exports'),
    ('/api/account/exports', '/api/admin/projects/id/exports'),
])
def test_import_and_export_routes_share_category_budget_but_allow_uploads_and_reads(held, rejected):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def handler(request, receive, send):
            calls.append(request['path'])
            if request['path'] == held and len(calls) == 1:
                entered.set()
                await release.wait()
            await ok(request, receive, send)
        middleware = OperationsCapacityMiddleware(handler)
        active = asyncio.create_task(call(middleware, scope(held)))
        await asyncio.wait_for(entered.wait(), 3)
        async def unread_body():
            raise AssertionError('category-busy must not read body')
        assert status(await call(middleware, scope(rejected), receive=unread_body)) == 503
        assert calls == [held]
        assert status(await call(middleware, scope('/api/config', 'GET'))) == 200
        assert status(await call(middleware)) == 200
        other_category = '/api/account/exports' if request_category(scope(held)) == 'import' else '/api/admin/course-tables/import/preview'
        assert status(await call(middleware, scope(other_category))) == 200
        release.set()
        await asyncio.wait_for(active, 3)
        assert status(await call(middleware, scope(rejected))) == 200
    asyncio.run(scenario())


@pytest.mark.parametrize('path', [HEAVY, '/api/admin/course-tables/import/preview', '/api/account/exports'])
@pytest.mark.parametrize('failure', ['exception', 'cancel', 'send'])
def test_all_acquired_category_slots_release_on_failure_or_cancellation(path, failure):
    async def scenario():
        entered = asyncio.Event()
        attempts = []
        async def handler(request, receive, send):
            attempts.append(True)
            if len(attempts) == 1:
                if failure == 'exception':
                    raise RuntimeError('synthetic-category-error')
                if failure == 'cancel':
                    entered.set()
                    await asyncio.Future()
            await ok(request, receive, send)
        middleware = OperationsCapacityMiddleware(handler, max_requests=1, max_heavy_requests=1)
        async def broken_send(message):
            raise ConnectionError('synthetic-category-send')
        if failure == 'cancel':
            active = asyncio.create_task(call(middleware, scope(path)))
            await asyncio.wait_for(entered.wait(), 3)
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
        else:
            with pytest.raises(RuntimeError if failure == 'exception' else ConnectionError):
                await call(middleware, scope(path), send=broken_send if failure == 'send' else None)
        assert status(await call(middleware, scope(path))) == 200
        assert status(await call(middleware, scope('/api/config', 'GET'))) == 200
    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['global', 'heavy', 'import', 'export'])
def test_busy_response_failure_for_every_limit_releases_all_partially_acquired_slots(kind):
    async def scenario():
        held_path = {'global': '/api/config', 'heavy': HEAVY,
                     'import': '/api/admin/course-tables/import/preview', 'export': '/api/account/exports'}[kind]
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(request, receive, send):
            if not entered.is_set():
                entered.set()
                await release.wait()
            await ok(request, receive, send)
        middleware = OperationsCapacityMiddleware(handler, max_requests=1 if kind == 'global' else 4,
                                                   max_heavy_requests=1 if kind == 'heavy' else 4)
        active = asyncio.create_task(call(middleware, scope(held_path, 'GET' if kind == 'global' else 'POST')))
        await asyncio.wait_for(entered.wait(), 3)
        async def broken_send(message):
            raise ConnectionError('synthetic-rejection-disconnect')
        with pytest.raises(ConnectionError):
            await call(middleware, scope(held_path, 'GET' if kind == 'global' else 'POST'), send=broken_send)
        release.set()
        await asyncio.wait_for(active, 3)
        assert status(await call(middleware, scope(held_path, 'GET' if kind == 'global' else 'POST'))) == 200
    asyncio.run(scenario())


def test_heavy_busy_is_rejected_before_body_or_downstream_and_light_reads_continue():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        downstream, received = [], []
        async def handler(request, receive, send):
            downstream.append(request['path'])
            if heavy_request(request):
                entered.set()
                await release.wait()
            await ok(request, receive, send)
        middleware = OperationsCapacityMiddleware(handler, max_requests=2, max_heavy_requests=1, retry_after=3)
        active = asyncio.create_task(call(middleware))
        await asyncio.wait_for(entered.wait(), 3)
        async def unread_body():
            received.append(True)
            raise AssertionError('busy request must not read multipart')
        rejected = await call(middleware, receive=unread_body)
        assert status(rejected) == 503
        assert not received and downstream == [HEAVY]
        headers = dict(rejected[0]['headers'])
        assert headers[b'retry-after'] == b'3' and headers[b'cache-control'] == b'no-store'
        assert headers[b'x-content-type-options'] == b'nosniff'
        assert json.loads(rejected[1]['body'])['error']['code'] == 'capacity_busy'
        assert status(await call(middleware, scope('/api/admin/projects', 'GET'))) == 200
        release.set()
        assert status(await asyncio.wait_for(active, 3)) == 200
        assert status(await call(middleware)) == 200
    asyncio.run(scenario())


def test_total_request_limit_rejects_even_light_reads_before_body():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(request, receive, send):
            entered.set()
            await release.wait()
            await ok(request, receive, send)
        middleware = OperationsCapacityMiddleware(handler, max_requests=1, max_heavy_requests=4)
        active = asyncio.create_task(call(middleware, scope('/api/admin/projects', 'GET')))
        await asyncio.wait_for(entered.wait(), 3)
        async def unread_body():
            raise AssertionError('global busy must not consume any body')
        assert status(await call(middleware, scope('/api/health', 'GET'), receive=unread_body)) == 503
        release.set()
        await asyncio.wait_for(active, 3)
        assert status(await call(middleware)) == 200
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['handler', 'send', 'disconnect'])
def test_handler_send_and_disconnect_failures_release_both_semaphores(failure):
    attempts = []
    async def handler(request, receive, send):
        attempts.append(True)
        if len(attempts) == 1:
            if failure == 'handler':
                raise RuntimeError('synthetic-handler-error')
            if failure == 'disconnect':
                assert (await receive())['type'] == 'http.disconnect'
                return
        await ok(request, receive, send)
    middleware = OperationsCapacityMiddleware(handler, max_requests=1, max_heavy_requests=1)
    async def broken_send(message):
        raise ConnectionError('synthetic-disconnect-during-send')
    async def disconnected_receive():
        return {'type': 'http.disconnect'}
    if failure == 'disconnect':
        asyncio.run(call(middleware, receive=disconnected_receive))
    else:
        with pytest.raises(RuntimeError if failure == 'handler' else ConnectionError):
            asyncio.run(call(middleware, send=broken_send if failure == 'send' else None))
    assert status(asyncio.run(call(middleware))) == 200


def test_task_cancellation_releases_before_next_request():
    async def scenario():
        entered = asyncio.Event()
        attempts = []
        async def handler(request, receive, send):
            attempts.append(True)
            if len(attempts) == 1:
                entered.set()
                await asyncio.Future()
            await ok(request, receive, send)
        middleware = OperationsCapacityMiddleware(handler, max_requests=1, max_heavy_requests=1)
        active = asyncio.create_task(call(middleware))
        await asyncio.wait_for(entered.wait(), 3)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert status(await call(middleware)) == 200
    asyncio.run(scenario())


def test_rejected_response_send_failure_does_not_leak_global_slot():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(request, receive, send):
            if heavy_request(request):
                entered.set()
                await release.wait()
            await ok(request, receive, send)
        middleware = OperationsCapacityMiddleware(handler, max_requests=2, max_heavy_requests=1)
        active = asyncio.create_task(call(middleware))
        await asyncio.wait_for(entered.wait(), 3)
        async def broken_send(message):
            raise ConnectionError('synthetic-busy-disconnect')
        with pytest.raises(ConnectionError):
            await call(middleware, send=broken_send)
        assert status(await call(middleware, scope('/api/config', 'GET'))) == 200
        release.set()
        await asyncio.wait_for(active, 3)
        assert status(await call(middleware)) == 200
    asyncio.run(scenario())


def test_stream_and_background_lifetime_remain_inside_global_slot():
    async def scenario():
        response_ended, finish_background = asyncio.Event(), asyncio.Event()
        async def handler(request, receive, send):
            await ok(request, receive, send)
            response_ended.set()
            await finish_background.wait()
        middleware = OperationsCapacityMiddleware(handler, max_requests=1, max_heavy_requests=1)
        active = asyncio.create_task(call(middleware))
        await asyncio.wait_for(response_ended.wait(), 3)
        assert status(await call(middleware, scope('/api/config', 'GET'))) == 503
        finish_background.set()
        await asyncio.wait_for(active, 3)
    asyncio.run(scenario())


def test_shared_instance_enforces_limit_across_distinct_eventloop_threads():
    entered, release, mutex = Event(), Event(), Lock()
    counts = {'active': 0, 'peak': 0}
    async def handler(request, receive, send):
        with mutex:
            counts['active'] += 1
            counts['peak'] = max(counts['peak'], counts['active'])
            entered.set()
        try:
            while not release.is_set():
                await asyncio.sleep(0.005)
            await ok(request, receive, send)
        finally:
            with mutex:
                counts['active'] -= 1
    middleware = OperationsCapacityMiddleware(handler, max_requests=4, max_heavy_requests=1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        owner = pool.submit(lambda: asyncio.run(call(middleware)))
        try:
            assert entered.wait(3)
            rejected = [pool.submit(lambda: asyncio.run(call(middleware))) for _ in range(3)]
            assert [status(f.result(timeout=3)) for f in rejected] == [503, 503, 503]
            assert counts['peak'] == 1
        finally:
            release.set()
        assert status(owner.result(timeout=3)) == 200
        assert status(pool.submit(lambda: asyncio.run(call(middleware))).result(timeout=3)) == 200
    assert counts['active'] == 0 and counts['peak'] == 1


@pytest.mark.parametrize('kind', ['lifespan', 'websocket'])
def test_non_http_is_passed_through_without_reading_http_capacity(kind):
    forwarded = []
    async def handler(request, receive, send):
        forwarded.append(request['type'])
    middleware = OperationsCapacityMiddleware(handler, max_requests=1, max_heavy_requests=1)
    assert middleware.requests.acquire(False)
    try:
        asyncio.run(call(middleware, {'type': kind}))
    finally:
        middleware.requests.release()
    assert forwarded == [kind]
