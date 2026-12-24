"""Configuration loader for the generic Hypo-Channel v1 adapter."""
from __future__ import annotations

import os
from pathlib import Path
import tomllib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hypo_agent.config.adapter_specs import _validate_loopback_url
from hypo_agent.schema.channel_v1 import AccountRole


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChannelBindingConfig(_Strict):
    channel_id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    platform: str = Field(min_length=1)
    role: AccountRole = "hybrid"
    native_self_id: str | None = None
    owner_accounts: list[str] = Field(default_factory=list)
    owner_names: list[str] = Field(default_factory=list)
    assistant_accounts: list[str] = Field(default_factory=list)
    assistant_names: list[str] = Field(default_factory=list)
    include_places: list[str] = Field(default_factory=list)
    exclude_places: list[str] = Field(default_factory=list)
    suppress_places_when_channel_healthy: dict[str, list[str]] = Field(default_factory=dict)
    allow_send: bool = False
    allow_send_files: bool = False
    send_allow_all: bool = False
    send_allowlist: list[str] = Field(default_factory=list)
    send_wait_ms: int = Field(default=3000, ge=0, le=30000)
    send_poll_interval_s: float = Field(default=0.15, gt=0)
    send_poll_timeout_s: float = Field(default=15.0, gt=0)

    @model_validator(mode="after")
    def validate_role_and_send(self) -> ChannelBindingConfig:
        if self.role == "observer" and (self.allow_send or self.allow_send_files):
            raise ValueError("observer 账号严格只读，不能开启 allow_send 或 allow_send_files")
        if self.role != "observer" and self.allow_send:
            cleaned = [item.strip() for item in self.send_allowlist if isinstance(item, str) and item.strip()]
            self.send_allowlist = cleaned
            if not self.send_allow_all and not cleaned:
                raise ValueError("开启 allow_send 且未放开 send_allow_all 时，必须配置非空 send_allowlist")
        if self.role != "observer" and self.suppress_places_when_channel_healthy:
            raise ValueError("仅 observer 账号可配置共群抑制兜底")
        return self


class ChannelAdapterConfig(_Strict):
    url: str = "http://127.0.0.1:6380"
    token: str | None = None
    token_file: str | None = None
    consumer: str = Field(default="hypo-agent", min_length=1)
    core_files_dir: Path = Path("data/files")
    use_sse: bool = True
    start_from: Literal["latest", "beginning"] = "latest"
    sse_reconnect_min_s: float = Field(default=0.2, gt=0)
    sse_reconnect_max_s: float = Field(default=10.0, gt=0)
    poll_interval_s: float = Field(default=2.0, gt=0)
    page_limit: int = Field(default=200, ge=1, le=1000)
    push_batch_size: int = Field(default=100, ge=1, le=1000)
    health_stale_s: float = Field(default=30.0, gt=0)
    request_timeout_s: float = Field(default=10.0, gt=0)
    attachment_max_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    attachment_pending_retry_delays_s: tuple[float, ...] = (0.5, 2.0, 5.0, 15.0, 30.0)
    attachment_pending_batch_limit: int = Field(default=10, ge=1, le=100)
    channels: list[ChannelBindingConfig] = Field(min_length=1)

    @field_validator("url")
    @classmethod
    def check_loopback(cls, value: str) -> str:
        _validate_loopback_url(value)
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_unique(self) -> ChannelAdapterConfig:
        ids = [binding.channel_id for binding in self.channels]
        if len(set(ids)) != len(ids):
            raise ValueError("channels.channel_id 不能重复")
        accounts = [binding.account_id for binding in self.channels]
        if len(set(accounts)) != len(accounts):
            raise ValueError("同一个 Hypo-Channel v1 account_id 只能绑定一个 channel_id")
        by_id = {binding.channel_id: binding for binding in self.channels}
        for binding in self.channels:
            for primary, convs in binding.suppress_places_when_channel_healthy.items():
                if primary == binding.channel_id or primary not in by_id or not convs:
                    raise ValueError("共群抑制需要指定同一适配器内的另一个可写渠道和非空会话列表")
                if by_id[primary].platform != binding.platform:
                    raise ValueError("共群抑制只能在同平台账号之间配置")
        if self.sse_reconnect_max_s < self.sse_reconnect_min_s:
            raise ValueError("sse_reconnect_max_s 不能小于 sse_reconnect_min_s")
        return self


def resolve_gateway_token(config: ChannelAdapterConfig, env=None) -> str | None:
    env = os.environ if env is None else env
    if config.token and config.token.strip():
        return config.token.strip()
    if config.token_file:
        path = Path(os.path.expanduser(config.token_file))
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
    for key in ("HYPO_CHANNEL_TOKEN",):
        value = env.get(key, "").strip()
        if value:
            return value
    token_file = env.get("HYPO_CHANNEL_TOKEN_FILE", "").strip()
    if token_file:
        path = Path(os.path.expanduser(token_file))
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
    return None


def load_channel_config(path: str | Path) -> ChannelAdapterConfig:
    target = Path(path)
    if target.suffix.lower() == ".toml":
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    else:
        import yaml
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件顶层须为对象: {target}")
    return ChannelAdapterConfig.model_validate(raw)
