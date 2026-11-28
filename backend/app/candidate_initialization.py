"""Stage05G-R1 可信离线首个普通管理员初始化；没有 HTTP 注册或认领入口。"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

from .auth import AuthError, PasswordManager
from .db import _schema_contract, provision_workspace
from .username_auth import normalize_username, new_recovery
from .username_schema import username_schema

RECEIPT='.stage05g-r1-first-admin.json'


class InitializationError(RuntimeError):
    """固定错误代码，避免异常回显密码、恢复码及真实路径。"""
    def __init__(self,code):self.code=code;super().__init__(code)


def deny(code):raise InitializationError(code)


def safe_path(value,*,existing=True):
    path=Path(value)
    if not path.is_absolute() or '..' in path.parts:deny('absolute_path_required')
    if any(ord(c)<32 for c in str(path)):deny('invalid_path')
    for item in (path,*path.parents):
        try:info=item.lstat()
        except FileNotFoundError:
            if item==path and not existing:continue
            deny('missing_path')
        if stat.S_ISLNK(info.st_mode) or getattr(info,'st_file_attributes',0)&0x400:deny('linked_path')
        if item==path and stat.S_ISREG(info.st_mode) and info.st_nlink!=1:deny('linked_file')
    return path


def private_directory(path):
    path=safe_path(path)
    info=path.stat()
    if not stat.S_ISDIR(info.st_mode):deny('directory_required')
    if os.name=='posix' and (info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o700):
        deny('private_owned_directory_required')
    return path


def new_private_file(path,data):
    """O_EXCL/O_NOFOLLOW；不覆盖操作者现有凭据文件。"""
    path=safe_path(path,existing=False)
    flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0)
    fd=os.open(path,flags,0o600)
    try:
        with os.fdopen(fd,'wb',closefd=False) as stream:
            stream.write(data);stream.flush();os.fsync(stream.fileno())
        if os.name=='posix' and stat.S_IMODE(os.fstat(fd).st_mode)!=0o600:deny('private_delivery_permissions_failed')
    except BaseException:
        # 只移除当前排他句柄实际创建的同一文件，失败不能留下半份交付内容。
        try:
            expected=os.fstat(fd);os.close(fd);fd=None
            actual=path.lstat()
            if (expected.st_dev,expected.st_ino)==(actual.st_dev,actual.st_ino):path.unlink()
        except FileNotFoundError:pass
        raise
    finally:
        if fd is not None:os.close(fd)


@contextmanager
def offline_lock(root):
    """候选服务必须共用R1锁；G锁兼容现有受控入口。"""
    streams=[]
    try:
        for name in ['.stage05g-r1-worker.lock','.stage05g-worker.lock']:
            path=safe_path(root/name,existing=False)
            flags=os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)
            fd=os.open(path,flags,0o600)
            stream=os.fdopen(fd,'r+b',closefd=True);streams.append(stream)
            info=os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or
                    os.name=='posix' and (info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o600)):
                deny('unsafe_worker_lock')
            try:
                if os.name=='nt':
                    import msvcrt
                    if not info.st_size:stream.write(b'1');stream.flush()
                    stream.seek(0);msvcrt.locking(fd,msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:deny('candidate_must_be_stopped')
        yield
    finally:
        # 关闭独占句柄释放锁；保留固定锁文件，避免unlink后产生两把锁。
        for stream in reversed(streams):stream.close()


def validate_empty_database(conn):
    with closing(sqlite3.connect(':memory:')) as reference:
        reference.executescript(username_schema())
        if _schema_contract(conn)!=_schema_contract(reference):deny('strict_empty_v10_required')
    if [r[0] for r in conn.execute('SELECT version FROM schema_version')]!=[10]:deny('strict_empty_v10_required')
    if conn.execute('PRAGMA quick_check').fetchone()[0]!='ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
        deny('database_integrity_failed')
    tables=[r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        if table=='schema_version':continue
        if conn.execute('SELECT 1 FROM "'+table+'" LIMIT 1').fetchone():deny('dataset_is_not_empty')


def initialize_first_admin(data_root,delivery_path,*,retired_root,dataset_id,username,password,confirm_password,
                           stopped=False,isolated=False):
    """只操作明确准备的全新空v10；不建Session，不开启注册，不提供追加账号分支。"""
    if stopped is not True or isolated is not True:deny('explicit_offline_isolation_required')
    if not isinstance(dataset_id,str) or not re.fullmatch('[a-f0-9]{32}',dataset_id):deny('invalid_dataset_id')
    root=private_directory(data_root)
    retired=Path(retired_root)
    if not retired.is_absolute() or '..' in retired.parts:deny('absolute_retired_root_required')
    retired=Path(os.path.abspath(retired))
    if root==retired or root.is_relative_to(retired) or retired.is_relative_to(root):
        deny('retired_root_overlap')
    delivery=safe_path(delivery_path,existing=False)
    private_directory(delivery.parent)
    if delivery.exists():deny('delivery_already_exists')
    for name in ['files','exports']:
        folder=private_directory(root/name)
        if any(folder.iterdir()):deny('storage_is_not_empty')
        if delivery==folder or delivery.is_relative_to(folder):deny('delivery_must_be_outside_storage')
    receipt=safe_path(root/RECEIPT,existing=False)
    if receipt.exists():deny('already_initialized')
    database=safe_path(root/'app.sqlite3')
    info=database.stat()
    if not stat.S_ISREG(info.st_mode):deny('existing_v10_database_required')
    if os.name=='posix' and (info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o600):deny('private_owned_database_required')
    for suffix in ['-wal','-shm','-journal']:
        side=database.with_name(database.name+suffix)
        if side.exists() or side.is_symlink():deny('database_must_be_offline')
    if password!=confirm_password:deny('password_confirmation_mismatch')
    try:
        display,normalized=normalize_username(username);PasswordManager.validate(password)
    except AuthError as error:deny(error.code)
    manager=PasswordManager()
    try:encoded=manager.hash(password)
    except AuthError as error:deny(error.code)
    created=[]
    try:
        with offline_lock(root),closing(sqlite3.connect(database.as_uri()+'?mode=rw',uri=True,timeout=3)) as conn:
            conn.row_factory=sqlite3.Row;conn.execute('PRAGMA foreign_keys=ON');conn.execute('BEGIN IMMEDIATE')
            try:
                validate_empty_database(conn)
                if receipt.exists():deny('already_initialized')
                account_id,user_id,workspace_id=uuid4().hex,uuid4().hex,uuid4().hex
                timestamp=time.time();iso=datetime.fromtimestamp(timestamp,timezone.utc).isoformat()
                provision_workspace(conn,user_id,workspace_id,iso)
                conn.execute("""INSERT INTO auth_accounts(id,user_id,username_display,username_normalized,identity_method,status,
                            password_hash,privacy_version,terms_version,created_at,updated_at)
                            VALUES(?,?,?,?,'username','active',?,'offline-candidate-initialization-v1','offline-candidate-initialization-v1',?,?)""",
                            (account_id,user_id,display,normalized,encoded,timestamp,timestamp))
                recovery=new_recovery(conn,account_id,timestamp)
                record={'format':'stage05g-r1-initial-admin-v1','dataset_id':dataset_id,'user_id':user_id,
                        'workspace_id':workspace_id,'created_at':iso,'account_type':'ordinary_workspace_owner',
                        'registration_enabled':False,'session_created':False,'legacy_claimed':False}
                secret={'format':'stage05g-r1-private-admin-delivery-v1','dataset_id':dataset_id,'username':display,
                        'password':password,'recovery_code':recovery,'account_type':'ordinary_workspace_owner',
                        'instruction':'仅交付可信操作者；恢复码一次使用后轮换；不要加入报告或Review ZIP。'}
                new_private_file(delivery,(json.dumps(secret,ensure_ascii=False,indent=2)+'\n').encode('utf-8'));created.append(delivery)
                new_private_file(receipt,(json.dumps(record,ensure_ascii=False,indent=2)+'\n').encode('utf-8'));created.append(receipt)
                conn.commit()
                return {'initialized':True,'schema_version':10,'account_type':'ordinary_workspace_owner',
                        'workspace_count':1,'registration_enabled':False,'session_created':False,
                        'legacy_claimed':False,'private_delivery_saved':True,'dataset_id':dataset_id}
            except BaseException:
                conn.rollback();raise
    except BaseException:
        # 只清理本次O_EXCL创建的两个确定文件；不删数据库、目录或旧凭据。
        for path in reversed(created):path.unlink(missing_ok=True)
        raise
