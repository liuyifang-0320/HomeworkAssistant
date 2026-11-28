"""提交内容校验和文件名生成；学生身份匹配单独由花名册快照完成。"""
import hashlib
import json
import re
import unicodedata
from pathlib import PurePosixPath


MAX_FILE_SIZE = 20 * 1024 * 1024
MAX_FIELDS_BYTES = 100 * 1024
MAX_FIELD_LENGTH = 500
MAX_FILENAME_BYTES = 240


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('提交字段不能重复')
        result[key] = value
    return result


def parse_fields(raw, project):
    if len(raw.encode('utf-8')) > MAX_FIELDS_BYTES:
        raise ValueError('提交字段内容过大')
    try:
        values = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise ValueError('提交字段必须是有效的 JSON 对象，且不能重复') from exc
    if not isinstance(values, dict):
        raise ValueError('提交字段必须是 JSON 对象')
    selected = set(json.loads(project['submission_fields_json'])) | {'学号', '姓名'}
    required = {'学号', '姓名'}
    required.update(field['name'] for field in json.loads(project['custom_fields_json']))
    if values.keys() - (required | selected):
        raise ValueError('包含此项目未要求的提交字段')
    cleaned = {}
    for name in required:
        value = values.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'请填写{name}')
        value = value.strip()
        if len(value) > (100 if name in {'学号', '姓名'} else MAX_FIELD_LENGTH):
            raise ValueError(f'{name}内容过长')
        cleaned[name] = value
    return cleaned


def check_request_id(request_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', request_id):
        raise ValueError('提交请求标识无效，请重新选择文件后重试')


def original_name_and_extension(filename, allowed_extensions):
    # filename 来自浏览器，不能作为存储路径；只保留最后一个路径段。
    name = (filename or '').replace('\\', '/').rsplit('/', 1)[-1]
    if not name or len(name) > 255:
        raise ValueError('文件名为空或过长')
    extension = PurePosixPath(name).suffix.lower().removeprefix('.')
    if not re.fullmatch(r'[a-z0-9]{1,10}', extension) or extension not in allowed_extensions:
        raise ValueError('文件格式不符合本项目要求')
    name = ''.join('_' if unicodedata.category(char).startswith('C') else char for char in name)
    return name, extension


def normalized_filename(tokens, values, extension):
    separators = {'空格': ' ', '_': '_', '-': '-'}
    stem = ''.join(separators[token] if token in separators else values[token] for token in tokens)
    stem = ''.join('_' if char in '<>:"/\\|?*' or unicodedata.category(char).startswith('C') else char for char in stem)
    stem = stem.strip(' .') or '作业'
    # Windows 保留设备名即使后接另一个后缀也不能作为文件名。
    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])', stem.split('.', 1)[0].rstrip(' '), re.IGNORECASE):
        stem = '_' + stem
    suffix = '.' + extension
    stem = stem.encode('utf-8')[:MAX_FILENAME_BYTES - len(suffix)].decode('utf-8', errors='ignore').rstrip(' .') or '作业'
    return stem + suffix


def request_fingerprint(values, original_filename, content):
    payload = json.dumps({'fields': values, 'original_filename': original_filename,
                          'content_sha256': hashlib.sha256(content).hexdigest()},
                         ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def receipt_result(row, include_active=False):
    result = {key: row[key] for key in ['receipt_token', 'submitted_at', 'version_no']}
    result['late'] = bool(row['late'])
    if include_active:
        result['active_version'] = bool(row['active_version'])
    return result
