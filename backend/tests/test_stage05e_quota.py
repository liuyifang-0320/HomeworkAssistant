"""Stage05E 配额与共享 NAT 合同：真实 Cookie/事务/文件，不替换权限依赖。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
from types import SimpleNamespace
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.importer import mark_submission
from app import quotas
from test_stage05d_security import (Browser, Clock, MailSink, ORIGIN, PASSWORD, register, login,
                                   another_browser, business_state)
from test_stage05c_isolation import (require, import_table, draft, project_payload,
                                    create_project, submit, export, workbook)


@contextmanager
def environment(tmp_path, *, quota=None, public_post=10000, request_limits=None):
    root, dist = tmp_path / uuid4().hex, tmp_path / ('dist-' + uuid4().hex)
    dist.mkdir()
    (dist / 'index.html').write_text('<!doctype html><html>合成运营测试</html>', encoding='utf-8')
    clock, mail = Clock(), MailSink()
    app = create_app(root, frontend_dist=dist, auth_method='email', auth_enabled=True, operations_enabled=True,
                     registration_enabled=True, auth_origin=ORIGIN, auth_clock=clock, mail_sink=mail,
                     quota_settings=quota, auth_settings={'rate_ip_limit': 10000, 'rate_email_limit': 10000},
                     operations_request_limits=request_limits,
                     public_get_rate_limit=10000, public_post_rate_limit=public_post)
    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as client:
        env = SimpleNamespace(app=app, root=root, dist=dist, db=app.state.db, client=client,
                              mail=mail, clock=clock, origin=ORIGIN, browsers=[])
        env.browser = Browser(client)
        env.browsers.append(env.browser)
        env.identities, env.by_side = {}, {}
        try:
            for side in ('A', 'B'):
                browser = env.browser if side == 'A' else another_browser(env)
                env.by_side[side] = browser
                email = 'stage05e-quota-' + side + '@example.test'
                register(env, email, browser)
                env.identities[side] = require(login(env, email, browser), 200)
            yield env
        finally:
            for browser in env.browsers[1:]:
                browser.client.close()


def workspace(env, side='A'):
    return env.identities[side]['workspace']['id']


def policy(env, *, side='A', **values):
    # 受控本地运营配置；产品中没有可跨租户修改的超级管理员前端。
    require(env.by_side[side].get('/api/admin/storage'), 200)
    assert set(values) <= set(quotas.DEFAULT_POLICY)
    with env.db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        for key, value in values.items():
            conn.execute('UPDATE workspace_quota_policies SET ' + key + '=? WHERE workspace_id=?',
                         (value, workspace(env, side)))


def usage(env, side='A'):
    return require(env.by_side[side].get('/api/admin/storage'), 200)


def ready(env):
    table = require(import_table(env.browser), 201)
    project, payload = create_project(env.browser, table)
    return table, project, payload


def reset_rate(env):
    with env.db.connect() as conn:
        conn.execute('DELETE FROM workspace_rate_limits')


@pytest.mark.parametrize('value', [{'unknown': 1}, {'max_projects': -1}, {'max_projects': True},
                                   {'max_storage_bytes': 1.5}, {'window_seconds': 0},
                                   {'writes_per_window': 0}, {'max_storage_bytes': 2**63}])
def test_policy_rejects_unknown_negative_boolean_and_unsafe_values(value):
    with pytest.raises(ValueError):
        quotas.settings(value)


def test_quota_configuration_is_persistent_and_only_own_workspace_is_visible(tmp_path):
    with environment(tmp_path, quota={'max_projects': 7, 'max_storage_bytes': 90000}) as env:
        a, b = usage(env), usage(env, 'B')
        assert a['quota']['max_projects'] == 7 and a['quota']['max_storage_bytes'] == 90000
        assert a['projects'] == {'total': 0, 'active': 0} and a['remaining_bytes'] == 90000
        policy(env, max_projects=3)
        assert usage(env)['quota']['max_projects'] == 3
        assert usage(env, 'B')['quota']['max_projects'] == b['quota']['max_projects'] == 7
        assert env.browser.get('/api/config').json()['operations_enabled'] is True
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM workspace_quota_policies').fetchone()[0] == 2


def test_concurrent_drafts_cannot_exceed_total_including_drafts(tmp_path):
    with environment(tmp_path, quota={'max_projects': 1}) as env:
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: env.browser.post('/api/admin/projects/drafts', json={'payload': {}}), range(2)))
        assert sorted(r.status_code for r in replies) == [201, 409]
        assert usage(env)['projects'] == {'total': 1, 'active': 0}
        assert usage(env, 'B')['projects']['total'] == 0


def test_active_limit_rechecked_on_create_reopen_and_idempotent_replay(tmp_path):
    with environment(tmp_path, quota={'max_active_projects': 1}) as env:
        table, first, payload = ready(env)
        second_id = draft(env.browser)['id']
        second = project_payload(second_id, table['id'], '第二次作业')
        before = business_state(env)
        assert env.browser.post('/api/admin/projects', json=second).status_code == 409
        assert business_state(env) == before
        assert env.browser.post('/api/admin/projects', json=payload).status_code == 200
        assert env.browser.patch('/api/admin/projects/' + first['id'], json={'status': 'closed'}).status_code == 200
        require(env.browser.post('/api/admin/projects', json=second), 201)
        before = business_state(env)
        assert env.browser.patch('/api/admin/projects/' + first['id'], json={'status': 'active'}).status_code == 409
        assert business_state(env) == before
        assert usage(env)['projects'] == {'total': 2, 'active': 1}


def test_import_checks_source_and_managed_copy_together_and_rejects_without_orphans(tmp_path):
    with environment(tmp_path, quota={'max_storage_bytes': 1}) as env:
        before = business_state(env)
        response = import_table(env.browser)
        assert response.status_code == 413 and '存储配额' in response.json()['error']['message']
        assert business_state(env) == before
        assert usage(env)['total_bytes'] == 0


def test_source_and_managed_copies_are_charged_once_on_import_retry(tmp_path):
    with environment(tmp_path) as env:
        content, key = workbook(), uuid4().hex
        table = require(import_table(env.browser, content=content, key=key), 201)
        first = usage(env)
        assert first['excel_bytes'] == first['total_bytes'] == 2 * len(content)
        assert require(import_table(env.browser, content=content, key=key), 200)['id'] == table['id']
        assert usage(env)['total_bytes'] == first['total_bytes']
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM file_objects WHERE workspace_id=?', (workspace(env),)).fetchone()[0] == 2


def test_project_excel_failure_does_not_consume_draft_or_change_workbook(tmp_path):
    with environment(tmp_path) as env:
        table = require(import_table(env.browser), 201)
        payload = project_payload(draft(env.browser)['id'], table['id'])
        policy(env, max_storage_bytes=usage(env)['total_bytes'])
        before = business_state(env)
        assert env.browser.post('/api/admin/projects', json=payload).status_code == 413
        assert business_state(env) == before
        assert env.browser.get('/api/admin/projects/drafts/' + payload['draft_id']).status_code == 200


def test_concurrent_submissions_are_atomic_across_file_and_excel(tmp_path):
    with environment(tmp_path) as env:
        table, project, _ = ready(env)
        with env.db.connect() as conn:
            row = dict(conn.execute('SELECT * FROM course_tables WHERE id=?', (table['id'],)).fetchone())
        locator = json.loads(row['excel_locator_json'])
        content = env.app.state.storage.read(row['storage_key'])
        expected = mark_submission(content, row['active_sheet'],
                                  [x['name'] for x in locator['columns']] + json.loads(row['assignment_columns_json']),
                                  project['assignment_column_name'], '001', '合成甲', locator)
        # 只留一个文件+一个受管 Excel 的空间，第二个写者拿到锁后必须重新计量。
        current = usage(env)['total_bytes']
        policy(env, max_storage_bytes=current + len(expected) + 8)
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: submit(env.client, project, b'12345678'), range(2)))
        assert sorted(r.status_code for r in replies) == [201, 413]
        with env.db.connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM submissions WHERE workspace_id=?', (workspace(env),)).fetchone()[0] == 1
            measured = conn.execute('SELECT SUM(size_bytes) FROM file_objects WHERE workspace_id=?', (workspace(env),)).fetchone()[0]
            assert conn.execute('SELECT used_bytes FROM workspace_usage WHERE workspace_id=?', (workspace(env),)).fetchone()[0] == measured
        assert usage(env)['total_bytes'] == measured <= current + len(expected) + 8
        assert len(list((env.root / 'files').rglob('*.bin'))) == 1
        book = env.browser.get('/api/admin/course-tables/' + table['id'] + '/workbook')
        import openpyxl
        from io import BytesIO
        excel = openpyxl.load_workbook(BytesIO(book.content))
        assert excel.active.cell(2, 4).value == '✓'
        excel.close()


def test_all_submission_versions_and_old_excel_remain_charged_and_retry_is_free(tmp_path):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        request_id = uuid4().hex
        require(submit(env.client, project, b'first', request_id=request_id), 201)
        first = usage(env)
        policy(env, max_storage_bytes=first['total_bytes'])
        assert submit(env.client, project, b'first', request_id=request_id).status_code == 200
        assert usage(env)['total_bytes'] == first['total_bytes']
        before = business_state(env)
        assert submit(env.client, project, b'next').status_code == 413
        assert business_state(env) == before
        policy(env, max_storage_bytes=first['total_bytes'] + 20000)
        require(submit(env.client, project, b'next'), 201)
        after = usage(env)
        assert after['student_upload_bytes'] == len(b'firstnext')
        assert after['excel_bytes'] > first['excel_bytes']
        with env.db.connect() as conn:
            rows = conn.execute('SELECT version_no,active_version FROM submissions WHERE workspace_id=? ORDER BY version_no', (workspace(env),)).fetchall()
            assert [tuple(x) for x in rows] == [(1, 0), (2, 1)]


def test_export_quota_rejection_rolls_back_tasks_and_cleans_temp_and_final_zip(tmp_path):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        require(submit(env.client, project, b'synthetic'), 201)
        preview = require(env.browser.get('/api/admin/projects/' + project['id'] + '/exports/preview'), 200)
        policy(env, max_storage_bytes=usage(env)['total_bytes'])
        before = business_state(env)
        response = env.browser.post('/api/admin/projects/' + project['id'] + '/exports', json={'snapshot_id': preview['snapshot_id']})
        assert response.status_code == 413
        assert business_state(env) == before
        assert not list((env.root / 'exports').rglob('*.tmp'))
        assert not list((env.root / 'exports').rglob('*.zip'))


def test_concurrent_export_is_idempotent_and_zip_is_counted_once(tmp_path):
    # 专门允许两个请求抵达数据库，验证额度/快照幂等的竞争；默认入口背压另有真实HTTP测试。
    with environment(tmp_path, request_limits={'max_export_requests': 2}) as env:
        _, project, _ = ready(env)
        require(submit(env.client, project, b'synthetic'), 201)
        before = usage(env)['total_bytes']
        preview = require(env.browser.get('/api/admin/projects/' + project['id'] + '/exports/preview'), 200)
        path = '/api/admin/projects/' + project['id'] + '/exports'
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: env.browser.post(path, json={'snapshot_id': preview['snapshot_id']}), range(2)))
        assert sorted(r.status_code for r in replies) == [200, 201]
        result = replies[0].json()
        assert replies[1].json()['export_id'] == result['export_id']
        after = usage(env)
        assert after['export_bytes'] == result['size_bytes'] and after['total_bytes'] == before + result['size_bytes']
        package = env.browser.get(path + '/' + result['export_id'] + '/file')
        assert package.status_code == 200 and sha256(package.content).hexdigest() == result['sha256']
        assert len(list((env.root / 'exports').rglob('*.zip'))) == 1
        assert not list((env.root / 'exports').rglob('*.tmp'))
        policy(env, max_storage_bytes=after['total_bytes'])
        assert env.browser.post(path, json={'snapshot_id': preview['snapshot_id']}).status_code == 200
        assert usage(env)['total_bytes'] == after['total_bytes']


def test_default_export_admission_busy_then_retry_is_idempotent(tmp_path, monkeypatch):
    from app import exporter
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        require(submit(env.client, project, b'synthetic'), 201)
        before = usage(env)['total_bytes']
        path = '/api/admin/projects/' + project['id'] + '/exports'
        preview = require(env.browser.get(path + '/preview'), 200)
        entered, release, calls = Event(), Event(), []
        original_write = exporter.write_archive

        def paused_write(*args, **kwargs):
            calls.append(1)
            entered.set()
            assert release.wait(10), '合成测试未释放ZIP写入屏障'
            return original_write(*args, **kwargs)

        monkeypatch.setattr(exporter, 'write_archive', paused_write)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(env.browser.post, path, json={'snapshot_id': preview['snapshot_id']})
            try:
                assert entered.wait(10), '首个ZIP请求未到达写入阶段'
                busy = env.browser.post(path, json={'snapshot_id': preview['snapshot_id']})
                assert busy.status_code == 503 and busy.json()['error']['code'] == 'capacity_busy'
                assert int(busy.headers['Retry-After']) >= 1
                assert busy.headers['Cache-Control'] == 'no-store'
            finally:
                release.set()
            result = require(first.result(timeout=10), 201)
        again = require(env.browser.post(path, json={'snapshot_id': preview['snapshot_id']}), 200)
        assert again['export_id'] == result['export_id']
        after = usage(env)
        assert after['total_bytes'] == before + result['size_bytes']
        assert len(calls) == 1
        with env.db.connect() as conn:
            for table in ('project_exports', 'workspace_tasks'):
                assert conn.execute('SELECT COUNT(*) FROM ' + table + ' WHERE workspace_id=?', (workspace(env),)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM file_objects WHERE workspace_id=? AND kind='project_export'", (workspace(env),)).fetchone()[0] == 1
        assert len(list((env.root / 'exports').rglob('*.zip'))) == 1
        assert not list((env.root / 'exports').rglob('*.tmp'))


def test_ledger_drift_fails_closed_and_does_not_write_any_files(tmp_path):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        with env.db.connect() as conn:
            conn.execute('UPDATE workspace_usage SET used_bytes=used_bytes-1 WHERE workspace_id=?', (workspace(env),))
        before = business_state(env)
        response = submit(env.client, project, b'ledger-corruption-test')
        assert response.status_code == 503 and '账本' in response.json()['error']['message']
        assert business_state(env) == before


def test_failure_after_physical_put_cleans_new_files_preserves_old_excel_and_usage(tmp_path):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        before = business_state(env)
        with env.db.connect() as conn:
            conn.execute("CREATE TRIGGER quota_injected_failure BEFORE INSERT ON file_objects WHEN NEW.kind='managed_excel' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        try:
            assert submit(env.client, project, b'file-put-then-failure').status_code == 503
            assert business_state(env) == before
        finally:
            with env.db.connect() as conn:
                conn.execute('DROP TRIGGER quota_injected_failure')


def test_workspace_rate_is_persistent_failure_counted_and_isolates_other_owner_and_public_budget(tmp_path):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        policy(env, writes_per_window=2)
        reset_rate(env)
        for _ in range(2):
            assert env.browser.patch('/api/admin/projects/' + uuid4().hex, json={'status': 'closed'}).status_code == 404
        blocked = env.browser.post('/api/admin/course-tables', json={'name': '预算耗尽'})
        assert blocked.status_code == 429 and int(blocked.headers['Retry-After']) > 0
        assert env.by_side['B'].post('/api/admin/course-tables', json={'name': '独立账号'}).status_code == 201
        assert submit(env.client, project, b'independent-public-budget').status_code == 201
        # 持久计数不依赖某个进程内 limiter 实例：直接再读仍保留2。
        with env.db.connect() as conn:
            assert conn.execute("SELECT used_count FROM workspace_rate_limits WHERE workspace_id=? AND bucket='admin'", (workspace(env),)).fetchone()[0] == 2
        env.clock.advance(61)
        assert env.browser.post('/api/admin/course-tables', json={'name': '窗口恢复'}).status_code == 201


def test_normal_shared_school_nat_can_submit_twenty_distinct_students(tmp_path):
    with environment(tmp_path, public_post=60) as env:
        import openpyxl
        from io import BytesIO
        roster = openpyxl.Workbook()
        roster.active.append(['学号', '姓名', '班级'])
        for number in range(20):
            roster.active.append([str(number).zfill(3), '合成同学' + str(number), '校园NAT班'])
        data = BytesIO()
        roster.save(data)
        roster.close()
        table = require(import_table(env.browser, content=data.getvalue()), 201)
        project, _ = create_project(env.browser, table)
        policy(env, writes_per_window=60)
        reset_rate(env)
        # 同一 TestClient peer 即同一 NAT+token；20次正常提交均低于既有公共预算。
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda n: submit(env.client, project, ('nat-student-' + str(n)).encode(),
                                                     fields={'学号': str(n).zfill(3),
                                                             '姓名': '合成同学' + str(n)}), range(20)))
        assert [r.status_code for r in replies] == [201] * 20
        with env.db.connect() as conn:
            rows = conn.execute('SELECT student_id,COUNT(*),SUM(active_version) FROM submissions WHERE workspace_id=? GROUP BY student_id', (workspace(env),)).fetchall()
            assert len(rows) == 20 and all(tuple(row)[1:] == (1, 1) for row in rows)
            assert conn.execute("SELECT used_count FROM workspace_rate_limits WHERE workspace_id=? AND bucket='public'", (workspace(env),)).fetchone()[0] == 20


def test_original_ip_project_limiter_still_rejects_after_its_budget(tmp_path):
    with environment(tmp_path, public_post=2) as env:
        _, project, _ = ready(env)
        require(submit(env.client, project, b'first'), 201)
        require(submit(env.client, project, b'second'), 201)
        assert submit(env.client, project, b'third').status_code == 429
        with env.db.connect() as conn:
            assert conn.execute("SELECT used_count FROM workspace_rate_limits WHERE workspace_id=? AND bucket='public'", (workspace(env),)).fetchone()[0] == 2


def test_public_workspace_budget_cannot_be_bypassed_by_switching_project_tokens(tmp_path):
    with environment(tmp_path) as env:
        table, first, _ = ready(env)
        second, _ = create_project(env.browser, table, assignment='另一个项目')
        policy(env, writes_per_window=1)
        reset_rate(env)
        require(submit(env.client, first, b'one'), 201)
        before = business_state(env)
        response = submit(env.client, second, b'two')
        assert response.status_code == 429
        assert business_state(env) == before
        assert env.by_side['B'].post('/api/admin/course-tables', json={'name': '其他Workspace正常'}).status_code == 201


def test_foreign_workspace_parameter_does_not_change_charge_target(tmp_path):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        before_b = usage(env, 'B')['total_bytes']
        reply = submit(env.client, project, b'own-project', extra={'workspace_id': workspace(env, 'B')})
        assert reply.status_code == 201
        assert usage(env, 'B')['total_bytes'] == before_b == 0
        assert usage(env)['student_upload_bytes'] == len(b'own-project')


def test_workspace_rate_survives_new_application_instance(tmp_path):
    with environment(tmp_path) as env:
        policy(env, writes_per_window=1)
        reset_rate(env)
        assert env.browser.post('/api/admin/course-tables', json={'name': '仅一次'}).status_code == 201
        restarted = create_app(env.root, frontend_dist=env.dist, auth_method='email', auth_enabled=True, operations_enabled=True,
                               auth_origin=ORIGIN, auth_clock=env.clock,
                               auth_settings={'rate_ip_limit': 10000, 'rate_email_limit': 10000})
        with TestClient(restarted, base_url=ORIGIN, raise_server_exceptions=False) as client:
            fresh = Browser(client)
            response = fresh.post('/api/auth/login', json={'email': 'stage05e-quota-A@example.test', 'password': PASSWORD})
            assert response.status_code == 200
            assert fresh.post('/api/admin/course-tables', json={'name': '重启不能重置'}).status_code == 429
            env.clock.advance(61)
            assert fresh.post('/api/admin/course-tables', json={'name': '新窗口'}).status_code == 201


def test_low_physical_space_rejects_before_writes_without_changing_usage(tmp_path, monkeypatch):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        before = business_state(env)
        floor = env.app.state.capacity_floor_bytes
        monkeypatch.setattr(quotas.shutil, 'disk_usage', lambda _: SimpleNamespace(free=floor))
        response = submit(env.client, project, b'physical-floor')
        assert response.status_code == 507 and '安全余量' in response.json()['error']['message']
        assert business_state(env) == before


def test_crash_orphan_is_quarantined_charged_and_audited_exactly_once(tmp_path):
    with environment(tmp_path) as env:
        owner = workspace(env)
        key = 'workspaces/' + owner + '/' + uuid4().hex + '.bin'
        env.app.state.storage.put(key, b'crash-after-put-before-database-commit')
        before_b = usage(env, 'B')['total_bytes']
        report = quotas.reconcile_storage(env.db, env.root / 'files', env.root / 'exports')
        assert report['quarantined_orphans'] == 1 and report['orphan_bytes'] == 38
        assert env.app.state.storage.read(key) == b'crash-after-put-before-database-commit'
        first = usage(env)
        assert first['total_bytes'] == report['orphan_bytes'] and first['other_bytes'] == report['orphan_bytes']
        again = quotas.reconcile_storage(env.db, env.root / 'files', env.root / 'exports')
        assert again['quarantined_orphans'] == 0 and usage(env)['total_bytes'] == first['total_bytes']
        assert usage(env, 'B')['total_bytes'] == before_b == 0
        with env.db.connect() as conn:
            obj = conn.execute('SELECT * FROM file_objects WHERE storage_key=?', (key,)).fetchone()
            assert obj['state'] == 'quarantined' and obj['kind'] == 'legacy_unclassified'
            assert conn.execute("SELECT COUNT(*) FROM operations_audit WHERE action='orphan_object_quarantined'").fetchone()[0] == 1
        # 未被业务引用的对象不能通过猜object ID下载。
        assert env.browser.get('/api/admin/projects/' + uuid4().hex + '/submissions/' + obj['id'] + '/file').status_code == 404


def test_unowned_crash_file_is_preserved_and_places_new_writes_on_review_hold(tmp_path):
    with environment(tmp_path) as env:
        _, project, _ = ready(env)
        unknown = env.root / 'files' / 'unknown-local-file.bin'
        unknown.write_bytes(b'cannot-attribute-to-any-owner')
        report = quotas.reconcile_storage(env.db, env.root / 'files', env.root / 'exports')
        assert report['unowned_files'] == 1 and report['unowned_bytes'] == unknown.stat().st_size
        env.app.state.capacity_reconciliation = report
        before = business_state(env)
        response = submit(env.client, project, b'held-for-review')
        assert response.status_code == 503 and '对账' in response.json()['error']['message']
        assert business_state(env) == before and unknown.exists()


def test_reconciliation_marks_missing_and_tampered_objects_without_deleting_them(tmp_path):
    with environment(tmp_path) as env:
        table, _, _ = ready(env)
        with env.db.connect() as conn:
            row = conn.execute('SELECT storage_key,source_storage_key FROM course_tables WHERE id=?', (table['id'],)).fetchone()
        current = env.app.state.storage.path(row['storage_key'])
        original = env.app.state.storage.path(row['source_storage_key'])
        current.write_bytes(b'synthetic-integrity-failure')
        original.unlink()
        report = quotas.reconcile_storage(env.db, env.root / 'files', env.root / 'exports')
        assert report['missing'] == 1 and report['tampered'] == 1 and current.exists()
        with env.db.connect() as conn:
            rows = {r['storage_key']: r['state'] for r in conn.execute('SELECT * FROM file_objects')}
            assert rows[row['storage_key']] == 'quarantined' and rows[row['source_storage_key']] == 'missing'
        assert env.browser.get('/api/admin/course-tables/' + table['id'] + '/workbook').status_code == 404


def test_controlled_policy_change_is_atomic_audited_and_preserves_other_fields(tmp_path):
    with environment(tmp_path, quota={'max_projects': 17}) as env:
        before_b = usage(env, 'B')['quota']
        initial = usage(env)['quota']
        with env.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            changed = quotas.set_policy(conn, workspace(env), {'max_active_projects': 3},
                                        actor='synthetic-local-operator', reason='本地容量评审')
            assert changed['max_projects'] == initial['max_projects'] == 17
        assert usage(env)['quota']['max_active_projects'] == 3
        assert usage(env, 'B')['quota'] == before_b
        with env.db.connect() as conn:
            row = conn.execute("SELECT * FROM operations_audit WHERE action='quota_policy_changed'").fetchone()
            assert row['workspace_id'] == workspace(env) and row['actor'] == 'synthetic-local-operator'
        with pytest.raises(RuntimeError):
            with env.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                quotas.set_policy(conn, workspace(env), {'max_projects': 1}, actor='synthetic-local-operator', reason='合成回滚')
                raise RuntimeError('rollback-test')
        assert usage(env)['quota']['max_projects'] == 17
        with env.db.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM operations_audit WHERE action='quota_policy_changed'").fetchone()[0] == 1
