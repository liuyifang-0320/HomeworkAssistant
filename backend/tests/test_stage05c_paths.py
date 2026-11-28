"""本地临时目录真实链接回归；Windows 创建 junction，不依赖管理员 symlink 权限。"""
import os
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest

from app.storage import FileSystemStorage
from test_stage05c_isolation import tenants


def directory_link(link, target, temporary_root):
    # 创建和移除都限制在本测试临时目录；不递归删除，不操作目标目录中的内容。
    assert link.absolute().is_relative_to(temporary_root.resolve())
    assert target.resolve().is_relative_to(temporary_root.resolve())
    assert not link.exists()
    if os.name == 'nt':
        result = subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(link), str(target)],
                                capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert link.is_junction()
        assert not link.is_symlink()  # 原来只做 is_symlink 的实现确实无法覆盖此类链接。
    else:
        link.symlink_to(target, target_is_directory=True)
        assert link.is_symlink()


def remove_directory_link(link):
    if os.name == 'nt':
        assert link.is_junction()
        link.rmdir()  # 只移除 junction 本身，绝不递归进入目标目录。
    else:
        assert link.is_symlink()
        link.unlink()


def physical_files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def test_files_internal_cross_workspace_directory_link_rejects_read_write_size_delete(tmp_path):
    storage = FileSystemStorage(tmp_path / 'files')
    filename = uuid4().hex + '.bin'
    a_key, b_key = 'workspaces/workspace-A/' + filename, 'workspaces/workspace-B/' + filename
    storage.put(a_key, b'A synthetic private bytes')
    storage.put(b_key, b'B synthetic private bytes')
    a_directory = storage.root / 'workspaces' / 'workspace-A'
    saved = a_directory.with_name('saved-workspace-A')
    target = storage.root / 'workspaces' / 'workspace-B'
    assert a_directory.resolve().is_relative_to(tmp_path.resolve()) and saved.absolute().is_relative_to(tmp_path.resolve())
    a_directory.rename(saved)
    directory_link(a_directory, target, tmp_path)
    before = physical_files(target)
    try:
        for operation in [lambda: storage.read(a_key), lambda: storage.size(a_key),
                          lambda: storage.delete(a_key),
                          lambda: storage.put('workspaces/workspace-A/' + uuid4().hex + '.bin', b'no cross write')]:
            with pytest.raises(ValueError, match='重解析点'):
                operation()
            assert physical_files(target) == before
    finally:
        remove_directory_link(a_directory)
        assert saved.resolve().is_relative_to(tmp_path.resolve()) and a_directory.absolute().is_relative_to(tmp_path.resolve())
        saved.rename(a_directory)
    assert storage.read(a_key) == b'A synthetic private bytes'
    assert storage.read(b_key) == b'B synthetic private bytes'


@pytest.mark.parametrize('replace_exports_root', [False, True], ids=['cross-workspace-partition', 'exports-root'])
def test_export_internal_directory_link_rejects_download_and_cache_replay(tenants, replace_exports_root):
    env = tenants
    a = env.sides['A']
    with env.db.connect() as conn:
        row = conn.execute('SELECT storage_name FROM project_exports WHERE id=?', (a.export['export_id'],)).fetchone()
        before_db = {table: [tuple(item) for item in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                     for table in ['project_exports', 'file_objects', 'workspace_tasks', 'workspace_usage']}
    exports_root = env.db.path.parent / 'exports'
    original = exports_root / row['storage_name']
    if replace_exports_root:
        link = exports_root
        saved = env.db.path.parent / 'saved-exports'
        # 被引用内容仍原样位于 saved 目录，校验 SHA 不足以代替拒绝链接路径。
        target = saved
    else:
        link = original.parent
        saved = link.with_name('saved-workspace-A')
        target = exports_root / 'workspaces' / 'workspace-B'
        # 故意放入同名、同字节对象，保证拒绝来自链接边界，而不是 SHA 巧合不匹配。
        (target / original.name).write_bytes(original.read_bytes())
    assert link.resolve().is_relative_to(env.root.resolve()) and saved.absolute().is_relative_to(env.root.resolve())
    link.rename(saved)
    directory_link(link, target, env.root)
    before_target = physical_files(target)
    try:
        download = env.browsers['A'].get('/api/admin/projects/' + a.project['id'] + '/exports/' + a.export['export_id'] + '/file')
        assert download.status_code == 404
        replay = env.browsers['A'].post('/api/admin/projects/' + a.project['id'] + '/exports',
                                         json={'snapshot_id': a.export['snapshot_id']})
        assert replay.status_code == 404
        assert physical_files(target) == before_target
        with env.db.connect() as conn:
            after_db = {table: [tuple(item) for item in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                        for table in before_db}
        assert after_db == before_db
    finally:
        remove_directory_link(link)
        assert saved.resolve().is_relative_to(env.root.resolve()) and link.absolute().is_relative_to(env.root.resolve())
        saved.rename(link)
    restored = env.browsers['A'].get('/api/admin/projects/' + a.project['id'] + '/exports/' + a.export['export_id'] + '/file')
    assert restored.status_code == 200
