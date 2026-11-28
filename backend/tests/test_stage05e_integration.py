"""真实 A/B/C Cookie 的完整业务与隔离；不替换鉴权或触碰原运行数据。"""
from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import openpyxl
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import create_app
from app.tenancy import TenantContext
from app import workspace_tasks
from test_stage05d_security import (Browser, Clock, MailSink, PASSWORD, register, login,
                                   another_browser, reject)
from test_stage05c_isolation import (ADMIN_ROUTES, require, import_table, create_project,
                                     draft, submit, export, project_payload)


@pytest.fixture
def trio(tmp_path, monkeypatch):
    for name in ['APP_ENV', 'APP_STORAGE_DIR', 'ADMIN_TOKEN', 'PUBLIC_RATE_LIMIT', 'PUBLIC_BASE_URL']:
        monkeypatch.delenv(name, raising=False)
    origin, mail, clock = 'https://127.0.0.1', MailSink(), Clock()
    app = create_app(tmp_path / 'new-synthetic-data', auth_method='email', auth_enabled=True, operations_enabled=True,
                     registration_enabled=True, auth_origin=origin, mail_sink=mail, auth_clock=clock,
                     auth_settings={'rate_ip_limit': 10000, 'rate_email_limit': 10000},
                     quota_settings={'writes_per_window': 10000},
                     public_get_rate_limit=10000, public_post_rate_limit=10000)
    with TestClient(app, base_url=origin, raise_server_exceptions=False) as client:
        env = SimpleNamespace(app=app, db=app.state.db, root=tmp_path / 'new-synthetic-data',
                              client=client, mail=mail, clock=clock, origin=origin,
                              browsers=[], owners={}, sides={}, by_side={})
        env.browser = Browser(client)
        env.browsers.append(env.browser)
        try:
            for side in 'ABC':
                browser = env.browser if side == 'A' else another_browser(env)
                env.by_side[side] = browser
                email = 'stage05e-' + side + '@example.test'
                register(env, email, browser)
                env.owners[side] = require(login(env, email, browser), 200)
                table = require(import_table(browser), 201)
                project, payload = create_project(browser, table)
                # 同一个学生、同名文件，版本字节刻意不同。
                first = require(submit(client, project, (side + '-version1').encode()), 201)
                second = require(submit(client, project, (side + '-version2').encode()), 201)
                with env.db.connect() as conn:
                    rows = [dict(r) for r in conn.execute('SELECT * FROM submissions WHERE project_id=? ORDER BY version_no', (project['id'],))]
                exported, package = export(browser, project)
                pending = draft(browser, {'courseId': table['id'], 'name': '同名草稿'})
                env.sides[side] = SimpleNamespace(table=table, project=project, payload=payload,
                    receipts=[first, second], submissions=rows, export=exported, package=package, draft=pending)
            yield env
        finally:
            for browser in env.browsers[1:]:
                browser.client.close()


@pytest.mark.parametrize('side', list('ABC'))
def test_three_real_accounts_keep_complete_business_and_all_versions(trio, side):
    env, mine, browser = trio, trio.sides[side], trio.by_side[side]
    assert [p['id'] for p in require(browser.get('/api/admin/projects'), 200)] == [mine.project['id']]
    assert [t['id'] for t in require(browser.get('/api/admin/course-tables'), 200)] == [mine.table['id']]
    assert require(browser.get('/api/account/summary'), 200)['workspace_id'] == env.owners[side]['workspace']['id']
    workbook = openpyxl.load_workbook(BytesIO(browser.get('/api/admin/course-tables/' + mine.table['id'] + '/workbook').content))
    try:
        assert list(workbook.active.values)[1][-1] == '✓'
        assert list(workbook.active.values)[2][-1] in {None, ''}
    finally:
        workbook.close()
    with ZipFile(BytesIO(mine.package)) as archive:
        texts = [name for name in archive.namelist() if name.endswith('.txt')]
        assert len(texts) == 1 and archive.read(texts[0]) == (side + '-version2').encode()
    for version, row in enumerate(mine.submissions, start=1):
        path = '/api/admin/projects/' + mine.project['id'] + '/submissions/' + row['id'] + '/file'
        assert browser.get(path).content == (side + '-version' + str(version)).encode()
    usage = require(browser.get('/api/admin/storage'), 200)
    assert usage['student_upload_bytes'] == sum(len((side + '-version' + str(v)).encode()) for v in [1, 2])
    assert usage['quota']['max_projects'] > 0
    with env.db.connect() as conn:
        wid = env.owners[side]['workspace']['id']
        assert conn.execute('SELECT COUNT(*) FROM submissions WHERE workspace_id=?', (wid,)).fetchone()[0] == 2
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize(('actor', 'victim'), [(a, b) for a in 'ABC' for b in 'ABC' if a != b])
def test_abc_all_directions_business_paths_tasks_and_files_refuse_cross_workspace(trio, actor, victim):
    env, browser, other, mine = trio, trio.by_side[actor], trio.sides[victim], trio.sides[actor]
    actual = {(method, route.path) for route in env.app.routes if getattr(route, 'path', '').startswith('/api/admin/') for method in route.methods}
    assert actual == ADMIN_ROUTES
    pid, tid, did = other.project['id'], other.table['id'], other.draft['id']
    cases = [
        ('GET', '/api/admin/projects/' + pid, {}),
        ('GET', '/api/admin/projects/drafts/' + did, {}),
        ('PUT', '/api/admin/projects/drafts/' + did, {'json': {'payload': {'name': '拒绝'}}}),
        ('DELETE', '/api/admin/projects/drafts/' + did, {}),
        ('PATCH', '/api/admin/projects/' + pid, {'json': {'status': 'closed'}}),
        ('POST', '/api/admin/projects', {'json': other.payload}),
        ('GET', '/api/admin/projects/' + pid + '/exports/preview', {}),
        ('POST', '/api/admin/projects/' + pid + '/exports', {'json': {'snapshot_id': other.export['snapshot_id']}}),
        ('GET', '/api/admin/projects/' + pid + '/exports/' + other.export['export_id'] + '/file', {}),
        ('GET', '/api/admin/course-tables/' + tid, {}),
        ('GET', '/api/admin/course-tables/' + tid + '/workbook', {}),
    ]
    for row in other.submissions:
        cases.append(('GET', '/api/admin/projects/' + pid + '/submissions/' + row['id'] + '/file', {}))
        cases.append(('GET', '/api/admin/projects/' + mine.project['id'] + '/submissions/' + row['id'] + '/file', {}))
    for method, path, kwargs in cases:
        reject(env, browser, method, path, **kwargs)
    forged = {'X-Workspace-ID': env.owners[victim]['workspace']['id'], 'X-User-ID': env.owners[victim]['user']['id'], 'X-Role': 'superadmin'}
    reject(env, browser, 'GET', '/api/admin/projects/' + pid, headers=forged, params={'workspace_id': forged['X-Workspace-ID']})
    for row in other.submissions:
        assert browser.get('/files/' + row['storage_path']).status_code == 404
    assert browser.get('/exports/workspaces/' + env.owners[victim]['workspace']['id'] + '/' + other.export['export_id'] + '.zip').status_code == 404
    context = TenantContext(env.owners[actor]['user']['id'], env.owners[actor]['workspace']['id'])
    with env.db.connect() as conn:
        tasks = conn.execute('SELECT id FROM workspace_tasks WHERE workspace_id=?', (env.owners[victim]['workspace']['id'],)).fetchall()
        assert tasks
        for row in tasks:
            with pytest.raises(HTTPException):
                workspace_tasks.get_task(conn, context, row['id'])


def test_abc_complete_auth_backup_restore_does_not_need_legacy_token(trio, tmp_path):
    env = trio
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    from backup_stage05e import write_local_recovery_config, capture_restore_controls
    from backup_stage04a import backup, restore
    from app.db import Database
    # TestClient 无请求在途，全部 DB 连接已关闭；备份工具仍校验 checkpoint/锁/全体文件。
    write_local_recovery_config(env.root)
    controls = tmp_path / 'current-controls.json'
    capture_restore_controls(env.root, controls, stopped=True, isolated_copy=True)
    archive = tmp_path / 'abc-sensitive-backup.zip'
    backup(env.root, env.root / 'files', archive, stopped=True)
    restored = tmp_path / 'new-restored-data'
    restore(archive, restored, operational_controls=controls)
    db = Database(restored / 'app.sqlite3', auth_method='email', auth_enabled=True, operations_enabled=True)
    db.initialize()
    with db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM auth_accounts').fetchone()[0] == 3
        assert conn.execute('SELECT COUNT(*) FROM submissions').fetchone()[0] == 6
        for side in 'ABC':
            project = env.sides[side].project
            assert conn.execute('SELECT public_token FROM projects WHERE id=?', (project['id'],)).fetchone()[0] == project['public_token']
    assert not (restored / 'admin-token.txt').exists()
