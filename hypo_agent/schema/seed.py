"""本机管理命令的数据合同；不是控制台页面 API。"""
from typing import Any
from pydantic import Field
from .base import Model


class SeedItem(Model):
    table: str
    id: str
    name: str


class SeedFieldChange(Model):
    field: str
    current: Any
    file: Any


class SeedConflict(SeedItem):
    fields: list[SeedFieldChange]


class SeedDiffResponse(Model):
    added: list[SeedItem] = Field(default_factory=list)
    conflicts: list[SeedConflict] = Field(default_factory=list)
    database_only: list[SeedItem] = Field(default_factory=list)


class SeedRequest(Model):
    seed_dir: str | None = None
    data_dir: str | None = None
    take_file: list[str] = Field(default_factory=list)
    fill_only: bool = False
    interview_overrides: bool = False


class SeedApplyResponse(Model):
    added: list[SeedItem]
    overwritten: list[SeedItem]
    skipped: list[SeedItem]
    journal_id: str
    history_dir: str | None = None


class SeedExportResponse(Model):
    tables: dict[str, list[dict]]


class SeedStatusResponse(Model):
    data_dir: str
