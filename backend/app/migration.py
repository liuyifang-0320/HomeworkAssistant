"""Stage05C 停机隔离副本迁移工具。只生成新候选目录，不切换服务、不覆盖源库。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
from tempfile import gettempdir
from uuid import uuid5, NAMESPACE_URL
from zipfile import ZipFile, ZIP_DEFLATED

from .db import Database, LEGACY_SCHEMA, LEGACY_ADDITIONS, SCHEMA, provision_workspace


class MigrationError(ValueError):
    pass


BUSINESS_TABLES = ('course_tables','students','projects','project_roster_snapshot','submissions','drafts','project_exports')
_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
_FLAT = re.compile(r'[a-f0-9]{32}\.(xlsx|xls|bin)')
_ZIP = re.compile(r'[a-f0-9]{32}\.zip')


def _json(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def _hash_bytes(value):
    return hashlib.sha256(value).hexdigest()


def _digest(path):
    result=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):
            result.update(block)
    return result.hexdigest()


def _checked(value):
    path=Path(value).absolute()
    for part in (path,*path.parents):
        if part.is_symlink() or (part.exists() and getattr(part.lstat(),'st_file_attributes',0)&0x400):
            raise MigrationError('目录或文件包含符号链接/重解析点')
        if part.is_file() and part.stat().st_nlink>1:
            raise MigrationError('源或目标包含硬链接共享对象，必须人工确认')
    return path.resolve()


def _inside(path,root):
    return path==root or root in path.parents


def _safe_relative(name):
    if not isinstance(name,str) or not name or '\\' in name or '\x00' in name or PurePosixPath(name).is_absolute():
        raise MigrationError('非法对象相对路径')
    reserved={'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}
    if any(part in ('','.','..') or part.rstrip(' .')!=part or any(c in part for c in ':*?<>|"')
           or any(ord(c)<32 for c in part) or part.split('.')[0].upper() in reserved for part in name.split('/')):
        raise MigrationError('非法对象相对路径')
    return name


def _files(root):
    records={}
    for directory,dirs,files in os.walk(root,followlinks=False):
        parent=Path(directory)
        for name in dirs+files:
            _checked(parent/name)
        for name in files:
            path=parent/name
            if not path.is_file():
                raise MigrationError('对象目录包含非普通文件')
            relative=_safe_relative(path.relative_to(root).as_posix())
            records[relative]={'size_bytes':path.stat().st_size,'sha256':_digest(path)}
    if len({name.casefold() for name in records})!=len(records):
        raise MigrationError('对象路径大小写冲突')
    return records


@contextmanager
def _readonly(path):
    # 调用方必须确认停机副本；拒绝所有活动 sidecar，immutable 不用于在线 WAL。
    for suffix in ('-wal','-shm','-journal'):
        sidecar=Path(str(path)+suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise MigrationError('源库存在 WAL/SHM/journal；请先获得已停机且无 sidecar 的完整隔离副本')
    conn=sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    conn.execute('PRAGMA foreign_keys=ON')
    try:
        yield conn
    finally:
        conn.close()


def _legacy_columns():
    conn=sqlite3.connect(':memory:')
    try:
        conn.executescript(LEGACY_SCHEMA)
        for table,columns in LEGACY_ADDITIONS.items():
            for column,declaration in columns.items():
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')
        return {table:[row[1] for row in conn.execute(f'PRAGMA table_info({table})')] for table in BUSINESS_TABLES}
    finally:
        conn.close()


def _schema_digest(conn):
    return _hash_bytes(_json([tuple(row) for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]).encode())


def preflight(source_db,files_dir,exports_dir,*,stopped=False,isolated_copy=False):
    """真正只读：不启动 app，不 checkpoint，不建目录，不修改 SQLite 或对象。"""
    if not stopped or not isolated_copy:
        raise MigrationError('必须明确确认 --stopped 和 --isolated-copy；工具不会停止服务或复制在线 WAL')
    source,files,exports=map(_checked,(source_db,files_dir,exports_dir))
    if not source.is_file() or not files.is_dir() or not exports.is_dir():
        raise MigrationError('源库及两个对象目录必须存在')
    if _inside(files,exports) or _inside(exports,files) or _inside(source,files) or _inside(source,exports):
        raise MigrationError('数据库/文件/导出目录不能重叠')
    before=_digest(source)
    objects={'files':_files(files),'exports':_files(exports)}
    expected=_legacy_columns()
    references={}
    with _readonly(source) as conn:
        tables={row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables!={'schema_version',*BUSINESS_TABLES}:
            raise MigrationError('源库不是受支持的 Stage05B v6；未知表或已归属库不可重新认领')
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view') LIMIT 1").fetchone():
            raise MigrationError('源库含未知触发器或视图，不能静默丢弃')
        supported_indexes={'one_active_submission','unique_project_assignment','unique_submission_receipt','unique_submission_request','unique_import_request'}
        indexes={row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")}
        if indexes-supported_indexes:
            raise MigrationError('源库含未知索引，必须人工评审')
        versions=[row[0] for row in conn.execute('SELECT version FROM schema_version')]
        if len(versions)!=1 or versions[0] not in range(1,7):
            raise MigrationError('仅支持已知的无 Workspace schema v1..6')
        base=sqlite3.connect(':memory:'); base.executescript(LEGACY_SCHEMA)
        for table,columns in expected.items():
            present=[row[1] for row in conn.execute(f'PRAGMA table_info({table})')]
            required=[row[1] for row in base.execute(f'PRAGMA table_info({table})')]
            if not set(required)<=set(present) or not set(present)<=set(columns) or (versions[0]==6 and present!=columns):
                base.close()
                raise MigrationError('源库字段不匹配：'+table)
        base.close()
        if conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
            raise MigrationError('源库完整性/外键检查失败')
        if conn.execute('SELECT 1 FROM project_roster_snapshot r JOIN projects p ON p.id=r.project_id JOIN students s ON s.id=r.student_id WHERE p.course_table_id IS NULL OR p.course_table_id!=s.course_table_id LIMIT 1').fetchone():
            raise MigrationError('项目名单快照存在跨课程关联，禁止自动修复')
        if conn.execute('SELECT 1 FROM submissions GROUP BY project_id,student_id HAVING SUM(active_version)!=1 LIMIT 1').fetchone():
            raise MigrationError('提交版本 active 指针异常，禁止自动修复')
        for old in conn.execute('SELECT * FROM course_tables'):
            row=dict(old)
            for key,kind in ((row['storage_key'],'managed_excel'),(row.get('source_storage_key'),'source_excel')):
                if key is not None:
                    if not _FLAT.fullmatch(key):
                        raise MigrationError('已引用 Excel 对象键非法')
                    references.setdefault(('files',key),set()).add(kind)
        for old in conn.execute('SELECT * FROM submissions'):
            row=dict(old)
            key=row['storage_path']
            if not _FLAT.fullmatch(key):
                raise MigrationError('已引用提交对象键非法')
            references.setdefault(('files',key),set()).add('submission')
            record=objects['files'].get(key)
            if record and row.get('size_bytes') is not None and record['size_bytes']!=row['size_bytes']:
                raise MigrationError('提交文件大小与旧记录不符')
        for row in conn.execute('SELECT storage_name,sha256,size_bytes FROM project_exports'):
            key=row['storage_name']
            if not _ZIP.fullmatch(key):
                raise MigrationError('已引用导出对象键非法')
            references.setdefault(('exports',key),set()).add('project_export')
            record=objects['exports'].get(key)
            if record and (record['sha256']!=row['sha256'] or record['size_bytes']!=row['size_bytes']):
                raise MigrationError('导出 ZIP 大小或摘要与旧记录不符')
        for (area,key),kinds in references.items():
            if key not in objects[area]:
                raise MigrationError('存在缺失的已引用对象；禁止迁移')
            if len(kinds-{'source_excel','managed_excel'})>1 or ('submission' in kinds and len(kinds)>1):
                raise MigrationError('同一个对象存在冲突用途，必须人工确认')
        counts={table:conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in BUSINESS_TABLES}
        schema_digest=_schema_digest(conn)
    if _digest(source)!=before or _files(files)!=objects['files'] or _files(exports)!=objects['exports']:
        raise MigrationError('只读预检期间源发生变化')
    classified={}
    for area,records in objects.items():
        for key,record in records.items():
            kinds=references.get((area,key),set())
            kind=('managed_excel' if 'managed_excel' in kinds else sorted(kinds)[0]) if kinds else 'legacy_unclassified'
            classified[area+'/'+key]={**record,'kind':kind,'state':'ready' if kinds else 'quarantined'}
    source_digest=_hash_bytes(_json({'database_sha256':before,'schema_digest':schema_digest,'objects':objects,'counts':counts}).encode())
    return {'format':'homework-stage05c-preflight-v1','source_digest':source_digest,'database_sha256':before,
            'source_schema_digest':schema_digest,'counts':counts,'objects':classified,
            'file_count':len(classified),'quarantined_count':sum(r['state']=='quarantined' for r in classified.values()),
            'total_bytes':sum(r['size_bytes'] for r in classified.values())}


def make_binding(report,user_id,workspace_id,approval_ref):
    if any(not isinstance(v,str) or not _ID.fullmatch(v) for v in (user_id,workspace_id)):
        raise MigrationError('legacy user/workspace 标识无效')
    if not isinstance(approval_ref,str) or not 3<=len(approval_ref.strip())<=200:
        raise MigrationError('必须提供受控审批记录引用')
    binding={'format':'homework-stage05c-binding-v1','source_digest':report['source_digest'],
             'source_schema_digest':report['source_schema_digest'],'database_sha256':report['database_sha256'],
             'target_user_id':user_id,'legacy_workspace_id':workspace_id,'approval_ref':approval_ref.strip()}
    binding['binding_digest']=_hash_bytes(_json(binding).encode())
    return binding


def _verify_binding(report,binding):
    expected=make_binding(report,binding.get('target_user_id'),binding.get('legacy_workspace_id'),binding.get('approval_ref'))
    if binding!=expected:
        raise MigrationError('审批绑定与当前源库/对象摘要不符；禁止换 owner 或重用旧审批')


def dry_run(source_db,files_dir,exports_dir,binding,*,stopped=False,isolated_copy=False):
    report=preflight(source_db,files_dir,exports_dir,stopped=stopped,isolated_copy=isolated_copy)
    _verify_binding(report,binding)
    return {**report,'dry_run':True,'binding_digest':binding['binding_digest'],'writes_performed':False}


def backup_bundle(source_db,files_dir,exports_dir,output,report):
    """只打包明确副本的数据库与全部对象；不读取 env、凭证、其他 data 文件。"""
    source,files,exports,output=map(_checked,(source_db,files_dir,exports_dir,output))
    if output.exists() or any(_inside(output,root) for root in (source.parent,files,exports)):
        raise MigrationError('备份必须是源目录外的新文件')
    entries={'db/app.sqlite3':{'size_bytes':source.stat().st_size,'sha256':report['database_sha256']}}
    entries.update({name:{'size_bytes':record['size_bytes'],'sha256':record['sha256']} for name,record in report['objects'].items()})
    output.parent.mkdir(parents=True,exist_ok=True)
    try:
        with ZipFile(output,'x',ZIP_DEFLATED) as archive:
            archive.writestr('MANIFEST.json',_json({'format':'homework-stage05c-backup-v1','source_digest':report['source_digest'],'files':entries}))
            archive.write(source,'db/app.sqlite3')
            for name in sorted(report['objects']):
                area,key=name.split('/',1)
                archive.write((files if area=='files' else exports)/key,name)
        verify_backup(output)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return {'sha256':_digest(output),'file_count':len(entries)}


def verify_backup(path):
    with ZipFile(_checked(path)) as archive:
        infos=archive.infolist()
        names=[_safe_relative(info.filename) for info in infos]
        if len(names)!=len(set(n.casefold() for n in names)) or 'MANIFEST.json' not in names:
            raise MigrationError('备份名称重复或无清单')
        if archive.getinfo('MANIFEST.json').file_size>16*1024*1024:
            raise MigrationError('备份清单过大')
        for info in infos:
            mode=info.external_attr>>16
            if info.is_dir() or stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in (0,stat.S_IFREG):
                raise MigrationError('备份仅允许普通文件')
        manifest=json.loads(archive.read('MANIFEST.json'))
        if manifest.get('format')!='homework-stage05c-backup-v1' or not isinstance(manifest.get('files'),dict):
            raise MigrationError('备份格式无效')
        if set(names)!={'MANIFEST.json',*manifest['files']} or 'db/app.sqlite3' not in manifest['files']:
            raise MigrationError('备份成员与清单不符')
        for name,record in manifest['files'].items():
            _safe_relative(name)
            if name!='db/app.sqlite3' and not name.startswith(('files/','exports/')):
                raise MigrationError('备份包含越界成员')
            result=hashlib.sha256(); size=0
            with archive.open(name) as stream:
                for block in iter(lambda:stream.read(1024*1024),b''):
                    result.update(block); size+=len(block)
            if size!=record['size_bytes'] or result.hexdigest()!=record['sha256']:
                raise MigrationError('备份成员大小/摘要校验失败')
        return manifest


def restore_bundle(backup_path,target_dir):
    target=_checked(target_dir)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise MigrationError('恢复目标必须是新空目录；禁止覆盖已接受新写入的数据')
    manifest=verify_backup(backup_path)
    target.mkdir(parents=True,exist_ok=True)
    with ZipFile(backup_path) as archive:
        for name,record in manifest['files'].items():
            destination=target/('app.sqlite3' if name=='db/app.sqlite3' else name)
            destination.parent.mkdir(parents=True,exist_ok=True)
            with archive.open(name) as source,destination.open('xb') as output:
                shutil.copyfileobj(source,output)
            if _digest(destination)!=record['sha256']:
                raise MigrationError('恢复后摘要校验失败')
    (target/'files').mkdir(exist_ok=True); (target/'exports').mkdir(exist_ok=True)
    return {'restored_file_count':len(manifest['files']),'source_digest':manifest['source_digest']}


@contextmanager
def _source_lock(source_db):
    # 跨候选目录仍按同一规范源路径互斥；锁不写入源目录。异常退出不自动认领残留锁。
    lock=Path(gettempdir())/('homework-stage05c-'+_hash_bytes(str(_checked(source_db)).casefold().encode())+'.lock')
    try:
        descriptor=os.open(lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError as error:
        raise MigrationError('同源迁移正在运行或残留锁待维护人核实') from error
    try:
        with os.fdopen(descriptor,'w',encoding='utf-8') as stream:
            stream.write(str(os.getpid()))
        yield
    finally:
        lock.unlink(missing_ok=True)


def _object_id(binding_digest,name):
    return uuid5(NAMESPACE_URL,binding_digest+':'+name).hex


def _checkpoint(fault,phase):
    if fault:
        fault(phase)


def migrate(source_db,files_dir,exports_dir,target_dir,binding,*,stopped=False,isolated_copy=False,fault=None):
    """输出 target_dir/candidate；失败产物保留，重跑须另空目录，不覆盖任何运行状态。"""
    source,files,exports,target=map(_checked,(source_db,files_dir,exports_dir,target_dir))
    if any(_inside(target,root) or _inside(root,target) for root in (source.parent,files,exports)):
        raise MigrationError('迁移目标必须与全部源目录分离')
    with _source_lock(source):
        report=preflight(source,files,exports,stopped=stopped,isolated_copy=isolated_copy)
        _verify_binding(report,binding)
        receipt=target/'MIGRATION_RESULT.json'
        if receipt.is_file():
            result=json.loads(receipt.read_text(encoding='utf-8'))
            if result.get('binding_digest')!=binding['binding_digest']:
                raise MigrationError('目标已绑定其他审批/owner/source')
            candidate=target/'candidate'
            candidate_db=candidate/'app.sqlite3'
            if not candidate.is_dir() or not candidate_db.is_file():
                raise MigrationError('目标尚未完整发布；请保留失败产物并另选新空目录重跑')
            active_sidecars=any(Path(str(candidate_db)+suffix).exists() and Path(str(candidate_db)+suffix).stat().st_size
                                for suffix in ('-wal','-shm','-journal'))
            if active_sidecars or _digest(candidate_db)!=result['target_database_sha256'] or _files(candidate/'files')!=result['candidate_files'] or _files(candidate/'exports')!=result['candidate_exports']:
                raise MigrationError('目标已改变或接受新写入；禁止重复覆盖与旧快照回滚')
            return {**result,'idempotent_reuse':True}
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise MigrationError('目标必须是全新空目录；失败产物需人工保留并另选目录重跑')
        target.mkdir(parents=True,exist_ok=True)
        _checkpoint(fault,'before_backup')
        backup=backup_bundle(source,files,exports,target/'legacy-backup.zip',report)
        _checkpoint(fault,'after_backup')
        restore=restore_bundle(target/'legacy-backup.zip',target/'restore-rehearsal')
        restored=preflight(target/'restore-rehearsal'/'app.sqlite3',target/'restore-rehearsal'/'files',target/'restore-rehearsal'/'exports',stopped=True,isolated_copy=True)
        if restored!=report:
            raise MigrationError('备份恢复演练与源预检不一致')
        _checkpoint(fault,'after_restore')
        candidate=target/'.candidate-staging'; candidate.mkdir()
        shutil.copytree(files,candidate/'files'); shutil.copytree(exports,candidate/'exports')
        shadow=candidate/'app.sqlite3.shadow'
        conn=sqlite3.connect(shadow)
        conn.row_factory=sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA journal_mode=WAL')
        now=datetime.now(timezone.utc).isoformat()
        try:
            conn.executescript(SCHEMA)
            conn.execute('BEGIN IMMEDIATE')
            provision_workspace(conn,binding['target_user_id'],binding['legacy_workspace_id'],now)
            conn.execute('INSERT INTO migration_runs(migration_id,source_schema_digest,source_backup_digest,target_schema_digest,binding_digest,approval_ref,phase,counts_json,tool_digest) VALUES(?,?,?,?,?,?,\'copying\',?,?)',
                         (binding['binding_digest'][:32],report['source_schema_digest'],backup['sha256'],_hash_bytes(SCHEMA.encode()),binding['binding_digest'],binding['approval_ref'],_json(report['counts']),_digest(Path(__file__))))
            for name,record in report['objects'].items():
                area,key=name.split('/',1)
                conn.execute('INSERT INTO file_objects(id,workspace_id,storage_key,storage_area,layout_version,kind,state,size_bytes,sha256,created_by,created_at) VALUES(?,?,?,?,1,?,?,?,?,?,?)',
                             (_object_id(binding['binding_digest'],name),binding['legacy_workspace_id'],key,area,record['kind'],record['state'],record['size_bytes'],record['sha256'],binding['target_user_id'],now))
            with _readonly(source) as legacy:
                for table in BUSINESS_TABLES:
                    for old in legacy.execute(f'SELECT * FROM {table}'):
                        values=dict(old); values['workspace_id']=binding['legacy_workspace_id']
                        if table=='course_tables':
                            # v1 没有独立 source 列：沿用当时唯一原 Excel 指针，不改任何已有旧列。
                            if 'source_storage_key' not in values:
                                values['source_storage_key']=old['storage_key']
                            values['current_file_object_id']=_object_id(binding['binding_digest'],'files/'+old['storage_key']) if old['storage_key'] else None
                            source_key=values.get('source_storage_key')
                            values['source_file_object_id']=_object_id(binding['binding_digest'],'files/'+source_key) if source_key else None
                        elif table=='project_roster_snapshot':
                            values['course_table_id']=legacy.execute('SELECT course_table_id FROM projects WHERE id=?',(old['project_id'],)).fetchone()[0]
                        elif table=='submissions':
                            values['file_object_id']=_object_id(binding['binding_digest'],'files/'+old['storage_path'])
                        elif table=='drafts':
                            values['owner_id']=binding['target_user_id']
                        elif table=='project_exports':
                            values['user_id']=binding['target_user_id']; values['file_object_id']=_object_id(binding['binding_digest'],'exports/'+old['storage_name'])
                        columns=list(values)
                        conn.execute(f'INSERT INTO {table}({",".join(columns)}) VALUES({",".join("?" for _ in columns)})',[values[column] for column in columns])
                    _checkpoint(fault,'copied_'+table)
                conn.execute("UPDATE migration_runs SET phase='validating'")
                for table in BUSINESS_TABLES:
                    columns=[row[1] for row in legacy.execute(f'PRAGMA table_info({table})') if not (table=='drafts' and row[1]=='owner_id')]
                    original=sorted([_json(tuple(row)) for row in legacy.execute(f'SELECT {",".join(columns)} FROM {table}')])
                    migrated=sorted([_json(tuple(row)) for row in conn.execute(f'SELECT {",".join(columns)} FROM {table}')])
                    if original!=migrated:
                        raise MigrationError('逐行旧字段核对失败：'+table)
            if conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
                raise MigrationError('影子库完整性或外键检查失败')
            if conn.execute('SELECT used_bytes FROM workspace_usage').fetchone()[0]!=report['total_bytes']:
                raise MigrationError('物理对象账本核对失败')
            _checkpoint(fault,'before_commit')
            conn.execute("UPDATE migration_runs SET phase='completed',completed_at=?",(now,))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        _checkpoint(fault,'after_commit')
        if preflight(source,files,exports,stopped=True,isolated_copy=True)!=report:
            raise MigrationError('源在迁移期间改变；影子库未发布')
        if _files(candidate/'files')!={n[6:]:{'size_bytes':r['size_bytes'],'sha256':r['sha256']} for n,r in report['objects'].items() if n.startswith('files/')} or _files(candidate/'exports')!={n[8:]:{'size_bytes':r['size_bytes'],'sha256':r['sha256']} for n,r in report['objects'].items() if n.startswith('exports/')}:
            raise MigrationError('候选对象逐文件核对失败')
        _checkpoint(fault,'before_publish')
        # 先在不可发布目录内准备数据库及完整结果；最后一次目录改名才发布候选。
        shadow.rename(candidate/'app.sqlite3')
        result={'format':'homework-stage05c-result-v1','binding_digest':binding['binding_digest'],'source_digest':report['source_digest'],
                'target_database_sha256':_digest(candidate/'app.sqlite3'),'backup_sha256':backup['sha256'],
                'counts':report['counts'],'file_count':report['file_count'],'quarantined_count':report['quarantined_count'],
                'total_bytes':report['total_bytes'],'restore_verified':True,'old_fields_verified':True,'production_cutover':False,
                'candidate_files':_files(candidate/'files'),'candidate_exports':_files(candidate/'exports')}
        pending_receipt=target/'MIGRATION_RESULT.pending.json'
        with pending_receipt.open('x',encoding='utf-8') as stream:
            stream.write(_json(result)); stream.flush(); os.fsync(stream.fileno())
        _checkpoint(fault,'after_result_write')
        pending_receipt.rename(receipt)
        _checkpoint(fault,'post_publish_receipt')
        published=target/'candidate'
        # 两个绝对目标均已检查在明确的本轮新目标目录内；不移动或覆盖任何源目录。
        if _checked(candidate).parent!=target or _checked(published).parent!=target or published.exists():
            raise MigrationError('候选发布路径不合法或已存在')
        candidate.rename(published)
        return result
