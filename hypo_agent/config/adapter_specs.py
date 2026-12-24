"""Core-owned adapter config contracts so core never imports adapters.*."""
from __future__ import annotations

from ipaddress import ip_address
import math
import os
from pathlib import Path
import re
import tomllib
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .models import ChannelID

DEFAULT_WECHAT_URL = "http://127.0.0.1:6180"
DEFAULT_WECHAT_CLIENT_CONFIG = "~/.config/hypo-wechat/client.toml"
DEFAULT_QQ_URL = "http://127.0.0.1:6280"
DEFAULT_QQ_CLIENT_CONFIG = "~/.config/hypo-qq/client.toml"
QQBOT_DEFAULT_INTENTS = (1 << 25) | (1 << 30) | (1 << 12) | (1 << 26)
QQBOT_INLINE_MAX_BYTES = 5 * 1024 * 1024
QQBOT_UPLOAD_MAX_BYTES = 100 * 1024 * 1024
_OPENID = re.compile(r"[a-zA-Z0-9_-]+")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _validate_loopback_url(value: str | httpx.URL) -> None:
    try:
        url = httpx.URL(value)
        host = url.host
        if url.scheme in {"http", "https"} and (
            host == "localhost" or ("%" not in host and ip_address(host).is_loopback)
        ):
            return
    except (httpx.InvalidURL, TypeError, ValueError):
        pass
    raise ValueError("上游 URL 必须使用 HTTP(S) 回环地址（127.0.0.0/8、[::1] 或 localhost）")


class QQBotBindingSpec(_Strict):
    channel_id: ChannelID = "qq"
    credentials_env_file: Path | None = None
    allowed_groups: set[str] = Field(default_factory=set)
    allowed_users: set[str] = Field(default_factory=set)
    allow_all_groups: bool = False
    allow_all_users: bool = False
    allow_send: bool = True
    bot_member_openids: set[str] = Field(default_factory=set)
    group_trigger_prefixes: list[str] = Field(default_factory=list)
    markdown_support: bool = True

    @model_validator(mode="after")
    def check_destinations(self):
        if self.allowed_groups & self.allowed_users:
            raise ValueError("QQ群聊和单聊白名单不能包含相同的 OpenID")
        if not all(_OPENID.fullmatch(value) for value in self.allowed_groups | self.allowed_users):
            raise ValueError("QQ 白名单中的 OpenID 格式不正确")
        return self


class QQBotSpec(_Strict):
    core_files_dir: Path = Path("data/files")
    intents: int = Field(default=QQBOT_DEFAULT_INTENTS, ge=0)
    inline_upload_max_bytes: int = Field(default=QQBOT_INLINE_MAX_BYTES, gt=0)
    max_upload_bytes: int = Field(default=QQBOT_UPLOAD_MAX_BYTES, gt=0, le=QQBOT_UPLOAD_MAX_BYTES)
    passive_reply_ttl_s: float = Field(default=3600.0, gt=0, allow_inf_nan=False)
    group_passive_reply_ttl_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    direct_passive_reply_ttl_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_passive_replies: int = Field(default=5, ge=1, le=5)
    group_name_ttl_s: float = Field(default=3600, gt=0, allow_inf_nan=False)
    push_interval_s: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    push_batch_size: int = Field(default=100, ge=1, le=500)
    channels: list[QQBotBindingSpec] = Field(default_factory=lambda: [QQBotBindingSpec()], min_length=1, max_length=1)

    @field_validator("inline_upload_max_bytes")
    @classmethod
    def clamp_inline_limit(cls, value):
        return min(value, QQBOT_INLINE_MAX_BYTES)

    @model_validator(mode="after")
    def check_upload_limits(self):
        if self.inline_upload_max_bytes > self.max_upload_bytes:
            raise ValueError("QQ 内联上传上限不能超过文件大小上限")
        return self


class WechatBindingSpec(_Strict):
    channel_id: str
    account: str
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
    send_token_file: str | None = None
    send_allowlist: list[str] = Field(default_factory=list)
    send_poll_interval_s: float = Field(default=0.15, gt=0)
    send_poll_timeout_s: float = Field(default=15.0, gt=0)
    multi_bubble_delay_s: float = Field(default=0.35, ge=0, le=5.0)

    @model_validator(mode="after")
    def validate_send_settings(self):
        if not self.allow_send:
            return self
        if not self.send_token_file or not self.send_token_file.strip():
            raise ValueError("开启 allow_send 必须配置独立的 send_token_file")
        cleaned = [item.strip() for item in self.send_allowlist if isinstance(item, str)]
        if any(not item for item in cleaned) or len(cleaned) != len(self.send_allowlist):
            raise ValueError("send_allowlist 不能包含空白或非字符串项")
        if not self.send_allow_all and not cleaned:
            raise ValueError("开启 allow_send 且未放开 send_allow_all 时，必须配置非空 send_allowlist")
        self.send_token_file = self.send_token_file.strip()
        self.send_allowlist = cleaned
        return self


class WechatSpec(_Strict):
    url: str | None = None
    token_file: str | None = None
    client_config: str | None = None
    send_enabled: bool | None = None
    start_from: Literal["latest", "beginning"] = "latest"
    forward_history: bool = False
    recent_catchup_s: int = Field(default=12 * 3600, ge=0, le=86400)
    poll_interval_s: float = Field(default=2.0, gt=0)
    page_limit: int = Field(default=200, ge=1, le=1000)
    push_batch_size: int = Field(default=100, ge=1, le=1000)
    health_stale_s: float = Field(default=30.0, gt=0)
    fallback_catchup_s: int = Field(default=120, ge=0, le=600)
    request_timeout_s: float = Field(default=10.0, gt=0)
    attachment_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0, le=200 * 1024 * 1024)
    attachment_pending_retry_delays_s: list[Annotated[float, Field(ge=0, le=5.0)]] = Field(
        default_factory=lambda: [0.5, 1.5, 3.0], max_length=5,
    )
    channels: list[WechatBindingSpec]

    @field_validator("attachment_pending_retry_delays_s")
    @classmethod
    def limit_attachment_retry_wait(cls, delays):
        if math.fsum(delays) > 5.0:
            raise ValueError("附件重试间隔累计不能超过 5 秒")
        return delays

    @model_validator(mode="after")
    def unique(self):
        ids = [c.channel_id for c in self.channels]
        if len(set(ids)) != len(ids):
            raise ValueError("channels.channel_id 不能重复")
        accounts = [c.account for c in self.channels]
        if len(set(accounts)) != len(accounts):
            raise ValueError("一个 Hypo-WeChat 账号只能对应一个 channel")
        if self.send_enabled and not any(c.allow_send for c in self.channels):
            raise ValueError("send_enabled 需要至少一个显式启用 allow_send 的助手渠道")
        for binding in self.channels:
            seen = set(binding.exclude_places)
            for primary, groups in binding.suppress_places_when_channel_healthy.items():
                if primary == binding.channel_id or primary not in ids or not groups:
                    raise ValueError("动态共群抑制需要指定同一适配器中的助手渠道和共群")
                if any(not group.endswith("@chatroom") or group in seen for group in groups):
                    raise ValueError("动态共群必须是未重复且未被静态排除的微信群")
                seen.update(groups)
        return self


class QQBindingSpec(_Strict):
    channel_id: str
    account: str
    owner_accounts: list[str] = Field(default_factory=list)
    owner_names: list[str] = Field(default_factory=list)
    assistant_accounts: list[str] = Field(default_factory=list)
    assistant_names: list[str] = Field(default_factory=list)
    include_places: list[str] = Field(default_factory=list)
    exclude_places: list[str] = Field(default_factory=list)
    allow_send: bool = False
    send_allow_all: bool = False
    send_allowlist: list[str] = Field(default_factory=list)
    send_token_file: str | None = None
    allow_send_files: bool = False
    suppress_places_when_channel_healthy: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_send(self):
        if self.channel_id == "qq_owner" or self.account == "qq-local":
            self.check_role("owner")
        if self.allow_send:
            if not (self.send_token_file or "").strip():
                raise ValueError("allow_send 需要独立的 send_token_file")
            if not self.send_allow_all and not any(item.strip() for item in self.send_allowlist):
                raise ValueError("allow_send 需要 send_allowlist 或 send_allow_all")
        return self

    def check_role(self, role):
        if role != "assistant" and (self.allow_send or self.send_token_file is not None):
            raise ValueError("QQ owner 永久只读，不能配置 allow_send 或 send_token_file")
        if role != "owner" and self.suppress_places_when_channel_healthy:
            raise ValueError("仅 owner 可配置共群兜底")


class QQSpec(_Strict):
    url: str | None = None
    token_file: str | None = None
    client_config: str | None = None
    send_enabled: bool = False
    fallback_catchup_s: float = Field(default=120.0, ge=0)
    start_from: Literal["latest", "beginning"] = "latest"
    forward_history: bool = False
    recent_catchup_s: int = Field(default=1800, ge=0, le=86400)
    poll_interval_s: float = Field(default=2.0, gt=0)
    page_limit: int = Field(default=200, ge=1, le=1000)
    push_batch_size: int = Field(default=100, ge=1, le=1000)
    health_stale_s: float = Field(default=30.0, gt=0)
    request_timeout_s: float = Field(default=10.0, gt=0)
    attachment_max_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    attachment_pending_retry_delays_s: tuple[float, ...] = Field(
        default=(3.0, 8.0, 15.0, 30.0, 60.0, 120.0),
    )
    attachment_pending_batch_limit: int = Field(default=3, ge=1, le=50)
    channels: list[QQBindingSpec]

    @field_validator("attachment_pending_retry_delays_s")
    @classmethod
    def valid_retry_delays(cls, value):
        if any(not math.isfinite(delay) or delay < 0 for delay in value):
            raise ValueError("attachment_pending_retry_delays_s 中的延迟必须为非负有限数字")
        return value

    @field_validator("url")
    @classmethod
    def loopback_url(cls, value):
        if value is not None:
            _validate_loopback_url(value)
        return value

    @model_validator(mode="after")
    def unique(self):
        if self.send_enabled and not any(c.allow_send for c in self.channels):
            raise ValueError("send_enabled 需要至少一个显式启用 allow_send 的助手渠道")
        ids = [c.channel_id for c in self.channels]
        if len(set(ids)) != len(ids):
            raise ValueError("channels.channel_id 不能重复")
        accounts = [c.account for c in self.channels]
        if len(set(accounts)) != len(accounts):
            raise ValueError("一个 Hypo-QQ 账号只能对应一个 channel")
        return self


def _client_toml(config, env_key: str, default_path: str, env) -> dict:
    path = Path(os.path.expanduser(config.client_config or env.get(env_key) or default_path))
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text())


def resolve_adapter_url(name: str, config, env=None) -> str:
    env = os.environ if env is None else env
    if name == "wechat":
        url = (
            config.url or env.get("HYPO_WECHAT_URL")
            or _client_toml(config, "HYPO_WECHAT_CLIENT_CONFIG", DEFAULT_WECHAT_CLIENT_CONFIG, env).get("url")
            or DEFAULT_WECHAT_URL
        )
        return url.rstrip("/")
    url = (
        config.url or env.get("HYPO_QQ_URL")
        or _client_toml(config, "HYPO_QQ_CLIENT_CONFIG", DEFAULT_QQ_CLIENT_CONFIG, env).get("url")
        or DEFAULT_QQ_URL
    )
    _validate_loopback_url(url)
    return url.rstrip("/")


def resolve_adapter_token(name: str, config, env=None) -> str | None:
    env = os.environ if env is None else env
    prefix = "HYPO_WECHAT" if name == "wechat" else "HYPO_QQ"
    default_cfg = DEFAULT_WECHAT_CLIENT_CONFIG if name == "wechat" else DEFAULT_QQ_CLIENT_CONFIG

    def read(path):
        try:
            return Path(os.path.expanduser(path)).read_text().strip() or None
        except OSError:
            return None

    for candidate in (config.token_file, env.get(f"{prefix}_TOKEN_FILE")):
        if candidate and (token := read(candidate)):
            return token
    if env.get(f"{prefix}_TOKEN", "").strip():
        return env[f"{prefix}_TOKEN"].strip()
    configured = _client_toml(config, f"{prefix}_CLIENT_CONFIG", default_cfg, env).get("token_file")
    return read(configured) if configured else None
