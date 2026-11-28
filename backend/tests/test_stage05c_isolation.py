"""Stage05C：临时合成数据上的真实 HTTP、SQLite、文件与任务隔离合同。

不读取 runtime，不替换认证依赖，不访问线上；A/B 同名课程及相同身份是刻意的。
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import openpyxl
import pytest
from fastapi.testclient import TestClient
from fastapi import HTTPException

from app.db import Database
from app.main import create_app
from app.tenancy import TenantContext


TOKENS = {side: 'stage05c-synthetic-' + side + '-' + 'x' * 40 for side in ('A', 'B')}
CONTEXTS = {side: TenantContext(user_id='owner-' + side, workspace_id='workspace-' + side)
            for side in ('A', 'B')}
ADMIN_ROUTES = {
    ('GET', '/api/admin/storage'),
    ('POST', '/api/admin/projects/drafts'),
    ('GET', '/api/admin/projects/drafts/current'),
    ('GET', '/api/admin/projects/drafts/{project_id}'),
    ('PUT', '/api/admin/projects/drafts/{project_id}'),
    ('DELETE', '/api/admin/projects/drafts/{project_id}'),
    ('GET', '/api/admin/projects'),
    ('GET', '/api/admin/projects/{project_id}'),
    ('GET', '/api/admin/projects/{project_id}/submissions/{submission_id}/file'),
    ('GET', '/api/admin/projects/{project_id}/exports/preview'),
    ('POST', '/api/admin/projects/{project_id}/exports'),
    ('GET', '/api/admin/projects/{project_id}/exports/{export_id}/file'),
    ('PATCH', '/api/admin/projects/{project_id}'),
    ('POST', '/api/admin/projects'),
    ('POST', '/api/admin/course-tables/import/preview'),
    ('POST', '/api/admin/course-tables/import/confirm'),
    ('POST', '/api/admin/course-tables'),
    ('POST', '/api/admin/course-tables/import'),
    ('GET', '/api/admin/course-tables'),
    ('GET', '/api/admin/course-tables/{table_id}/workbook'),
    ('GET', '/api/admin/course-tables/{table_id}'),
}


class Browser:
    """同一个真 ASGI 应用的两个凭证；不修改 TestClient 的共享默认头。"""
    def __init__(self, client, side):
        self.client, self.side = client, side

    def request(self, method, path, **kwargs):
        headers = {'Authorization': 'Bearer ' + TOKENS[self.side]}
        headers.update(kwargs.pop('headers', {}))
        return self.client.request(method, path, headers=headers, **kwargs)

    def get(self, path, **kwargs):
        return self.request('GET', path, **kwargs)

    def post(self, path, **kwargs):
        return self.request('POST', path, **kwargs)

    def put(self, path, **kwargs):
        return self.request('PUT', path, **kwargs)

    def patch(self, path, **kwargs):
        return self.request('PATCH', path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request('DELETE', path, **kwargs)


def workbook(marker='同名班级'):
    book = openpyxl.Workbook()
    for row in [['学号', '姓名', '班级'], ['001', '合成甲', marker], ['002', '合成乙', marker]]:
        book.active.append(row)
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


def require(response, status):
    assert response.status_code == status, (response.status_code, response.text)
    return response.json() if response.content else None


def import_table(browser, *, content=None, fields=None, legacy=False, key=None):
    content = workbook() if content is None else content
    if legacy:
        return browser.post('/api/admin/course-tables/import', data={'name': '同名课程', **(fields or {})},
                            files={'file': ('同名名单.xlsx', content)})
    preview = require(browser.post('/api/admin/course-tables/import/preview',
                                  data={'name': '同名课程'}, files={'file': ('同名名单.xlsx', content)}), 200)
    selection = deepcopy(preview['selection'])
    selection['columns'] = [{'column': item['column'], 'kind': item['kind']} for item in preview['columns']]
    return browser.post('/api/admin/course-tables/import/confirm',
                        data={'name': '同名课程', 'selection': json.dumps(selection, ensure_ascii=False),
                              'request_id': key or uuid4().hex, **(fields or {})},
                        files={'file': ('同名名单.xlsx', content)})


def draft(browser, payload=None):
    return require(browser.post('/api/admin/projects/drafts', json={'payload': payload or {}}), 201)


def project_payload(draft_id, table_id, assignment='本次作业'):
    return {'draft_id': draft_id, 'course_table_id': table_id, 'name': '同名作业',
            'assignment_column_name': assignment, 'deadline': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            'allowed_extensions': ['txt'], 'naming_tokens': ['学号', '_', '姓名'],
            'submission_fields': ['学号', '姓名'], 'allow_resubmit': True}


def create_project(browser, table, assignment='本次作业'):
    payload = project_payload(draft(browser)['id'], table['id'], assignment)
    return require(browser.post('/api/admin/projects', json=payload), 201), payload


def submit(client, project, content, *, request_id=None, fields=None, extra=None):
    return client.post('/api/public/projects/' + project['public_token'] + '/submissions',
                       data={'fields': json.dumps(fields or {'学号': '001', '姓名': '合成甲'}, ensure_ascii=False),
                             'request_id': request_id or uuid4().hex, **(extra or {})},
                       files={'file': ('same-name.txt', content)})


def export(browser, project):
    url = '/api/admin/projects/' + project['id'] + '/exports'
    preview = require(browser.get(url + '/preview'), 200)
    result = browser.post(url, json={'snapshot_id': preview['snapshot_id']})
    assert result.status_code in {200, 201}, result.text
    result = result.json()
    package = browser.get(url + '/' + result['export_id'] + '/file')
    assert package.status_code == 200, package.text
    return result, package.content


def state(env):
    """每个拒绝同时核对全库与持久对象 SHA；不只看状态码。"""
    with env.db.connect() as conn:
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        rows = {name: sorted((tuple(row) for row in conn.execute('SELECT * FROM "' + name + '"')), key=repr)
                for name in names}
    files = {path.relative_to(env.root).as_posix(): sha256(path.read_bytes()).hexdigest()
             for folder in [env.root / 'files', env.root / 'exports'] if folder.exists()
             for path in folder.rglob('*') if path.is_file()}
    return rows, files


def reject_unchanged(env, method, path, browser, *, statuses=(404,), **kwargs):
    before = state(env)
    response = browser.request(method, path, **kwargs)
    assert response.status_code in statuses, (method, path, response.status_code, response.text)
    assert state(env) == before, (method, path, '拒绝后数据库或持久对象变化')
    if path.startswith('/api/'):
        assert response.headers.get('cache-control') in {'no-store', 'private, no-store'}
    return response


@pytest.fixture
def tenants(tmp_path, monkeypatch):
    for name in ['APP_STORAGE_DIR', 'ADMIN_TOKEN', 'PUBLIC_RATE_LIMIT', 'PUBLIC_BASE_URL']:
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / 'synthetic-data'
    db = Database(root / 'app.sqlite3')
    db.initialize()
    for ctx in CONTEXTS.values():
        db.provision_workspace(ctx.user_id, ctx.workspace_id)
    dist = tmp_path / 'frontend-dist'
    dist.mkdir()
    (dist / 'index.html').write_text('<!DOCTYPE html><html><body>隔离测试</body></html>', encoding='utf-8')
    app = create_app(root, admin_token='unused-legacy-' + 'z' * 40, frontend_dist=dist,
                     admin_credentials={TOKENS[side]: ctx for side, ctx in CONTEXTS.items()},
                     public_get_rate_limit=10000, public_post_rate_limit=10000)
    with TestClient(app) as client:
        env = SimpleNamespace(root=root, db=db, client=client, browsers={}, sides={})
        for side in ('A', 'B'):
            browser = env.browsers[side] = Browser(client, side)
            table = require(import_table(browser), 201)
            project, payload = create_project(browser, table)
            submission = require(submit(client, project, ('only-' + side).encode()), 201)
            with db.connect() as conn:
                row = dict(conn.execute('SELECT * FROM submissions WHERE project_id=?', (project['id'],)).fetchone())
            result, package = export(browser, project)
            pending = draft(browser, {'courseId': table['id'], 'name': '同名草稿'})
            env.sides[side] = SimpleNamespace(table=table, project=project, payload=payload,
                                              receipt=submission, submission=row, export=result,
                                              package=package, draft=pending)
        yield env


def test_admin_route_inventory_and_all_entries_require_real_credential(tenants):
    env = tenants
    actual = {(method, route.path) for route in env.client.app.routes if getattr(route, 'path', '').startswith('/api/admin/')
              for method in route.methods}
    assert actual == ADMIN_ROUTES
    assert len(actual) == 21
    values = {'project_id': env.sides['B'].project['id'], 'table_id': env.sides['B'].table['id'],
              'submission_id': env.sides['B'].submission['id'], 'export_id': env.sides['B'].export['export_id']}
    for method, template in sorted(ADMIN_ROUTES):
        for forged in ({}, {'X-Workspace-ID': 'workspace-B', 'X-User-ID': 'owner-B'},
                       {'Authorization': 'Bearer ' + env.sides['B'].project['public_token']}):
            reject_unchanged(env, method, template.format(**values), env.client,
                             statuses=(401,), headers=forged)


def test_controlled_legacy_credential_cannot_claim_new_workspace(tenants):
    env = tenants
    headers = {'Authorization': 'Bearer unused-legacy-' + 'z' * 40}
    assert env.client.get('/api/admin/projects', headers=headers).json() == []
    assert env.client.get('/api/admin/course-tables', headers=headers).json() == []
    for side in ['A', 'B']:
        reject_unchanged(env, 'GET', '/api/admin/projects/' + env.sides[side].project['id'], env.client, headers=headers)
        reject_unchanged(env, 'GET', '/api/admin/course-tables/' + env.sides[side].table['id'], env.client, headers=headers)


@pytest.mark.parametrize('side', ['A', 'B'])
def test_owner_success_paths_lists_statistics_excel_and_teacher_zip(tenants, side):
    env, mine, other = tenants, tenants.sides[side], tenants.sides['B' if side == 'A' else 'A']
    browser = env.browsers[side]
    assert [item['id'] for item in require(browser.get('/api/admin/projects'), 200)] == [mine.project['id']]
    assert [item['id'] for item in require(browser.get('/api/admin/course-tables'), 200)] == [mine.table['id']]
    assert require(browser.get('/api/admin/projects/drafts/current'), 200)['id'] == mine.draft['id']
    assert require(browser.get('/api/admin/projects/drafts/' + mine.draft['id']), 200)['id'] == mine.draft['id']
    detail = require(browser.get('/api/admin/projects/' + mine.project['id']), 200)
    assert detail['roster_snapshot'][0]['student_id'] != other.project['roster_snapshot'][0]['student_id']
    download = browser.get('/api/admin/projects/' + mine.project['id'] + '/submissions/' + mine.submission['id'] + '/file')
    assert download.status_code == 200 and download.content == ('only-' + side).encode()
    stats = require(browser.get('/api/admin/storage'), 200)
    assert stats['student_upload_bytes'] == len(('only-' + side).encode())
    for forbidden in ['disk_free', 'free_bytes', 'root', 'workspace_count', 'user_count']:
        assert forbidden not in stats
    excel = browser.get('/api/admin/course-tables/' + mine.table['id'] + '/workbook')
    assert excel.status_code == 200
    book = openpyxl.load_workbook(BytesIO(excel.content))
    try:
        rows = list(book.active.values)
        assert rows[1][-1] == '✓' and rows[2][-1] is None
    finally:
        book.close()
    with ZipFile(BytesIO(mine.package)) as archive:
        text_members = [name for name in archive.namelist() if name.endswith('.txt')]
        assert len(text_members) == 1
        assert archive.read(text_members[0]) == ('only-' + side).encode()
        assert ('only-' + ('B' if side == 'A' else 'A')).encode() not in mine.package
    replay = browser.post('/api/admin/projects', json=mine.payload)
    assert replay.status_code == 200 and replay.json()['id'] == mine.project['id']
    require(browser.put('/api/admin/projects/drafts/' + mine.draft['id'],
                        json={'payload': {'courseId': mine.table['id'], 'step': 2}}), 200)
    assert require(browser.patch('/api/admin/projects/' + mine.project['id'], json={'status': 'closed'}), 200)['status'] == 'closed'
    assert require(browser.patch('/api/admin/projects/' + mine.project['id'], json={'status': 'active'}), 200)['status'] == 'active'
    empty = require(browser.post('/api/admin/course-tables', json={'name': '本域空表'}), 201)
    assert require(browser.get('/api/admin/course-tables/' + empty['id']), 200)['students'] == []
    compatibility = require(import_table(browser, legacy=True), 201)
    assert compatibility['id'] != mine.table['id']
    disposable = draft(browser)
    assert browser.delete('/api/admin/projects/drafts/' + disposable['id']).status_code == 204


@pytest.mark.parametrize('side', ['A', 'B'])
def test_every_foreign_resource_route_rejects_without_side_effect(tenants, side):
    env, browser = tenants, tenants.browsers[side]
    other = env.sides['B' if side == 'A' else 'A']
    pid, did, tid = other.project['id'], other.draft['id'], other.table['id']
    cases = [
        ('GET', '/api/admin/projects/drafts/' + did, {}),
        ('PUT', '/api/admin/projects/drafts/' + did, {'json': {'payload': {'name': '越权覆盖'}}}),
        ('DELETE', '/api/admin/projects/drafts/' + did, {}),
        ('GET', '/api/admin/projects/' + pid, {}),
        ('GET', '/api/admin/projects/' + pid + '/submissions/' + other.submission['id'] + '/file', {}),
        ('GET', '/api/admin/projects/' + pid + '/exports/preview', {}),
        ('POST', '/api/admin/projects/' + pid + '/exports', {'json': {'snapshot_id': other.export['snapshot_id']}}),
        ('GET', '/api/admin/projects/' + pid + '/exports/' + other.export['export_id'] + '/file', {}),
        ('PATCH', '/api/admin/projects/' + pid, {'json': {'status': 'closed'}}),
        ('POST', '/api/admin/projects', {'json': other.payload}),
        ('GET', '/api/admin/course-tables/' + tid + '/workbook', {}),
        ('GET', '/api/admin/course-tables/' + tid, {}),
    ]
    for method, path, kwargs in cases:
        response = reject_unchanged(env, method, path, browser, **kwargs)
        assert response.json() == {'error': {'code': 'not_found', 'message': '内容不存在或尚未开放'}}


@pytest.mark.parametrize('side', ['A', 'B'])
def test_cross_parent_child_unknown_ids_and_fake_workspace_headers(tenants, side):
    env, browser = tenants, tenants.browsers[side]
    mine, other = env.sides[side], env.sides['B' if side == 'A' else 'A']
    for parent, child in [(mine.project, other), (other.project, mine)]:
        for suffix in ['/submissions/' + child.submission['id'] + '/file',
                       '/exports/' + child.export['export_id'] + '/file']:
            reject_unchanged(env, 'GET', '/api/admin/projects/' + parent['id'] + suffix, browser)
    for path in ['/api/admin/projects/' + uuid4().hex, '/api/admin/course-tables/' + uuid4().hex,
                 '/api/admin/projects/drafts/' + uuid4().hex]:
        reject_unchanged(env, 'GET', path, browser)
    forged = {'X-Workspace-ID': 'workspace-' + ('B' if side == 'A' else 'A'),
              'X-User-ID': 'owner-' + ('B' if side == 'A' else 'A'), 'X-Role': 'superadmin'}
    assert require(browser.get('/api/admin/projects/' + mine.project['id'], headers=forged), 200)['id'] == mine.project['id']
    reject_unchanged(env, 'GET', '/api/admin/projects/' + other.project['id'], browser, headers=forged,
                     params={'workspace_id': forged['X-Workspace-ID'], 'user_id': forged['X-User-ID']})
    reject_unchanged(env, 'GET', '/api/admin/course-tables/' + other.table['id'], browser, headers=forged)


@pytest.mark.parametrize('side', ['A', 'B'])
def test_cross_workspace_creation_and_nested_draft_references(tenants, side):
    env, browser = tenants, tenants.browsers[side]
    mine, other = env.sides[side], env.sides['B' if side == 'A' else 'A']
    cases = [project_payload(mine.draft['id'], other.table['id']),
             project_payload(other.draft['id'], mine.table['id']),
             {**mine.payload, 'course_table_id': other.table['id']},
             project_payload(other.project['id'], mine.table['id'])]
    for payload in cases:
        reject_unchanged(env, 'POST', '/api/admin/projects', browser, json=payload)
    for payload in [{'courseId': other.table['id']}, {'course_table_id': other.table['id']},
                    {'nested': {'courseId': other.table['id']}},
                    {'nested': [{'course_table_id': other.table['id']}]}]:
        reject_unchanged(env, 'POST', '/api/admin/projects/drafts', browser, json={'payload': payload}, statuses=(404, 422))
        reject_unchanged(env, 'PUT', '/api/admin/projects/drafts/' + mine.draft['id'], browser,
                         json={'payload': payload}, statuses=(404, 422))


@pytest.mark.parametrize('field', ['workspace_id', 'user_id', 'owner_id'])
def test_top_level_owner_fields_cannot_change_authority(tenants, field):
    env, mine = tenants, tenants.sides['A']
    b = tenants.browsers['A']
    for method, path, payload in [
        ('POST', '/api/admin/course-tables', {'name': '伪造归属'}),
        ('POST', '/api/admin/projects/drafts', {'payload': {}}),
        ('PUT', '/api/admin/projects/drafts/' + mine.draft['id'], {'payload': {}}),
        ('POST', '/api/admin/projects', mine.payload),
        ('PATCH', '/api/admin/projects/' + mine.project['id'], {'status': 'closed'}),
        ('POST', '/api/admin/projects/' + mine.project['id'] + '/exports', {'snapshot_id': mine.export['snapshot_id']}),
    ]:
        reject_unchanged(env, method, path, b, json={**payload, field: 'workspace-B' if field == 'workspace_id' else 'owner-B'},
                         statuses=(422,))


def test_multipart_workspace_values_and_same_import_key_are_server_scoped(tenants):
    env = tenants
    key = uuid4().hex
    results = {}
    contents = {side: workbook('班级-' + side) for side in ['A', 'B']}
    for side in ['A', 'B']:
        browser = env.browsers[side]
        response = import_table(browser, content=contents[side], key=key,
                                fields={'workspace_id': 'workspace-' + ('B' if side == 'A' else 'A'),
                                        'user_id': 'owner-' + ('B' if side == 'A' else 'A')})
        results[side] = require(response, 201)
    assert results['A']['id'] != results['B']['id']
    with env.db.connect() as conn:
        rows = list(conn.execute('SELECT workspace_id,id FROM course_tables WHERE import_request_id=?', (key,)))
    assert {tuple(row) for row in rows} == {('workspace-' + side, results[side]['id']) for side in ['A', 'B']}
    for side in ['A', 'B']:
        replay = require(import_table(env.browsers[side], content=contents[side], key=key), 200)
        assert replay['id'] == results[side]['id']


def test_public_tokens_are_minimal_and_receipt_token_stays_with_its_project(tenants):
    env, a, b = tenants, tenants.sides['A'], tenants.sides['B']
    private_keys = {'workspace_id', 'user_id', 'owner_id', 'students', 'roster_snapshot', 'storage_path', 'storage_key',
                    'source_storage_key', 'current_file_object_id', 'file_object_id', 'naming_tokens', 'creation_payload_json'}
    for mine, other in [(a, b), (b, a)]:
        response = env.client.get('/api/public/projects/' + mine.project['public_token'])
        assert response.status_code == 200
        assert not set(response.json()) & private_keys
        assert '合成甲' not in response.text and '合成乙' not in response.text
        receipt_url = '/api/public/projects/' + mine.project['public_token'] + '/receipts/'
        receipt = require(env.client.get(receipt_url + mine.receipt['receipt_token']), 200)
        assert not set(receipt) & (private_keys | {'student_id', 'normalized_filename', '学号', '姓名'})
        reject_unchanged(env, 'GET', receipt_url + other.receipt['receipt_token'], env.client)
        for path in ['/api/admin/projects/' + mine.project['id'], '/api/admin/course-tables/' + mine.table['id'],
                     '/api/admin/projects/' + mine.project['id'] + '/exports/preview']:
            reject_unchanged(env, 'GET', path, env.client, statuses=(401,),
                             headers={'Authorization': 'Bearer ' + mine.project['public_token']})
    with env.db.connect() as conn:
        draft_token = conn.execute('SELECT public_token FROM projects WHERE id=?', (a.draft['id'],)).fetchone()[0]
    reject_unchanged(env, 'GET', '/api/public/projects/' + draft_token, env.client)


def test_public_submission_ignores_forged_tenant_and_same_key_is_project_scoped(tenants):
    env, key = tenants, uuid4().hex
    results = {}
    for side in ['A', 'B']:
        mine = env.sides[side]
        results[side] = require(submit(env.client, mine.project, ('second-' + side).encode(), request_id=key,
                                      extra={'workspace_id': 'workspace-' + ('B' if side == 'A' else 'A'),
                                             'student_id': env.sides['B' if side == 'A' else 'A'].submission['student_id']}), 201)
    assert results['A']['receipt_token'] != results['B']['receipt_token']
    with env.db.connect() as conn:
        rows = [dict(row) for row in conn.execute('SELECT * FROM submissions WHERE request_id=?', (key,))]
    assert {row['workspace_id'] for row in rows} == {'workspace-A', 'workspace-B'}
    assert len(rows) == 2
    for side in ['A', 'B']:
        row = next(row for row in rows if row['workspace_id'] == 'workspace-' + side)
        assert row['project_id'] == env.sides[side].project['id']
        assert row['student_id'] == env.sides[side].submission['student_id']


@pytest.mark.parametrize('table,column', [('users', 'id'), ('workspaces', 'id')])
def test_disabled_owner_or_workspace_denies_management_and_public_writes(tenants, table, column):
    env, mine = tenants, tenants.sides['A']
    value = 'owner-A' if table == 'users' else 'workspace-A'
    with env.db.connect() as conn:
        conn.execute(f'UPDATE {table} SET status=? WHERE {column}=?', ('suspended', value))
    try:
        reject_unchanged(env, 'GET', '/api/admin/projects', env.browsers['A'], statuses=(401,))
        reject_unchanged(env, 'PATCH', '/api/admin/projects/' + mine.project['id'], env.browsers['A'],
                         statuses=(401,), json={'status': 'closed'})
        reject_unchanged(env, 'GET', '/api/public/projects/' + mine.project['public_token'], env.client)
        before = state(env)
        assert submit(env.client, mine.project, b'disabled-write').status_code == 404
        assert state(env) == before
        assert env.browsers['B'].get('/api/admin/projects/' + env.sides['B'].project['id']).status_code == 200
    finally:
        with env.db.connect() as conn:
            conn.execute(f'UPDATE {table} SET status=? WHERE {column}=?', ('active', value))


def test_no_unimplemented_mutation_or_raw_storage_route_opens_a_backdoor(tenants):
    env, b = tenants, tenants.sides['B']
    for method, path in [
        ('DELETE', '/api/admin/course-tables/' + b.table['id']),
        ('PATCH', '/api/admin/course-tables/' + b.table['id']),
        ('DELETE', '/api/admin/projects/' + b.project['id']),
        ('GET', '/api/admin/files/' + b.submission['storage_path']),
        ('GET', '/files/' + b.submission['storage_path']),
        ('GET', '/runtime/app.sqlite3'),
        ('GET', '/exports/' + b.export['export_id'] + '.zip'),
        ('GET', '/api/public/projects/' + b.project['public_token'] + '/students'),
    ]:
        reject_unchanged(env, method, path, env.browsers['A'], statuses=(404, 405))


def test_parallel_import_keys_are_independent_and_same_workspace_replays_atomically(tenants):
    env, key = tenants, uuid4().hex
    # 固定同一份 bytes，避免不同生成时间改变 Excel 指纹。
    content = workbook()
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda side: (side, import_table(env.browsers[side], content=content, key=key)),
                                  ['A', 'B', 'A', 'B']))
    for side in ['A', 'B']:
        values = [response for owner, response in responses if owner == side]
        assert sorted(response.status_code for response in values) == [200, 201]
        assert len({response.json()['id'] for response in values}) == 1
    assert responses[0][1].json()['id'] != responses[1][1].json()['id']
    with env.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM course_tables WHERE import_request_id=?', (key,)).fetchone()[0] == 2


def test_failed_submission_rolls_back_database_files_excel_and_other_workspace(tenants):
    env, a = tenants, tenants.sides['A']
    with env.db.connect() as conn:
        conn.execute("CREATE TRIGGER isolation_injected_failure BEFORE INSERT ON submissions "
                     "WHEN NEW.workspace_id='workspace-A' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
    before = state(env)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            submit(env.client, a.project, b'new-version-must-rollback')
        assert state(env) == before
    finally:
        with env.db.connect() as conn:
            conn.execute('DROP TRIGGER isolation_injected_failure')
    assert submit(env.client, a.project, b'new-version-after-recovery').status_code == 201
    assert env.browsers['B'].get('/api/admin/projects/' + env.sides['B'].project['id']).json()['submissions'][0]['id'] == env.sides['B'].submission['id']


def test_failed_export_rolls_back_archive_file_ledger_task_and_all_workspace_rows(tenants):
    env, a = tenants, tenants.sides['A']
    require(env.browsers['A'].patch('/api/admin/projects/' + a.project['id'], json={'status': 'closed'}), 200)
    preview = require(env.browsers['A'].get('/api/admin/projects/' + a.project['id'] + '/exports/preview'), 200)
    with env.db.connect() as conn:
        conn.execute("CREATE TRIGGER isolation_export_failure BEFORE INSERT ON project_exports "
                     "WHEN NEW.workspace_id='workspace-A' BEGIN SELECT RAISE(ABORT,'synthetic export failure'); END")
    before = state(env)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            env.browsers['A'].post('/api/admin/projects/' + a.project['id'] + '/exports',
                                   json={'snapshot_id': preview['snapshot_id']})
        assert state(env) == before
    finally:
        with env.db.connect() as conn:
            conn.execute('DROP TRIGGER isolation_export_failure')
    result, package = export(env.browsers['A'], a.project)
    assert result['snapshot_id'] == preview['snapshot_id']
    with ZipFile(BytesIO(package)) as archive:
        assert archive.read(next(name for name in archive.namelist() if name.endswith('.txt'))) == b'only-A'


def test_parallel_teacher_exports_keep_project_bytes_and_ids_separate(tenants):
    env = tenants
    previews = {}
    for side in ['A', 'B']:
        mine, browser = env.sides[side], env.browsers[side]
        require(browser.patch('/api/admin/projects/' + mine.project['id'], json={'status': 'closed'}), 200)
        previews[side] = require(browser.get('/api/admin/projects/' + mine.project['id'] + '/exports/preview'), 200)
    def run(side):
        mine, browser = env.sides[side], env.browsers[side]
        return side, browser.post('/api/admin/projects/' + mine.project['id'] + '/exports',
                                  json={'snapshot_id': previews[side]['snapshot_id']})
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(run, ['A', 'B', 'A', 'B']))
    for side in ['A', 'B']:
        own = [response for owner, response in responses if owner == side]
        assert sorted(response.status_code for response in own) == [200, 201]
        assert len({response.json()['export_id'] for response in own}) == 1
        result, package = export(env.browsers[side], env.sides[side].project)
        assert result['export_id'] == own[0].json()['export_id']
        with ZipFile(BytesIO(package)) as archive:
            assert archive.read(next(name for name in archive.namelist() if name.endswith('.txt'))) == ('only-' + side).encode()


@pytest.mark.parametrize('kind', ['course', 'submission', 'export'])
def test_corrupt_file_pointer_is_constraint_rejected_or_http_fails_closed(tenants, kind):
    env, a, b = tenants, tenants.sides['A'], tenants.sides['B']
    table, key, row_id, path = {
        'course': ('course_tables', 'current_file_object_id', a.table['id'],
                   '/api/admin/course-tables/' + a.table['id'] + '/workbook'),
        'submission': ('submissions', 'file_object_id', a.submission['id'],
                       '/api/admin/projects/' + a.project['id'] + '/submissions/' + a.submission['id'] + '/file'),
        'export': ('project_exports', 'file_object_id', a.export['export_id'],
                   '/api/admin/projects/' + a.project['id'] + '/exports/' + a.export['export_id'] + '/file'),
    }[kind]
    b_id = {'course': b.table['id'], 'submission': b.submission['id'], 'export': b.export['export_id']}[kind]
    with env.db.connect() as conn:
        old = conn.execute(f'SELECT {key} FROM {table} WHERE id=?', (row_id,)).fetchone()[0]
        foreign = conn.execute(f'SELECT {key} FROM {table} WHERE id=?', (b_id,)).fetchone()[0]
        before = state(env)
        try:
            conn.execute(f'UPDATE {table} SET {key}=? WHERE id=?', (foreign, row_id))
        except sqlite3.IntegrityError:
            assert state(env) == before
            return
    try:
        response = reject_unchanged(env, 'GET', path, env.browsers['A'])
        assert b'only-B' not in response.content
    finally:
        with env.db.connect() as conn:
            conn.execute(f'UPDATE {table} SET {key}=? WHERE id=?', (old, row_id))


@pytest.mark.parametrize('replacement', ['foreign-key', '../private.bin', '/absolute/private.bin'])
def test_submission_metadata_key_cannot_override_authorized_file_ledger(tenants, replacement):
    env, a, b = tenants, tenants.sides['A'], tenants.sides['B']
    old = a.submission['storage_path']
    replacement = b.submission['storage_path'] if replacement == 'foreign-key' else replacement
    with env.db.connect() as conn:
        before = state(env)
        try:
            conn.execute('UPDATE submissions SET storage_path=? WHERE id=?', (replacement, a.submission['id']))
        except sqlite3.IntegrityError:
            assert state(env) == before
            return
    try:
        reject_unchanged(env, 'GET', '/api/admin/projects/' + a.project['id'] + '/submissions/' + a.submission['id'] + '/file',
                         env.browsers['A'])
        reject_unchanged(env, 'GET', '/api/admin/projects/' + a.project['id'] + '/exports/preview', env.browsers['A'])
    finally:
        with env.db.connect() as conn:
            conn.execute('UPDATE submissions SET storage_path=? WHERE id=?', (old, a.submission['id']))


@pytest.mark.parametrize('status', ['quarantined', 'staged', 'missing'])
def test_non_ready_file_is_not_visible_to_download_or_export(tenants, status):
    env, a = tenants, tenants.sides['A']
    with env.db.connect() as conn:
        conn.execute('UPDATE file_objects SET state=? WHERE id=?', (status, a.submission['file_object_id']))
    try:
        reject_unchanged(env, 'GET', '/api/admin/projects/' + a.project['id'] + '/submissions/' + a.submission['id'] + '/file',
                         env.browsers['A'])
        reject_unchanged(env, 'GET', '/api/admin/projects/' + a.project['id'] + '/exports/preview', env.browsers['A'])
    finally:
        with env.db.connect() as conn:
            conn.execute('UPDATE file_objects SET state=? WHERE id=?', ('ready', a.submission['file_object_id']))


@pytest.mark.parametrize('column,replacement', [
    ('kind', 'source_excel'), ('storage_area', 'exports'), ('layout_version', 1), ('sha256', '0' * 64),
])
def test_file_ledger_purpose_area_layout_and_hash_are_checked(tenants, column, replacement):
    env, a = tenants, tenants.sides['A']
    with env.db.connect() as conn:
        original = conn.execute(f'SELECT {column} FROM file_objects WHERE id=?', (a.submission['file_object_id'],)).fetchone()[0]
        before = state(env)
        try:
            conn.execute(f'UPDATE file_objects SET {column}=? WHERE id=?', (replacement, a.submission['file_object_id']))
        except sqlite3.IntegrityError:
            assert state(env) == before
            return
    try:
        reject_unchanged(env, 'GET', '/api/admin/projects/' + a.project['id'] + '/submissions/' + a.submission['id'] + '/file',
                         env.browsers['A'])
    finally:
        with env.db.connect() as conn:
            conn.execute(f'UPDATE file_objects SET {column}=? WHERE id=?', (original, a.submission['file_object_id']))


def test_submission_object_content_tampering_is_not_downloaded_or_exported(tenants):
    env, a = tenants, tenants.sides['A']
    # 请求新快照，避免把旧的、仍完整有效的不可变 ZIP 重放误判为重新打包损坏源文件。
    require(env.browsers['A'].patch('/api/admin/projects/' + a.project['id'], json={'status': 'closed'}), 200)
    with env.db.connect() as conn:
        row = dict(conn.execute('SELECT * FROM file_objects WHERE id=?', (a.submission['file_object_id'],)).fetchone())
    # 真实底层存储的测试对象损坏；授权仍走真实依赖和对象账本校验。
    storage = env.client.app.state.storage
    original = storage.read(a.submission['storage_path'])
    storage.path(a.submission['storage_path']).write_bytes(b'tampered-synthetic-object')
    try:
        reject_unchanged(env, 'GET', '/api/admin/projects/' + a.project['id'] + '/submissions/' + a.submission['id'] + '/file', env.browsers['A'])
        preview = env.browsers['A'].get('/api/admin/projects/' + a.project['id'] + '/exports/preview')
        # 有的实现会在预览时检查对象，有的在执行时检查；均不能发布损坏包。
        if preview.status_code == 200:
            assert preview.json()['snapshot_id'] != a.export['snapshot_id']
            reject_unchanged(env, 'POST', '/api/admin/projects/' + a.project['id'] + '/exports', env.browsers['A'],
                             json={'snapshot_id': preview.json()['snapshot_id']})
        else:
            assert preview.status_code == 404
    finally:
        storage.path(a.submission['storage_path']).write_bytes(original)
    assert row['sha256'] == sha256(original).hexdigest()


def test_task_owner_project_and_execution_are_rechecked_from_database(tenants):
    from app import workspace_tasks
    env = tenants
    a, b = CONTEXTS['A'], CONTEXTS['B']
    timestamp = datetime.now(timezone.utc).isoformat()
    for current, foreign in [('A', 'B'), ('B', 'A')]:
        before = state(env)
        with env.db.connect() as conn:
            with pytest.raises(HTTPException) as denied:
                workspace_tasks.create_task(conn, CONTEXTS[current], env.sides[foreign].project['id'], {}, timestamp)
            assert denied.value.status_code == 404
        assert state(env) == before
    with env.db.connect() as conn:
        task_id = workspace_tasks.create_task(conn, a, env.sides['A'].project['id'],
                                              {'snapshot_id': env.sides['A'].export['snapshot_id']}, timestamp)
    for action in [lambda conn: workspace_tasks.get_task(conn, b, task_id),
                   lambda conn: workspace_tasks.run_task(conn, b, task_id, timestamp),
                   lambda conn: workspace_tasks.finish_task(conn, b, task_id, 'ready', timestamp)]:
        before = state(env)
        with env.db.connect() as conn:
            with pytest.raises(HTTPException) as denied:
                action(conn)
            assert denied.value.status_code == 404
        assert state(env) == before
    # 可信配置也不能凭相同 workspace 冒充另一个 owner。
    with env.db.connect() as conn:
        with pytest.raises(HTTPException) as denied:
            workspace_tasks.run_task(conn, TenantContext('owner-B', 'workspace-A'), task_id, timestamp)
        assert denied.value.status_code == 401
    for table, identifier in [('users', 'owner-A'), ('workspaces', 'workspace-A')]:
        with env.db.connect() as conn:
            conn.execute(f'UPDATE {table} SET status=? WHERE id=?', ('suspended', identifier))
        before = state(env)
        try:
            with env.db.connect() as conn:
                with pytest.raises(HTTPException) as denied:
                    workspace_tasks.run_task(conn, a, task_id, timestamp)
                assert denied.value.status_code == 401
            assert state(env) == before
        finally:
            with env.db.connect() as conn:
                conn.execute(f'UPDATE {table} SET status=? WHERE id=?', ('active', identifier))
    with env.db.connect() as conn:
        assert workspace_tasks.run_task(conn, a, task_id, timestamp)['status'] == 'running'
        conn.execute("UPDATE workspaces SET status='suspended' WHERE id='workspace-A'")
    before = state(env)
    try:
        with env.db.connect() as conn:
            with pytest.raises(HTTPException) as denied:
                workspace_tasks.finish_task(conn, a, task_id, 'ready', timestamp)
            assert denied.value.status_code == 401
        assert state(env) == before
    finally:
        with env.db.connect() as conn:
            conn.execute("UPDATE workspaces SET status='active' WHERE id='workspace-A'")
    with env.db.connect() as conn:
        workspace_tasks.finish_task(conn, a, task_id, 'ready', timestamp)
        assert workspace_tasks.get_task(conn, a, task_id)['status'] == 'ready'
        with pytest.raises(HTTPException) as denied:
            workspace_tasks.run_task(conn, a, task_id, timestamp)
        assert denied.value.status_code == 409

