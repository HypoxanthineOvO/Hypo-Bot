"""后台执行器委派的数据结构。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass
class ProposedAction:
    action_kind: Literal["config_change", "service_restart", "data_write", "office_write", "vault_access", "other",
                         "delete_data", "auth_secret_change", "core_code_deploy", "spend_money",
                         "external_secret_transfer"]
    subject: str
    before: str = ""
    after: str = ""
    command_or_plan: str = ""
    target_machine: str = ""
    explicit_kind: bool = True
    hard_redline_risk: str | None = None


@dataclass
class WorkerRunResult:
    status: Literal["done", "needs_approval", "failed", "timed_out"]
    summary: str
    report_markdown: str = ""
    session_ref: str | None = None
    steps_used: int = 0
    proposed_action: ProposedAction | None = None
    driver: str = ""
    model: str = ""
    report_model: str | None = None
    error: str | None = None
    progress_notes: list[str] = field(default_factory=list)
