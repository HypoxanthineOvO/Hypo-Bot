"""架构清单的英文键响应；中文值、顺序和布局信息保持原样。"""
from typing import Literal
from pydantic import Field
from .base import Model
from .console import ModuleHealth


class ArchitectureGroup(Model):
    id: str
    name: str
    note: str = ""
    column: str
    columns: int = Field(ge=1, le=8)


class ArchitectureBug(Model):
    date: str
    description: str
    resolved: bool = False


class ArchitectureModule(Model):
    id: str
    name: str
    description: str = ""
    type: str
    nature: str
    program: str
    config_driven: str
    group_id: str
    status: str
    bug_count: int = Field(default=0, ge=0)
    bugs: list[ArchitectureBug] = Field(default_factory=list)
    note: str = ""
    span: int = Field(default=1, ge=1)
    health: ModuleHealth | None = None
    impl: Literal["real", "fake", "none"] = "none"
    impl_detail: str = ""


class ArchitectureEdge(Model):
    source: str
    target: str
    label: str = ""
    path: str
    bidirectional: bool = False


class ArchitectureRole(Model):
    id: str
    name: str
    description: str = ""


class ArchitectureResponse(Model):
    title: str
    groups: list[ArchitectureGroup]
    modules: list[ArchitectureModule]
    edges: list[ArchitectureEdge]
    roles: list[ArchitectureRole]
