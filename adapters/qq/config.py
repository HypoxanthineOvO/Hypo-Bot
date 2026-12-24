"""QQ 适配器自己的配置。令牌只引用，不写进配置。

Hypo-QQ 的地址和令牌沿用它自己的客户端约定，优先级是：
本配置里显式给出的 url / token_file，环境变量 HYPO_QQ_URL、
HYPO_QQ_TOKEN_FILE、HYPO_QQ_TOKEN，最后是客户端配置文件
（HYPO_QQ_CLIENT_CONFIG，默认 ~/.config/hypo-qq/client.toml）里的 url、token_file。
"""
import math
import os
import tomllib
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_URL = "http://127.0.0.1:6280"
DEFAULT_CLIENT_CONFIG = "~/.config/hypo-qq/client.toml"


def validate_loopback_url(value: str | httpx.URL) -> None:
    # 用与请求相同的解析器校验主机，不解析任意 DNS 名称。
    try:
        url = httpx.URL(value)
        host = url.host
        if url.scheme in {"http", "https"} and (
            host == "localhost" or ("%" not in host and ip_address(host).is_loopback)
        ):
            return
    except (httpx.InvalidURL, TypeError, ValueError):
        pass
    raise ValueError("Hypo-QQ URL 必须使用 HTTP(S) 回环地址（127.0.0.0/8、[::1] 或 localhost）")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QQChannelBinding(Strict):
    channel_id: str
    account: str = Field(description="Hypo-QQ 的账号 id，如 qq-local、qq")
    owner_accounts: list[str] = Field(default_factory=list,
        description="本人在这个号上看到的 账号 id；seen_from=owner 时自动包含 self_account")
    owner_names: list[str] = Field(default_factory=list, description="正文里出现即算提到本人的称呼")
    assistant_accounts: list[str] = Field(default_factory=list,
        description="助手的 账号 id；seen_from=assistant 时自动包含 self_account")
    assistant_names: list[str] = Field(default_factory=list, description="正文里出现即算提到助手的称呼")
    include_places: list[str] = Field(default_factory=list, description="只收这些会话 id；空表示全部")
    exclude_places: list[str] = Field(default_factory=list, description="不收这些会话 id")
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


ChannelBinding = QQChannelBinding


class QQConfig(Strict):
    url: str | None = None
    token_file: str | None = Field(default=None, description="令牌文件路径；令牌本身不写在这里")
    client_config: str | None = None
    send_enabled: bool = False
    fallback_catchup_s: float = Field(default=120.0, ge=0)
    start_from: Literal["latest", "beginning"] = "latest"
    forward_history: bool = Field(default=False,
        description="是否也转发历史事件；默认转发 live 和符合补收窗口的 catchup")
    recent_catchup_s: int = Field(default=1800, ge=0, le=86400,
        description="补收事件允许的最大延迟秒数，0 表示关闭")
    poll_interval_s: float = Field(default=2.0, gt=0)
    page_limit: int = Field(default=200, ge=1, le=1000)
    push_batch_size: int = Field(default=100, ge=1, le=1000, description="每次送核心最多几条事件")
    health_stale_s: float = Field(default=30.0, gt=0)
    request_timeout_s: float = Field(default=10.0, gt=0)
    attachment_max_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    attachment_pending_retry_delays_s: tuple[float, ...] = Field(
        default=(3.0, 8.0, 15.0, 30.0, 60.0, 120.0),
        description="待就绪附件的退避补扫延迟秒数列表，按顺序最多重试 len(list) 次；空列表表示关闭",
    )
    attachment_pending_batch_limit: int = Field(
        default=3, ge=1, le=50,
        description="每次轮询最多补扫几条到期的待就绪附件消息",
    )
    channels: list[ChannelBinding]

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
            validate_loopback_url(value)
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


def load_config(path) -> QQConfig:
    return QQConfig.model_validate(yaml.safe_load(Path(path).read_text()))


def _client_toml(config: QQConfig, env) -> dict:
    path = Path(os.path.expanduser(config.client_config or env.get("HYPO_QQ_CLIENT_CONFIG")
                                   or DEFAULT_CLIENT_CONFIG))
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text())


def resolve_url(config: QQConfig, env=None) -> str:
    env = os.environ if env is None else env
    url = config.url or env.get("HYPO_QQ_URL") or _client_toml(config, env).get("url") or DEFAULT_URL
    validate_loopback_url(url)
    return url.rstrip("/")


def resolve_token(config: QQConfig, env=None) -> str | None:
    """按 Hypo-QQ 原有方式取令牌；只在内存里使用，不记日志。"""
    env = os.environ if env is None else env

    def read(path):
        try:
            return Path(os.path.expanduser(path)).read_text().strip() or None
        except OSError:
            return None

    # 与 Hypo-QQ 客户端相同：显式文件 > HYPO_QQ_TOKEN_FILE > HYPO_QQ_TOKEN > 客户端配置的文件。
    for candidate in (config.token_file, env.get("HYPO_QQ_TOKEN_FILE")):
        if candidate and (token := read(candidate)):
            return token
    if env.get("HYPO_QQ_TOKEN", "").strip():
        return env["HYPO_QQ_TOKEN"].strip()
    configured = _client_toml(config, env).get("token_file")
    return read(configured) if configured else None
