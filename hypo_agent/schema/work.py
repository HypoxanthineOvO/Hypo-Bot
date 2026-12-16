from pathlib import PurePosixPath
from typing import Literal
from pydantic import Field, model_validator
from .base import Model, Time, Error, Label
from .sending import AskContext, Answer


class SendBlock(Model):
    snd_id: str


class CapBlock(Model):
    cap_id: str


class TaskBlock(Model):
    tsk_id: str
    action_kind: Literal["config_change", "service_restart", "data_write", "office_write", "vault_access", "other"] = "other"


class AskChange(Model):
    subject: str
    before: str
    after: str


class Ask(Model):
    id: str
    code: int
    trace_id: str
    from_node: str
    question: str
    context: AskContext
    options: list[str]
    urgency: Literal["now", "nightly"]
    default_option: str | None = None
    change: AskChange | None = None
    blocks: SendBlock | CapBlock | TaskBlock | None = None
    status: Literal["open", "answered", "expired"] = "open"
    answer: Answer | None = None
    expires_at: Time

    @model_validator(mode="after")
    def no_block_default(self):
        if self.blocks and self.default_option is not None:
            raise ValueError("有 blocks 的请示不能带默认选项")
        return self


class Executor(Model):
    kind: Literal["pi_worker", "local_session", "acp", "codex", "agy_acp", "zcode", "pipeline"]
    machine: str | None = None
    ref: str | None = None
    profile: str | None = None
    report_profile: str | None = None
    mode: Literal["readonly", "office_write", "propose_fix", "execute_approved"] = "readonly"
    urgent: bool = False


class Task(Model):
    id: str
    trace_id: str
    owner_node: str
    title: str
    brief: str
    executor: Executor | None = None
    status: Literal["running", "waiting_owner", "waiting_other", "done", "failed", "timed_out"]
    due: Time | None = None
    repeat_every_s: int | None = Field(default=None, ge=60, le=30 * 86400)
    repeat_until: Time | None = None
    last_note: str = ""
    outputs: list[str] = Field(default_factory=list)
    updated_at: Time


class TaskReport(Model):
    tsk_id: str | None = None
    executor_ref: str
    result: Literal["done", "failed", "question"]
    summary: str
    outputs: list[str] = Field(default_factory=list)


class Transport(Model):
    type: Literal["mcp", "http", "fixture"]
    endpoint: str | None = None
    unix_socket: str | None = None

    @model_validator(mode="after")
    def unix_socket_path(self):
        if self.unix_socket is not None:
            path = PurePosixPath(self.unix_socket)
            if (self.type != "http" or not path.is_absolute() or path == path.parent
                    or ".." in path.parts or "\x00" in self.unix_socket):
                raise ValueError("unix_socket 只适用于 HTTP，且必须是绝对套接字路径")
        return self
