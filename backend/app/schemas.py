import json
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .importer import valid_field_name


class TableInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=120)

    @field_validator('name')
    @classmethod
    def clean_name(cls, value):
        if not value.strip():
            raise ValueError('名称不能为空')
        return value.strip()


class DraftInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    payload: dict[str, Any] = Field(default_factory=dict)
    expected_updated_at: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator('payload')
    @classmethod
    def bounded_payload(cls, value):
        if len(json.dumps(value, ensure_ascii=False).encode()) > 100 * 1024:
            raise ValueError('草稿内容过大')
        return value


class CustomField(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(min_length=1, max_length=100)
    name: str

    @field_validator('name')
    @classmethod
    def clean_field(cls, value):
        value = value.strip()
        if not valid_field_name(value):
            raise ValueError('自由字段名称不符合要求')
        return value


class ProjectInput(TableInput):
    draft_id: str = Field(min_length=1, max_length=100)
    course_table_id: str = Field(min_length=1, max_length=100)
    assignment_column_name: str
    note: str = Field(default='', max_length=10000)
    deadline: datetime
    allow_resubmit: bool = True
    allowed_extensions: list[str] = Field(min_length=1, max_length=30)
    naming_tokens: list[str] = Field(min_length=1, max_length=50)
    export_path: str = Field(default='下载文件夹', max_length=1000)
    submission_fields: list[str] = Field(min_length=2, max_length=100)
    custom_fields: list[CustomField] = Field(default_factory=list, max_length=30)

    @field_validator('assignment_column_name')
    @classmethod
    def clean_assignment(cls, value):
        value = value.strip()
        if not valid_field_name(value):
            raise ValueError('作业列名称需为 1–30 个汉字、字母或数字，可含空格、下划线或连字符')
        return value

    @field_validator('deadline', mode='before')
    @classmethod
    def deadline_is_iso(cls, value):
        if not isinstance(value, str):
            raise ValueError('截止时间必须是带时区的 ISO 时间')
        return value

    @field_validator('deadline')
    @classmethod
    def deadline_has_timezone(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('截止时间必须包含时区')
        return value

    @field_validator('allowed_extensions')
    @classmethod
    def extensions_are_safe(cls, value):
        normalized = [item.strip().lower().removeprefix('.') for item in value]
        if any(not re.fullmatch('[a-z0-9]{1,10}', item) for item in normalized):
            raise ValueError('允许格式需为有效扩展名')
        if len(set(normalized)) != len(normalized):
            raise ValueError('允许格式不能重复')
        return normalized

    @field_validator('submission_fields')
    @classmethod
    def required_identity_fields(cls, value):
        if not {'学号', '姓名'}.issubset(value) or len(set(value)) != len(value):
            raise ValueError('提交字段必须包含学号和姓名，且不能重复')
        return value


class StatusInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['active', 'closed']


class ExportInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    snapshot_id: str = Field(pattern=r'^[a-f0-9]{64}$')


class ImportColumn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    column: int = Field(ge=1, le=16384)
    kind: Literal['identity', 'linked_field', 'legacy_assignment']


class ImportSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sheet: str = Field(min_length=1, max_length=31)
    header_row: int = Field(ge=1, le=1048576)
    student_no_column: int | None = Field(default=None, ge=1, le=16384)
    name_column: int | None = Field(default=None, ge=1, le=16384)
    columns: list[ImportColumn] = Field(default_factory=list, max_length=100)
    acknowledge_warnings: bool = False
