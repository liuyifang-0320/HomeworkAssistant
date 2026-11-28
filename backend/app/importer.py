from datetime import datetime
from io import BytesIO
from struct import unpack_from
import unicodedata
from zipfile import ZipFile
import hashlib
import re
import time
import warnings
from xml.etree import ElementTree as ET

import openpyxl
import xlrd
from xlrd.compdoc import CompDoc

MAX_ROWS = 5000
MAX_COLS = 100
AUTO_HEADER_CONTENT_ROWS = 50
MAX_SCANNED_CELLS = 250000
MAX_PARSE_SECONDS = 15
MAX_CONTENT_ROWS = MAX_ROWS + AUTO_HEADER_CONTENT_ROWS + 1
MAX_SCANNED_ELEMENTS = 1500000
MAX_SCANNED_ROWS = 20000
MAX_SHARED_STRINGS = 250000
MAX_STYLE_RECORDS = 10000
KINDS = {'identity', 'linked_field', 'legacy_assignment'}
RESERVED_FIELDS = {'空格', 'no', 'name', '__proto__', 'constructor', 'prototype',
                   'toString', 'valueOf', 'hasOwnProperty', 'isPrototypeOf',
                   'propertyIsEnumerable', 'toLocaleString', '__defineGetter__',
                   '__defineSetter__', '__lookupGetter__', '__lookupSetter__'}


def text_value(item):
    if item is None:
        return ''
    if isinstance(item, float) and item.is_integer():
        return str(int(item))
    if isinstance(item, datetime):
        return item.isoformat(sep=' ', timespec='seconds')
    return str(item).strip()


def valid_field_name(name):
    def letter_or_number(char):
        return unicodedata.category(char)[0] in {'L', 'N'}
    return (0 < len(name) <= 30 and name not in RESERVED_FIELDS and
            letter_or_number(name[0]) and
            all(letter_or_number(char) or char in ' _-' for char in name))


def valid_excel_header(name):
    # 导入字段保留真实表头；自由字段命名规则不应限制现有 Excel 的标点。
    return (0 < len(name) <= 120 and name not in RESERVED_FIELDS | {'_', '-'} and
            not any(unicodedata.category(char).startswith('C') for char in name))


def schema_from_headers(values):
    headers = [text_value(item) for item in values]
    while headers and not headers[-1]:
        headers.pop()
    if not headers or any(not h for h in headers) or len(set(headers)) != len(headers):
        raise ValueError('表头不能为空或重复')
    if not {'学号', '姓名'}.issubset(headers):
        raise ValueError('第一行必须包含“学号”和“姓名”列')
    if any(not valid_excel_header(h) for h in headers):
        raise ValueError('表头需为 1–120 个字符，不能含控制字符或使用保留名称')
    return [{'name': h, 'key': {'学号': 'no', '姓名': 'name'}.get(h, h)} for h in headers]


def normalize(rows):
    if not rows:
        raise ValueError('工作表为空')
    fields = schema_from_headers(rows[0])
    headers = [field['name'] for field in fields]
    students, seen = [], set()
    for number, row in enumerate(rows[1:], 2):
        values = [text_value(item) for item in row]
        if not any(values):
            continue
        if any(values[len(headers):]):
            raise ValueError(f'第 {number} 行存在无表头数据')
        record = dict(zip(headers, values + [''] * len(headers)))
        student_no, name = record.pop('学号'), record.pop('姓名')
        if not student_no or not name or len(student_no) > 100 or len(name) > 100:
            raise ValueError(f'第 {number} 行学号或姓名为空或过长')
        if student_no in seen:
            raise ValueError(f'第 {number} 行学号重复')
        seen.add(student_no)
        students.append({'student_no': student_no, 'name': name, 'extra_fields': record})
    return fields, students


def inspect_xlsx(content):
    """Bound actual XML cells before loading; dimensions and empty style cells are not data."""
    started, scanned, elements, scanned_rows = time.monotonic(), 0, 0, 0
    shared_strings, style_records = 0, 0
    notices = []
    with ZipFile(BytesIO(content)) as archive:
        entries = archive.infolist()
        if len(entries) > 2000 or sum(item.file_size for item in entries) > 50 * 1024 * 1024:
            raise ValueError('工作簿解压后过大')
        names = set(archive.namelist())
        declared_xml, xml_extensions = set(), set()
        if '[Content_Types].xml' not in names:
            raise ValueError('无法读取工作簿内容类型')
        # Content types identify XML independently from filenames or the chosen text encoding.
        with archive.open('[Content_Types].xml') as content_types:
            for event, element in ET.iterparse(content_types, events=('end',)):
                elements += 1
                if elements > MAX_SCANNED_ELEMENTS:
                    raise ValueError('工作簿 XML 扫描量超过上限')
                if time.monotonic() - started > MAX_PARSE_SECONDS:
                    raise ValueError('工作簿解析超过 15 秒上限')
                content_type = element.attrib.get('ContentType', '').lower()
                if content_type.endswith(('+xml', '/xml')):
                    if element.tag.rsplit('}', 1)[-1] == 'Override':
                        declared_xml.add(element.attrib.get('PartName', '').lstrip('/'))
                    elif element.tag.rsplit('}', 1)[-1] == 'Default':
                        xml_extensions.add(element.attrib.get('Extension', '').lower())
                element.clear()
        if any(name.startswith(('xl/externalLinks/', 'xl/charts/', 'xl/drawings/', 'xl/embeddings/',
                                'xl/pivotTables/', 'xl/pivotCache/')) or name.endswith('vbaProject.bin') for name in names):
            notices.append({'code': 'advanced_features', 'message': '工作簿包含图表、外部链接或复杂对象，后续保存受管副本可能改变或丢失这些内容。请确认后继续。'})
        for entry in entries:
            xml_member = (entry.filename.endswith(('.xml', '.rels')) or entry.filename in declared_xml or
                          entry.filename.rsplit('.', 1)[-1].lower() in xml_extensions)
            if not xml_member:
                # OPC relationships may point to XML parts with arbitrary extensions.
                # Inspect their actual prefix, including BOMs and XML whitespace, before loading.
                with archive.open(entry) as candidate:
                    while True:
                        if time.monotonic() - started > MAX_PARSE_SECONDS:
                            raise ValueError('工作簿解析超过 15 秒上限')
                        prefix = candidate.read(4096)
                        if not prefix:
                            break
                        meaningful = prefix.lstrip(b'\xef\xbb\xbf\xff\xfe\x00\x09\x0a\x0d\x20')
                        if meaningful:
                            xml_member = meaningful.startswith(b'<')
                            break
            if not xml_member:
                continue
            worksheet_xml = bool(re.fullmatch(r'xl/worksheets/[^/]+\.xml', entry.filename))
            with archive.open(entry) as source:
                for event, element in ET.iterparse(source, events=('end',)):
                    elements += 1
                    if elements > MAX_SCANNED_ELEMENTS:
                        raise ValueError('工作簿 XML 扫描量超过上限')
                    if elements % 1000 == 0 and time.monotonic() - started > MAX_PARSE_SECONDS:
                        raise ValueError('工作簿解析超过 15 秒上限')
                    tag = element.tag.rsplit('}', 1)[-1]
                    spreadsheet = element.tag.startswith(('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}',
                                                          '{http://purl.oclc.org/ooxml/spreadsheetml/main}'))
                    if spreadsheet and tag == 'f':
                        raise ValueError('导入表中不能包含公式，请先转换为值')
                    if spreadsheet and tag == 'c':
                        scanned += 1
                        if scanned > MAX_SCANNED_CELLS:
                            raise ValueError('工作簿单元格扫描量超过 250000 上限')
                        if time.monotonic() - started > MAX_PARSE_SECONDS:
                            raise ValueError('工作簿解析超过 15 秒上限')
                        formula = next((child for child in element if child.tag.rsplit('}', 1)[-1] == 'f'), None)
                        if formula is not None:
                            raise ValueError('导入表中不能包含公式，请先转换为值')
                        element.clear()
                    elif spreadsheet and tag == 'row':
                        scanned_rows += 1
                        if scanned_rows > MAX_SCANNED_ROWS:
                            raise ValueError('工作簿格式行扫描量超过 20000 上限')
                        element.clear()
                    elif tag == 'extLst' and not any(item['code'] == 'advanced_features' for item in notices):
                        notices.append({'code': 'advanced_features', 'message': '工作簿包含扩展对象，后续保存受管副本可能改变或丢失这些内容。请确认后继续。'})
                    elif spreadsheet and tag == 'si':
                        shared_strings += 1
                        if shared_strings > MAX_SHARED_STRINGS:
                            raise ValueError('工作簿共享字符串扫描量超过 250000 上限')
                    elif spreadsheet and tag in {'xf', 'font', 'fill', 'border', 'numFmt', 'dxf'}:
                        style_records += 1
                        if style_records > MAX_STYLE_RECORDS:
                            raise ValueError('工作簿样式记录扫描量超过 10000 上限')
                    if not worksheet_xml:
                        element.clear()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        workbook = openpyxl.load_workbook(BytesIO(content), data_only=False, keep_links=True)
    if time.monotonic() - started > MAX_PARSE_SECONDS:
        workbook.close()
        raise ValueError('工作簿解析超过 15 秒上限')
    if caught and not any(item['code'] == 'advanced_features' for item in notices):
        notices.append({'code': 'advanced_features', 'message': '工作簿包含部分不支持的对象，后续保存受管副本可能改变或丢失这些内容。请确认后继续。'})
    sheets = []
    # Load workbook sheet order, and examine only materialized nonempty cells.
    for sheet in workbook.worksheets:
        rows = {}
        for cell in sheet._cells.values():
            if cell.data_type == 'f':
                workbook.close()
                raise ValueError('导入表中不能包含公式，请先转换为值')
            if text_value(cell.value):
                rows.setdefault(cell.row, {})[cell.column] = cell
        if len(set().union(*(set(cells) for cells in rows.values()))) > MAX_COLS:
            workbook.close()
            raise ValueError('每个工作表最多支持 5000 行数据、100 列')
        if len(rows) > MAX_CONTENT_ROWS:
            workbook.close()
            raise ValueError('每个工作表最多支持 5000 行数据，内容行扫描量超过上限')
        sheets.append({'sheet': sheet, 'rows': rows})
    return workbook, sheets, notices


def recommended_identity(cells):
    aliases = {'no': {'学号', '学生学号', '学生编号', '编号', 'studentid', 'studentno'},
               'name': {'姓名', '学生姓名', '名字', 'studentname'}}
    found = {}
    for key, labels in aliases.items():
        matches = [column for column, cell in cells.items()
                   if text_value(cell.value).replace(' ', '').lower() in labels]
        found[key] = matches[0] if len(matches) == 1 else None
    return found


def number_value(cell):
    value = text_value(cell.value)
    if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
        if re.fullmatch(r'0{2,30}', cell.number_format or '') and float(cell.value).is_integer():
            return str(int(cell.value)).zfill(len(cell.number_format))
    return value


def preview_workbook(content, extension, selection=None):
    """Return a decision preview and a parsed result without writing files or database rows."""
    workbook = None
    automatic_selection = selection is None
    try:
        if extension == '.xls':
            old = parse_workbook(content, extension)
            workbook, sheet_data, notices = inspect_xlsx(old['content'])
            notices = [{'code': 'xls_conversion', 'message': old['import_notice']}]
            sheet_data = sheet_data[:1]
        else:
            workbook, sheet_data, notices = inspect_xlsx(content)
            old = None
        candidates = []
        for data in sheet_data:
            headers = []
            for row, cells in list(sorted(data['rows'].items()))[:AUTO_HEADER_CONTENT_ROWS]:
                recommended = recommended_identity(cells)
                if recommended['no'] and recommended['name']:
                    headers.append({'row': row, 'student_no_column': recommended['no'],
                                    'name_column': recommended['name'], 'score': 100})
            candidates.append({'name': data['sheet'].title, 'header_candidates': headers})
        if selection is None:
            preferred = next((item for item in candidates if item['header_candidates']), candidates[0])
            head = preferred['header_candidates'][0] if preferred['header_candidates'] else {'row': 1, 'student_no_column': None, 'name_column': None}
            selection = {'sheet': preferred['name'], 'header_row': head['row'],
                         'student_no_column': head['student_no_column'], 'name_column': head['name_column'], 'columns': [],
                         'acknowledge_warnings': False}
        else:
            selection = dict(selection)
        if old and (selection.get('sheet') != old['sheet'] or selection.get('header_row') != 1):
            raise ValueError('.xls 本轮仅支持第一张工作表、第一行表头；请转换为 .xlsx 后使用智能识别')
        selected = next((data for data in sheet_data if data['sheet'].title == selection.get('sheet')), None)
        if selected is None:
            raise ValueError('请选择有效的工作表')
        header_row = selection.get('header_row')
        if not isinstance(header_row, int) or isinstance(header_row, bool) or not 1 <= header_row <= 1048576:
            raise ValueError('表头行必须为 1–1048576 的整数')
        rows = selected['rows']
        header = rows.get(header_row, {})
        data_rows = [(row, cells) for row, cells in sorted(rows.items()) if row > header_row]
        if len(data_rows) > MAX_ROWS:
            raise ValueError('每个工作表最多支持 5000 行数据、100 列')
        columns = sorted(set(header).union(*(set(cells) for row, cells in data_rows)))
        if len(columns) > MAX_COLS:
            raise ValueError('每个工作表最多支持 5000 行数据、100 列')
        anomalies = []
        def issue(row, code, message):
            anomalies.append({'row': row, 'code': code, 'message': message})
        no_column, name_column = selection.get('student_no_column'), selection.get('name_column')
        if no_column not in columns or name_column not in columns or no_column == name_column:
            issue(header_row, 'identity_mapping', '请分别指定学号列和姓名列')
        overrides = {item['column']: item['kind'] for item in selection.get('columns', [])}
        if len(overrides) != len(selection.get('columns', [])) or set(overrides) - set(columns):
            raise ValueError('列分类包含重复列或不存在的列')
        result_columns, fields, mapping, legacy = [], [], [], []
        header_names = set()
        for column in columns:
            cell = header.get(column)
            label = text_value(cell.value) if cell else ''
            if not label:
                issue(header_row, 'missing_header', f'{openpyxl.utils.get_column_letter(column)} 列含数据但没有表头')
            elif label in header_names:
                issue(header_row, 'duplicate_header', f'表头“{label}”重复')
            elif not valid_excel_header(label):
                issue(header_row, 'invalid_header', '表头需为 1–120 个字符，不能含控制字符或使用保留名称')
            header_names.add(label)
            values = [text_value(cells[column].value) for row, cells in data_rows if column in cells]
            marked = sum(value in {'✓', '√'} for value in values)
            kind = 'identity' if column in {no_column, name_column} else overrides.get(column)
            if kind is None:
                kind = 'legacy_assignment' if (marked and all(value in {'✓', '√'} for value in values)) else 'linked_field'
            if kind not in KINDS or (kind == 'identity') != (column in {no_column, name_column}):
                raise ValueError('仅学号列和姓名列可分类为身份字段')
            canonical = '学号' if column == no_column else '姓名' if column == name_column else label
            key = {'学号': 'no', '姓名': 'name'}.get(canonical, canonical)
            result_columns.append({'column': column, 'letter': openpyxl.utils.get_column_letter(column),
                                   'name': label, 'kind': kind, 'sample_values': list(dict.fromkeys(values))[:3], 'mark_count': marked})
            mapping.append({'column': column, 'name': label, 'field_name': canonical, 'kind': kind})
            if kind == 'legacy_assignment':
                legacy.append(label)
            else:
                fields.append({'name': canonical, 'key': key, 'kind': kind, 'column': column})
        if len({field['name'] for field in fields}) != len(fields):
            issue(header_row, 'duplicate_field', '身份映射后字段名称重复，请调整映射或原始表头')
        students, seen, row_map = [], {}, {}
        for row, cells in data_rows:
            no_cell, name_cell = cells.get(no_column), cells.get(name_column)
            no, name = number_value(no_cell) if no_cell else '', text_value(name_cell.value) if name_cell else ''
            if not no or not name or len(no) > 100 or len(name) > 100:
                issue(row, 'empty_identity', '学号或姓名为空或过长')
                continue
            if no_cell.data_type == 'n' and (not isinstance(no_cell.value, (int, float)) or isinstance(no_cell.value, bool)
                    or not float(no_cell.value).is_integer() or abs(no_cell.value) >= 10 ** 15
                    or re.search(r'[Ee][+-]', no_cell.number_format or '')):
                issue(row, 'number_precision', '学号存在科学计数法或精度风险，请在原表中改为准确文本后重试')
            if no in seen:
                issue(row, 'duplicate_student_no', '学号重复')
                if not any(item['row'] == seen[no] and item['code'] == 'duplicate_student_no' for item in anomalies):
                    issue(seen[no], 'duplicate_student_no', '学号重复')
            else:
                seen[no] = row
            extras = {item['field_name']: text_value(cells[item['column']].value) if item['column'] in cells else ''
                      for item in mapping if item['kind'] == 'linked_field'}
            students.append({'student_no': no, 'name': name, 'extra_fields': extras, 'source_row': row})
            row_map[no + '\u0000' + name] = row
        if not students:
            issue(header_row, 'empty_roster', '没有识别到有效学生')
        selection['columns'] = [{'column': item['column'], 'kind': item['kind']} for item in result_columns]
        selection.setdefault('acknowledge_warnings', False)
        ambiguous = automatic_selection and sum(len(item['header_candidates']) for item in candidates) > 1
        if ambiguous:
            notices = notices + [{'code': 'selection_required', 'message': '检测到多个候选，请选择工作表和表头行后重新识别。'}]
        locator = {'version': 1, 'sheet': selected['sheet'].title, 'header_row': header_row,
                   'student_no_column': no_column, 'name_column': name_column, 'columns': mapping, 'student_rows': row_map}
        blocked_rows = {error['row'] for error in anomalies}
        result = {'source_sha256': hashlib.sha256(content).hexdigest(), 'extension': extension,
                  'sheets': candidates, 'selection': selection, 'columns': result_columns,
                  'student_count': sum(item['source_row'] not in blocked_rows for item in students),
                  'anomalies': anomalies, 'warnings': notices,
                  'can_confirm': not anomalies and not ambiguous,
                  'sample_students': [{'row': item['source_row'], **{key: item[key] for key in ['student_no', 'name', 'extra_fields']}}
                                      for item in students[:5]],
                  'header_scan_limit': AUTO_HEADER_CONTENT_ROWS, 'scanned_cell_limit': MAX_SCANNED_CELLS}
        parsed = {'sheet': selected['sheet'].title, 'fields': fields, 'students': students,
                  'content': old['content'] if old else content, 'import_notice': old['import_notice'] if old else '',
                  'locator': locator, 'legacy_assignment_columns': legacy}
        return result, parsed
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('无法读取工作簿，请上传有效的 Excel 文件') from exc
    finally:
        if workbook is not None:
            workbook.close()


def reject_xls_formulas(content):
    # xlrd 返回公式的缓存值，须检查 BIFF 记录，避免将公式误当作名单原值。
    if content.startswith(b'\xd0\xcf\x11\xe0'):
        document = CompDoc(content)
        stream = document.get_named_stream('Workbook') or document.get_named_stream('Book')
    else:
        stream = content
    if not stream:
        raise ValueError('无法读取工作簿')
    offset = 0
    while offset + 4 <= len(stream):
        code, length = unpack_from('<HH', stream, offset)
        if code in {0x0006, 0x0206, 0x0406}:
            raise ValueError('导入表中不能包含公式，请先转换为值')
        offset += 4 + length


def parse_workbook(content: bytes, extension: str):
    """返回第一张表的真实 schema、名单及管理副本；源文件字节由存储层另行保留。"""
    workbook = converted = None
    try:
        if extension == '.xlsx':
            workbook, sheet_data, notices = inspect_xlsx(content)
            rows = []
            for index, data in enumerate(sheet_data):
                sheet, content_rows = data['sheet'], data['rows']
                if len([row for row in content_rows if row > 1]) > MAX_ROWS:
                    raise ValueError('每个工作表最多支持 5000 行数据、100 列')
                if index == 0:
                    maximum = max(content_rows, default=1)
                    last_column = max((column for cells in content_rows.values() for column in cells), default=0)
                    if maximum > MAX_ROWS + 1 or last_column > MAX_COLS:
                        raise ValueError('请先使用导入预览确认工作表、表头行和列映射')
                    rows = [[sheet.cell(row, column).value for column in range(1, last_column + 1)]
                            for row in range(1, maximum + 1)]
            sheet_name = workbook.worksheets[0].title
            managed_content, notice = content, ''
        else:
            reject_xls_formulas(content)
            workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
            converted = openpyxl.Workbook()
            converted.remove(converted.active)
            rows = []
            for index, sheet in enumerate(workbook.sheets()):
                if sheet.nrows > MAX_ROWS + 1 or sheet.ncols > MAX_COLS:
                    raise ValueError('每个工作表最多支持 5000 行数据、100 列')
                target = converted.create_sheet(sheet.name)
                for number in range(sheet.nrows):
                    values = []
                    for cell in sheet.row(number):
                        value = cell.value
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            value = xlrd.xldate_as_datetime(value, workbook.datemode)
                        elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                            value = bool(value)
                        values.append(value)
                    target.append(values)
                    # Excel 的文本值即使以等号开头也必须仍是文本，不能在转换时变成公式。
                    for column, cell in enumerate(sheet.row(number), 1):
                        if cell.ctype == xlrd.XL_CELL_TEXT:
                            target.cell(row=number + 1, column=column).data_type = 's'
                    if index == 0:
                        rows.append(values)
            sheet_name = workbook.sheet_by_index(0).name
            stream = BytesIO()
            converted.save(stream)
            managed_content = stream.getvalue()
            notice = '已将 .xls 管理副本转为 .xlsx，保留各工作表的单元格值；样式可能变化，原文件已保留。'
        fields, students = normalize(rows)
        return {'sheet': sheet_name, 'fields': fields, 'students': students,
                'content': managed_content, 'import_notice': notice}
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('无法读取工作簿，请上传有效的 Excel 文件') from exc
    finally:
        if isinstance(workbook, xlrd.book.Book):
            workbook.release_resources()
        elif workbook is not None:
            workbook.close()
        if converted is not None:
            converted.close()


def parse_roster(content: bytes, extension: str):
    parsed = parse_workbook(content, extension)
    return parsed['sheet'], parsed['students']


def header_positions(sheet, expected_headers, locator=None):
    row = locator['header_row'] if locator else 1
    positions = sorted((cell.column, text_value(cell.value)) for cell in sheet._cells.values()
                       if cell.row == row and text_value(cell.value))
    if [name for column, name in positions] != expected_headers or len(set(expected_headers)) != len(expected_headers):
        raise ValueError('收作业表结构已变化，请联系管理员检查')
    if locator:
        original = locator['columns']
        if positions[:len(original)] != [(item['column'], item['name']) for item in original]:
            raise ValueError('收作业表列映射已变化，请联系管理员检查')
    return row, positions


def append_assignment(content, sheet_name, expected_headers, assignment, locator=None):
    """只生成新版本字节，不覆盖导入原件或当前版本。"""
    workbook = openpyxl.load_workbook(BytesIO(content))
    try:
        sheet = workbook[sheet_name]
        header_row, positions = header_positions(sheet, expected_headers, locator)
        headers = [name for column, name in positions]
        if assignment in headers:
            raise ValueError('收作业表已存在同名列，请更换本次作业列名称')
        if len(headers) >= MAX_COLS:
            raise ValueError('收作业表已达到 100 列上限')
        new_column = positions[-1][0] + 1
        if new_column > 16384:
            raise ValueError('收作业表没有可新增的 Excel 列')
        sheet.cell(row=header_row, column=new_column, value=assignment)
        stream = BytesIO()
        workbook.save(stream)
        return stream.getvalue()
    finally:
        workbook.close()


def mark_submission(content, sheet_name, expected_headers, assignment, student_no, name, locator=None):
    """按快照学号与姓名定位唯一行，只在当前作业列写入 ✓ 并返回新版本。"""
    try:
        workbook = openpyxl.load_workbook(BytesIO(content))
    except Exception as exc:
        raise ValueError('收作业表无法读取，请联系管理员检查') from exc
    try:
        if sheet_name not in workbook.sheetnames:
            raise ValueError('收作业表工作表已变化，请联系管理员检查')
        sheet = workbook[sheet_name]
        header_row, positions = header_positions(sheet, expected_headers, locator)
        headers = [label for column, label in positions]
        if assignment not in headers:
            raise ValueError('收作业表结构已变化，请联系管理员检查')
        no_column = locator['student_no_column'] if locator else positions[headers.index('学号')][0]
        name_column = locator['name_column'] if locator else positions[headers.index('姓名')][0]
        candidates = {cell.row for cell in sheet._cells.values()
                      if cell.row > header_row and cell.column in {no_column, name_column} and text_value(cell.value)}
        if len(candidates) > MAX_ROWS:
            raise ValueError('收作业表学生行数已超过上限，请联系管理员检查')
        # Verify saved row and still check uniqueness: an introduced duplicate must never get a silent ✓.
        saved = (locator or {}).get('student_rows', {}).get(student_no + '\u0000' + name)
        ordered = ([saved] if saved in candidates else []) + sorted(candidates - ({saved} if saved else set()))
        rows = [row for row in ordered
                if number_value(sheet.cell(row, no_column)) == student_no and
                text_value(sheet.cell(row, name_column).value) == name]
        if len(rows) != 1:
            raise ValueError('收作业表中的学号与姓名不再对应唯一学生，请联系管理员检查')
        sheet.cell(rows[0], positions[headers.index(assignment)][0], '✓')
        stream = BytesIO()
        workbook.save(stream)
        return stream.getvalue()
    finally:
        workbook.close()
