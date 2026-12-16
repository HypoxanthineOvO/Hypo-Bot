import os
import re
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$"
UNIT_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,119}\.service$"
ENV_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"
DEFAULT_WORKS_ORIGIN = "http://127.0.0.1:4173"
DEFAULT_WORKS_SOURCE = "AI 写入 · Hypo-Agent"
StableId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Teacher = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]

LIVE_DEFAULT_UNITS = (
    "hypo-agent-observation-core.service",
    "hypo-agent-observation-console.service",
    "hypo-agent-observation-dsh.service",
    "hypo-agent-observation-wechat.service",
    "hypo-agent-observation-qq.service",
    "hypo-agent-observation-telegram.service",
    "hypo-agent-observation-readonly-real.service",
    "hypo-agent-mail-watch.service",
    "hypo-agent-ops-watch.service",
    "hypo-works.service",
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class SmtpAccount(Strict):
    id: StableId
    host: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}$")
    port: int = Field(default=465, ge=1, le=65535)
    tls: Literal["ssl", "starttls"] = "ssl"
    proxy: str | None = Field(default=None, pattern=r"^http://[a-zA-Z0-9.-]+:[0-9]{1,5}/?$")
    alias: StableId
    from_address: str | None = None


class MailSendConfig(Strict):
    accounts: list[SmtpAccount] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_accounts(self):
        if len({a.id for a in self.accounts}) != len(self.accounts):
            raise ValueError("duplicate SMTP account")
        return self


class Settings(Strict):
    works_origin: str = DEFAULT_WORKS_ORIGIN
    works_source_label: str = Field(default=DEFAULT_WORKS_SOURCE, min_length=1, max_length=100)
    works_timeout_s: float = Field(default=5.0, gt=0, le=60)
    works_write_timeout_s: float = Field(default=15.0, gt=0, le=60)
    works_undo_db_path: str | None = None
    works_undo_hours: int = Field(default=24, ge=1)
    lesson_project_roots: list[StableId] = Field(default_factory=lambda: ["courses", "teaching"], min_length=1)
    teacher_by_event: dict[StableId, Teacher] = Field(default_factory=dict)
    units: list[str] = Field(default_factory=lambda: [
        "hypo-agent-observation-core.service", "hypo-agent-observation-console.service",
        "hypo-agent-observation-dsh.service", "hypo-agent-observation-wechat.service",
        "hypo-agent-observation-qq.service", "hypo-agent-observation-telegram.service",
        "hypo-agent-observation-readonly-real.service",
        "hypo-works.service",
    ], min_length=1)
    redaction_mode: Literal["strict", "ops_diagnostic"] = "strict"
    bill_origin: str | None = None
    bill_token_env: str | None = Field(default="HYPO_BILL_AGENT_TOKEN", pattern=ENV_PATTERN)
    bill_token_file: str | None = None
    bill_timeout_s: float = Field(default=5.0, gt=0, le=30)
    dsh_device_launch_file: str | None = None
    dsh_service_unit: str | None = Field(default=None, pattern=UNIT_PATTERN)
    coding_watch_state_file: str | None = None
    dsh_timeout_s: float = Field(default=8.0, gt=0, le=30)
    proactive_state_db_path: str = "~/.local/share/hypo-agent/proactive_state.db"
    idle_tasks_file: str | None = None
    idle_task_default_pools: list[str] = Field(default_factory=list)
    mail_origin: str | None = Field(default=None, pattern=r"^http://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?/?$")
    mail_send: MailSendConfig | None = None
    mail_files_dir: str = Field(default_factory=lambda: str(
        Path(os.environ.get("HYPO_AGENT_DATA_DIR") or "~/.local/share/hypo-agent") / "files"))
    mail_cache_dir: str = "~/.local/share/hypo-mail/attachments"
    mail_archive_db_path: str | None = Field(
        default_factory=lambda: os.environ.get("HYPO_MAIL_ARCHIVE_DB") or "~/.local/share/hypo-agent/mail_archive.db",
    )
    storage_ops_helper: str = "/usr/local/sbin/hypo-storage-ops"
    storage_ops_use_sudo: bool = True

    @model_validator(mode="after")
    def unit_names(self):
        if len(set(self.units)) != len(self.units) or any(not re.fullmatch(UNIT_PATTERN, unit) for unit in self.units):
            raise ValueError("units must be unique exact user service names")
        if self.bill_origin is not None and not self.bill_origin.startswith(("http://", "https://")):
            raise ValueError("bill_origin must start with http:// or https://")
        if not self.works_origin.startswith(("http://", "https://")):
            raise ValueError("works_origin must start with http:// or https://")
        return self


def load(path: Path) -> Settings:
    return Settings.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
