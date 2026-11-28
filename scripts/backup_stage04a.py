"""停机备份与仅向空目录恢复。标准库工具；备份内含秘密，不属于 Review 交付物。"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile


class BackupError(ValueError):
    pass


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def is_link(path):
    return path.is_symlink() or bool(getattr(path.lstat(), 'st_file_attributes', 0) & 0x400)


def checked_path(value):
    path = Path(value).absolute()
    for part in [path, *path.parents]:
        if part.is_symlink() or (part.exists() and is_link(part)):
            raise BackupError('目录不能包含符号链接或重解析点')
        if part.is_file() and part.stat().st_nlink > 1:
            raise BackupError('文件不能是共享硬链接，拒绝触碰外部快照')
    return path.resolve()


def inside(path, root):
    return path == root or root in path.parents


def safe_name(name):
    if not isinstance(name, str) or not name or '\\' in name or '\x00' in name:
        raise BackupError('备份包含非法路径')
    parts = name.split('/')
    reserved = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}
    if any(part in {'', '.', '..'} or any(c in part for c in ':*?<>|"') or part.rstrip(' .') != part
           or any(ord(c) < 32 for c in part) or part.split('.')[0].upper() in reserved for part in parts):
        raise BackupError('备份包含非法路径')
    if PurePosixPath(name).is_absolute():
        raise BackupError('备份包含绝对路径')
    return name


def file_map(root, prefix):
    result = {}
    for directory, directories, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        for name in directories + files:
            if is_link(parent / name):
                raise BackupError('备份源包含符号链接或重解析点')
        for name in files:
            path = parent / name
            if not path.is_file():
                raise BackupError('备份源包含非普通文件')
            if path.stat().st_nlink > 1:
                raise BackupError('备份源包含共享硬链接对象')
            relative = path.relative_to(root).as_posix()
            # SQLite 临时锁文件不能跨机器恢复；主库先 checkpoint，再持有写锁。
            if prefix == 'data' and relative in {'app.sqlite3-wal', 'app.sqlite3-shm', 'app.sqlite3-journal'}:
                continue
            key = safe_name(prefix + '/' + relative)
            result[key] = {'size': path.stat().st_size, 'sha256': digest(path)}
    return result


def db_summary(connection):
    if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise BackupError('数据库完整性检查失败')
    if connection.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise BackupError('数据库外键检查失败')
    names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {name: connection.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0] for name in names}


def require_credentials(data, config):
    # 显式本地认证恢复清单代替已退役的 ADMIN_TOKEN；旧模式默认路径不变。
    recovery = data / 'auth-recovery.json'
    if recovery.exists():
        from backup_stage05e import validate_recovery
        validate_recovery(data, recovery)
        return
    token_file = data / 'admin-token.txt'
    if token_file.is_file() and not is_link(token_file):
        token = token_file.read_text(encoding='utf-8-sig').strip()
        if 32 <= len(token) <= 4096 and not any(c.isspace() for c in token):
            return
    if config:
        content = config.read_text(encoding='utf-8-sig')
        match = re.search(r'^\s*(?:export\s+)?ADMIN_TOKEN\s*=\s*(.*?)\s*$', content, re.MULTILINE)
        if match:
            token = match.group(1).strip('"\'')
            if 32 <= len(token) <= 4096 and not any(c.isspace() for c in token):
                return
    raise BackupError('未找到可恢复的管理员凭证：请保留 admin-token.txt，或使用 --config-file 指定含 ADMIN_TOKEN 的配置文件')


def backup(data_dir, storage_dir, output, *, stopped=False, config_file=None):
    if not stopped:
        raise BackupError('请先停止应用服务，确认停机后传入 --stopped；本工具不会停止任何服务')
    data, storage, output = map(checked_path, (data_dir, storage_dir, output))
    config = checked_path(config_file) if config_file else None
    # 必须在连接和 checkpoint 之前检查库文件本身，不能先跟随链接触碰外部数据库。
    database = checked_path(data / 'app.sqlite3')
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = data / ('app.sqlite3' + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            checked_path(sidecar)
    if not data.is_dir() or not storage.is_dir() or not database.is_file():
        raise BackupError('数据目录、storage 目录或 SQLite 数据库不存在')
    if storage != data and inside(data, storage):
        raise BackupError('storage 不能是数据目录的父目录')
    if inside(output, data) or inside(output, storage) or output.exists():
        raise BackupError('备份输出必须是数据目录外的新文件；不能覆盖已有文件')
    if config and not config.is_file():
        raise BackupError('指定配置文件不存在')
    require_credentials(data, config)
    layout = {'kind': 'internal', 'relative': storage.relative_to(data).as_posix()} if inside(storage, data) else {'kind': 'external'}
    sources = {'data': data}
    if layout['kind'] == 'external':
        sources['storage'] = storage
    def inventory():
        files = {}
        for prefix, folder in sources.items():
            files.update(file_map(folder, prefix))
        if config:
            files['config/environment.env'] = {'size': config.stat().st_size, 'sha256': digest(config)}
        folded = [name.casefold() for name in files]
        if len(folded) != len(set(folded)):
            raise BackupError('备份包含大小写冲突文件，无法跨平台恢复')
        return files
    connection = sqlite3.connect(database, timeout=0, isolation_level=None)
    try:
        checkpoint = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if checkpoint[0] != 0:
            raise BackupError('数据库仍在使用，请停止应用后重试')
        connection.execute('BEGIN IMMEDIATE')
        wal = data / 'app.sqlite3-wal'
        if wal.exists() and wal.stat().st_size:
            raise BackupError('checkpoint 后仍有并发数据库写入，请确认服务完全停止')
        records = db_summary(connection)
        before = inventory()
        manifest = {'format': 'homework-stage04a-backup', 'version': 1,
                    'created_at': datetime.now(timezone.utc).isoformat(), 'stopped_required': True,
                    'storage': layout, 'configuration_included': bool(config),
                    'files': before, 'database_records': records}
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='.stage04a-backup-', dir=output.parent) as temporary:
            staged = Path(temporary) / 'backup.zip'
            with ZipFile(staged, 'w', ZIP_DEFLATED) as archive:
                archive.writestr('MANIFEST.json', json.dumps(manifest, ensure_ascii=False, indent=2))
                for name in sorted(before):
                    prefix, relative = name.split('/', 1)
                    source = config if prefix == 'config' else sources[prefix] / relative
                    archive.write(source, name)
            if inventory() != before or db_summary(connection) != records:
                raise BackupError('备份过程中数据发生变化，已取消；请确认应用完全停止')
            with ZipFile(staged) as archive:
                for name, record in before.items():
                    content = archive.read(name)
                    if len(content) != record['size'] or hashlib.sha256(content).hexdigest() != record['sha256']:
                        raise BackupError('归档复核失败，未生成备份')
            # x 模式避免并发覆盖；0600 限制 Linux 上的备份读取权限。
            descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, 'wb') as destination, staged.open('rb') as source:
                    shutil.copyfileobj(source, destination)
            except BaseException:
                output.unlink(missing_ok=True)
                raise
    except sqlite3.Error as error:
        raise BackupError('数据库不可备份：请确认服务已完全停止且数据库可读') from error
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()
    return {'file_count': len(before), 'database_records': records, 'sha256': digest(output),
            'sensitive_backup': True, 'storage_layout': layout['kind']}


def empty_target(value):
    path = checked_path(value)
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise BackupError('恢复目标必须为空目录或尚不存在，不能覆盖已有数据')
    return path


def restore(archive_path, data_dir, *, storage_dir=None, config_dir=None, operational_controls=None):
    archive_path = checked_path(archive_path)
    data = empty_target(data_dir)
    targets = {'data': data}
    with ZipFile(archive_path) as archive, ExitStack() as stack:
        infos = archive.infolist()
        names = [safe_name(info.filename) for info in infos]
        if len(names) != len(set(name.casefold() for name in names)):
            raise BackupError('备份包含重复文件名')
        for info in infos:
            mode = info.external_attr >> 16
            if info.is_dir() or stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in {0, stat.S_IFREG}):
                raise BackupError('备份只能包含普通文件')
        if 'MANIFEST.json' not in names or archive.getinfo('MANIFEST.json').file_size > 16 * 1024 * 1024:
            raise BackupError('备份清单不存在或过大')
        try:
            manifest = json.loads(archive.read('MANIFEST.json'))
            if manifest['format'] != 'homework-stage04a-backup' or manifest['version'] != 1:
                raise BackupError('不支持的备份格式')
            files, layout = manifest['files'], manifest['storage']
            if not isinstance(files, dict) or 'data/app.sqlite3' not in files:
                raise BackupError('备份缺少数据库')
            if set(names) != {'MANIFEST.json', *files}:
                raise BackupError('备份内容与清单不符')
            if layout['kind'] == 'external':
                if not storage_dir:
                    raise BackupError('此备份使用独立 storage，必须指定 --storage-dir')
                targets['storage'] = empty_target(storage_dir)
                restored_storage = targets['storage']
            elif layout['kind'] == 'internal':
                relative = layout['relative']
                if relative != '.':
                    safe_name(relative)
                restored_storage = data / relative
                if storage_dir and checked_path(storage_dir) != restored_storage:
                    raise BackupError('内置 storage 恢复位置必须与清单中的相对目录一致')
            else:
                raise BackupError('非法 storage 布局')
            if manifest['configuration_included']:
                if not config_dir:
                    raise BackupError('此备份含环境配置，必须指定空的 --config-dir')
                targets['config'] = empty_target(config_dir)
            elif config_dir:
                raise BackupError('此备份没有独立环境配置')
            values = list(targets.values())
            if any(inside(a, b) or inside(b, a) for index, a in enumerate(values) for b in values[index + 1:]):
                raise BackupError('独立恢复目录不能相互包含')
            if any(inside(archive_path, target) for target in values):
                raise BackupError('备份文件不能位于恢复目标内部')
            staged = {}
            for prefix, target in targets.items():
                target.parent.mkdir(parents=True, exist_ok=True)
                staged[prefix] = Path(stack.enter_context(TemporaryDirectory(prefix='.stage04a-restore-', dir=target.parent)))
            for name, record in files.items():
                safe_name(name)
                prefix, relative = name.split('/', 1)
                if prefix not in targets or (prefix == 'config' and relative != 'environment.env'):
                    raise BackupError('备份包含未声明的目录')
                if type(record['size']) is not int or record['size'] < 0 or not re.fullmatch('[0-9a-f]{64}', record['sha256']):
                    raise BackupError('备份文件元数据无效')
                if archive.getinfo(name).file_size != record['size']:
                    raise BackupError('备份文件大小校验失败')
                destination = staged[prefix] / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as source, destination.open('xb') as output:
                    shutil.copyfileobj(source, output)
                os.chmod(destination, 0o600)
                if digest(destination) != record['sha256']:
                    raise BackupError('备份 SHA 校验失败')
            database = staged['data'] / 'app.sqlite3'
            connection = sqlite3.connect(database.as_uri() + '?mode=ro&immutable=1', uri=True)
            try:
                if db_summary(connection) != manifest['database_records']:
                    raise BackupError('数据库记录数校验失败')
            finally:
                connection.close()
            require_credentials(staged['data'], staged['config'] / 'environment.env' if 'config' in staged else None)
            recovery_file = staged['data'] / 'auth-recovery.json'
            if recovery_file.is_file():
                from backup_stage05e import validate_recovery, apply_restore_controls
                recovery = validate_recovery(staged['data'], recovery_file)
                if recovery['operations_enabled']:
                    if operational_controls is None:
                        raise BackupError('运营恢复必须提供最新独立冻结/注销控制清单，防止旧备份复活账号')
                    apply_restore_controls(staged['data'], operational_controls)
            # 所有成员和数据库通过后才写最终目标；每个目标都再次检查为空。
            for target in values:
                empty_target(target)
            for prefix, target in targets.items():
                target.mkdir(mode=0o700, exist_ok=True)
                for child in staged[prefix].iterdir():
                    shutil.move(str(child), str(target / child.name))
            restored_storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as error:
            raise BackupError('备份清单格式无效') from error
    return {'file_count': len(files), 'database_records': manifest['database_records'],
            'sha256': digest(archive_path), 'sensitive_configuration_restored': manifest['configuration_included']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('backup', help='应用停机后进行一致性备份')
    create.add_argument('--data-dir', required=True)
    create.add_argument('--storage-dir', required=True)
    create.add_argument('--output', required=True)
    create.add_argument('--stopped', action='store_true')
    create.add_argument('--config-file')
    recover = commands.add_parser('restore', help='复核全部 SHA 后恢复到空目录')
    recover.add_argument('--archive', required=True)
    recover.add_argument('--data-dir', required=True)
    recover.add_argument('--storage-dir')
    recover.add_argument('--config-dir')
    recover.add_argument('--operational-controls', help='仅 v9：来自最新停机状态的独立冻结/注销清单')
    args = parser.parse_args()
    try:
        result = backup(args.data_dir, args.storage_dir, args.output, stopped=args.stopped, config_file=args.config_file) if args.command == 'backup' else restore(args.archive, args.data_dir, storage_dir=args.storage_dir, config_dir=args.config_dir, operational_controls=args.operational_controls)
        print(json.dumps({'passed': True, **result}, ensure_ascii=False, indent=2))
    except Exception:
        # 不打印配置内容、绝对路径、SQLite 错误及堆栈。
        print('操作失败：请确认应用已停机、源文件完整、备份可信且恢复目标为空；详情见 BACKUP_STAGE04A.md。')
        raise SystemExit(1)


if __name__ == '__main__':
    main()
