"""项目快照的教师 ZIP；原始上传名和课程主表均不作为打包数据来源。"""
import hashlib
import io
import json
import os
import re
import unicodedata
import zipfile
from datetime import datetime
from pathlib import PurePosixPath

from openpyxl import Workbook

from . import file_objects
from .tenancy import validate_context


FIXED_ZIP_TIME = (2000, 1, 1, 0, 0, 0)
MAX_MEMBER_BYTES = 240
REPORT_HEADERS = ['学号', '姓名', '提交状态', '提交时间', '是否迟交', '规范文件名', 'ZIP 内实际文件名']


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def truncate_utf8(value, limit):
    return value.encode('utf-8')[:limit].decode('utf-8', errors='ignore')


def safe_member_name(value, fallback='作业'):
    """保留正常名字；异常历史数据也只能成为单个、可移植的文件名。"""
    name = ''.join('_' if ch in '<>:"/\\|?*' or unicodedata.category(ch).startswith('C') else ch
                   for ch in value).strip(' .') or fallback
    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])', name.split('.', 1)[0].rstrip(' '), re.IGNORECASE):
        name = '_' + name
    suffix = PurePosixPath(name).suffix
    if len(suffix.encode('utf-8')) > 20:
        suffix = ''
    stem = name[:-len(suffix)] if suffix else name
    stem = truncate_utf8(stem, MAX_MEMBER_BYTES - len(suffix.encode('utf-8'))).rstrip(' .') or fallback
    return stem + suffix


def member_key(name):
    # Windows/macOS 解压同样不能把大小写或 Unicode 等价名字视为不同对象。
    return unicodedata.normalize('NFC', unicodedata.normalize('NFC', name).casefold())


def suffixed_name(name, student_no, attempt):
    suffix = PurePosixPath(name).suffix
    if len(suffix.encode('utf-8')) > 20:
        suffix = ''
    stem = name[:-len(suffix)] if suffix else name
    identifier = truncate_utf8(safe_member_name(student_no, '学生'), 80).rstrip(' .')
    addition = '__' + identifier + (f'__{attempt}' if attempt > 1 else '')
    stem = truncate_utf8(stem, MAX_MEMBER_BYTES - len((addition + suffix).encode('utf-8'))).rstrip(' .') or '作业'
    return safe_member_name(stem + addition + suffix)


def snapshot_from_connection(conn, project_id, timestamp, context):
    """调用者必须已开启事务，使项目状态、名单与 active 版本来自同一视图。"""
    validate_context(conn, context)
    project = conn.execute("SELECT id,name,status,updated_at,workspace_id FROM projects WHERE id=? AND workspace_id=? AND status!='draft'", (project_id, context.workspace_id)).fetchone()
    if project is None:
        return None
    rows = [dict(row) for row in conn.execute('''
        SELECT r.student_id,r.student_no_snapshot AS student_no,r.name_snapshot AS name,
               s.id AS submission_id,s.normalized_filename,s.storage_path,s.file_object_id,s.submitted_at,s.late,s.version_no
        FROM project_roster_snapshot r LEFT JOIN submissions s
          ON s.project_id=r.project_id AND s.student_id=r.student_id AND s.workspace_id=r.workspace_id AND s.active_version=1
        WHERE r.project_id=? AND r.workspace_id=? ORDER BY r.student_no_snapshot,r.name_snapshot,r.student_id
    ''', (project_id, context.workspace_id))]
    for row in rows:
        if row['submission_id'] is not None:
            file_objects.authorized_object(conn, context, row['file_object_id'], row['storage_path'], kind='submission')
    project = dict(project)
    fingerprint = hashlib.sha256(canonical_json({'project': project, 'rows': rows}).encode('utf-8')).hexdigest()
    # 文件名后缀也计入长度上限；特殊字符只影响导出名称，不改项目名字。
    project_stem = safe_member_name(project['name'], '项目')
    excel_name = safe_member_name(truncate_utf8(project_stem, 210) + '_提交情况.xlsx')
    zip_name = safe_member_name(truncate_utf8(project_stem, 236) + '.zip')
    active = [row for row in rows if row['submission_id'] is not None]
    candidates = [safe_member_name(row['normalized_filename']) for row in active]
    # 提前预留所有正常名字，消歧不得抢占另一学生原本独有的名字。
    reserved = {member_key(name) for name in candidates} | {member_key(excel_name)}
    used = {member_key(excel_name)}
    files, collision_count = [], 0
    for row, original in zip(active, candidates):
        actual = original
        if member_key(actual) in used:
            collision_count += 1
            attempt = 1
            while True:
                actual = suffixed_name(original, row['student_no'], attempt)
                if member_key(actual) not in used and member_key(actual) not in reserved:
                    break
                attempt += 1
        used.add(member_key(actual))
        row['zip_filename'] = actual
        files.append({**{key: row[key] for key in ['student_id', 'student_no', 'name', 'normalized_filename', 'submitted_at']},
                      'zip_filename': actual, 'late': bool(row['late'])})
    preview = {
        'project_id': project_id, 'zip_name': zip_name, 'excel_name': excel_name,
        'mode': 'formal' if project['status'] == 'closed' else 'preview',
        'as_of': project['updated_at'] if project['status'] == 'closed' else timestamp,
        'snapshot_id': fingerprint, 'submitted_count': len(active), 'missing_count': len(rows) - len(active),
        'late_count': sum(bool(row['late']) for row in active), 'file_count': len(active),
        'collision_count': collision_count, 'files': files,
    }
    return {'project': project, 'rows': rows, 'preview': preview,
            '_read_file': lambda storage, row: file_objects.read(conn, context, storage, row['file_object_id'], row['storage_path'], kind='submission')}


def zip_info(name):
    info = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    return info


def excel_text(value):
    # 避免损坏历史字符令 XML 无效；= / + / - 等正常文本仍原样保留。
    return ''.join('_' if (ord(ch) < 32 and ch not in '\t\n\r') or 0xD800 <= ord(ch) <= 0xDFFF
                   or ord(ch) in {0xFFFE, 0xFFFF} else ch for ch in str(value))


def build_report_workbook(snapshot):
    workbook = Workbook()
    workbook.properties.creator = '收作业助手'
    workbook.properties.lastModifiedBy = '收作业助手'
    workbook.properties.created = datetime(2000, 1, 1)
    workbook.properties.modified = datetime(2000, 1, 1)
    sheet = workbook.active
    sheet.title = '提交情况'
    lines = [REPORT_HEADERS]
    for row in snapshot['rows']:
        submitted = row['submission_id'] is not None
        lines.append([row['student_no'], row['name'], '已提交' if submitted else '未提交',
                      row['submitted_at'] if submitted else '', ('是' if row['late'] else '否') if submitted else '',
                      row['normalized_filename'] if submitted else '', row.get('zip_filename', '')])
    for line in lines:
        sheet.append([excel_text(value) for value in line])
        for cell in sheet[sheet.max_row]:
            cell.data_type = 's'
            cell.number_format = '@'
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in {'A': 20, 'B': 18, 'C': 14, 'D': 36, 'E': 14, 'F': 45, 'G': 45}.items():
        sheet.column_dimensions[column].width = width
    raw = io.BytesIO()
    workbook.save(raw)
    workbook.close()
    # openpyxl 保存时会重写 core.modified，并使用当前 ZIP 时间；统一两层元数据。
    result = io.BytesIO()
    with zipfile.ZipFile(raw) as source, zipfile.ZipFile(result, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for name in sorted(source.namelist()):
            content = source.read(name)
            if name == 'docProps/core.xml':
                content = re.sub(rb'(<dcterms:(?:created|modified)\b[^>]*>)[^<]*(</dcterms:(?:created|modified)>)',
                                 rb'\g<1>2000-01-01T00:00:00Z\g<2>', content)
            output.writestr(zip_info(name), content, compresslevel=6)
    return result.getvalue()


def write_archive(path, snapshot, storage):
    report = build_report_workbook(snapshot)
    with path.open('xb') as stream:
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for row in snapshot['rows']:
                if row['submission_id'] is not None:
                    # 一次只读取一个存储对象，不累积整班文件，也不读取原始上传路径。
                    archive.writestr(zip_info(row['zip_filename']), snapshot['_read_file'](storage, row), compresslevel=6)
            archive.writestr(zip_info(snapshot['preview']['excel_name']), report, compresslevel=6)
        stream.flush()
        os.fsync(stream.fileno())


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
