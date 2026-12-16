from typing import Annotated, Literal
from pydantic import Field, StringConstraints, model_validator
from .base import Model, Time
from .work import Executor
from .proposals import NodeDraft, PersonDraft, PlaceDraft


class OwnerDelegationArgs(Model):
    action: Literal["set", "get", "clear"]
    reason: str = Field(default="", max_length=200)
    until: Time | None = None
    duration_minutes: int | None = Field(default=None, gt=0)
    mode: Literal["hard_unavailable", "soft_busy"] = "hard_unavailable"
    target_person_ids: list[str] = Field(default_factory=list)
    target_names: list[str] = Field(default_factory=list)
    instructions: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def check_window(self):
        if self.action == "set":
            if not self.reason.strip() or (self.until is None) == (self.duration_minutes is None):
                raise ValueError("请说明原因，并指定截止时间或持续分钟数")
        elif self.model_fields_set - {"action"}:
            raise ValueError("查看或结束委托无需其他参数")
        return self


class OwnerDelegationResult(Model):
    enabled: bool
    active: bool
    ready: bool = False
    warnings: list[str] = Field(default_factory=list)
    delegation: dict | None = None
    target_names: list[str] = Field(default_factory=list)


class StandingVaultGrant(Model):
    id: str = Field(min_length=1, max_length=64)
    entry: str = Field(min_length=1, max_length=128)
    fields: list[str] = Field(default_factory=list, strict=True)
    machines: list[str] = Field(default_factory=list, strict=True)
    readonly_only: bool = True
    description: str = ""


class StandingGrantArgs(Model):
    action: Literal["list", "add_vault", "remove_vault"]
    entry: str | None = Field(default=None, min_length=1, max_length=128)
    id: str | None = Field(default=None, min_length=1, max_length=64)
    fields: list[str] = Field(default_factory=list, strict=True)
    machines: list[str] = Field(default_factory=list, strict=True)
    description: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def check_action(self):
        supplied = self.model_fields_set - {"action"}
        if self.action == "add_vault":
            if not self.entry or "id" in supplied:
                raise ValueError("新增授权须指定条目")
        elif self.action == "remove_vault":
            if supplied - {"id", "entry"} or bool(self.id) == bool(self.entry):
                raise ValueError("撤销授权须指定条目或规则编号，两者二选一")
        elif supplied:
            raise ValueError("查看授权无需其他参数")
        return self


class StandingGrantResult(Model):
    grants: list[StandingVaultGrant]
    changed: bool = False


class HandoffArgs(Model):
    node_id: str | None = None
    reason: str


class WorkerSpawnArgs(Model):
    title: str
    brief: str
    executor: Executor
    inputs: list[str] = Field(default_factory=list)
    due: Time | None = None
    approved_ask_id: str | None = None


class WorkerInjectArgs(Model):
    tsk_id: str
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class NodeProposeArgs(Model):
    kind: Literal["node", "place"]
    draft: NodeDraft | PlaceDraft
    merge_into: str | None = None
    reason: str

    @model_validator(mode="before")
    @classmethod
    def select_draft(cls, data):
        if isinstance(data, dict) and data.get("kind") in ("node", "place"):
            data = dict(data)
            model = NodeDraft if data["kind"] == "node" else PlaceDraft
            draft = data.get("draft", {})
            data["draft"] = model.model_validate(draft)
        return data


class PeopleProposeArgs(Model):
    draft: PersonDraft
    reason: str


class AskAnswerArgs(Model):
    ask_id: str
    choice: str
    note: str | None = None


class TaskListArgs(Model):
    status: str | None = None
    owner_node: str | None = None
    query: str = ""
    limit: int = Field(default=20, ge=1, le=50)


class ToolInvocation(Model):
    dlv_id: str
    tool_call_id: str
    name: str
    arguments: dict
