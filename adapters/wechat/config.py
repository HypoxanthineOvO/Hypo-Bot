"""微信适配器自己的配置。令牌只引用，不写进配置。

Hypo-WeChat 的地址和令牌沿用它自己的客户端约定，优先级是：
本配置里显式给出的 url / token_file，环境变量 HYPO_WECHAT_URL、
HYPO_WECHAT_TOKEN_FILE、HYPO_WECHAT_TOKEN，最后是客户端配置文件
（HYPO_WECHAT_CLIENT_CONFIG，默认 ~/.config/hypo-wechat/client.toml）里的 url、token_file。
"""
import os
import tomllib
from math import fsum
from pathlib import Path
from typing import Annotated, Literal
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_URL = "http://127.0.0.1:6180"
DEFAULT_CLIENT_CONFIG = "~/.config/hypo-wechat/client.toml"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChannelBinding(Strict):
    channel_id: str
    account: str = Field(description="Hypo-WeChat 的账号 id，如 wechat-local、wechat")
    owner_accounts: list[str] = Field(default_factory=list,
        description="本人在这个号上看到的 wxid；seen_from=owner 时自动包含 self_account")
    owner_names: list[str] = Field(default_factory=list, description="正文里出现即算提到本人的称呼")
    assistant_accounts: list[str] = Field(default_factory=list,
        description="助手的 wxid；seen_from=assistant 时自动包含 self_account")
    assistant_names: list[str] = Field(default_factory=list, description="正文里出现即算提到助手的称呼")
    include_places: list[str] = Field(default_factory=list, description="只收这些会话 id；空表示全部")
    exclude_places: list[str] = Field(default_factory=list, description="不收这些会话 id")
    suppress_places_when_channel_healthy: dict[str, list[str]] = Field(default_factory=dict,
        description="以助手 channel_id 为键；助手在线时跳过列出的共群，离线时由本人只读渠道兜底")
    allow_send: bool = Field(default=False, description="是否允许该助手渠道发送文本；本人大号禁止开启")
    allow_send_files: bool = Field(default=False, description="是否允许该渠道发送本地图片和文件附件")
    send_allow_all: bool = Field(default=False, description="放开助手发送目标白名单限制，允许发往任意会话（仍受核心路由与本人只读保护）")
    send_token_file: str | None = Field(default=None, description="发送专用令牌文件（不得复用只读令牌）")
    send_allowlist: list[str] = Field(default_factory=list, description="允许发送的原始微信会话 id 白名单（send_allow_all=True 时可留空）")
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


class WechatConfig(Strict):
    url: str | None = None
    token_file: str | None = Field(default=None, description="令牌文件路径；令牌本身不写在这里")
    client_config: str | None = None
    send_enabled: bool | None = Field(default=None, description="旧版兼容字段；发送授权由各渠道 allow_send 决定")
    start_from: Literal["latest", "beginning"] = "latest"
    forward_history: bool = Field(default=False,
        description="是否也转发历史事件；默认转发 live 和符合补收窗口的 catchup")
    recent_catchup_s: int = Field(default=12 * 3600, ge=0, le=86400,
        description="普通补收按消息发送时间允许的最大秒数，0 表示关闭；本人号共群兜底另有窗口")
    poll_interval_s: float = Field(default=2.0, gt=0)
    page_limit: int = Field(default=200, ge=1, le=1000)
    push_batch_size: int = Field(default=100, ge=1, le=1000, description="每次送核心最多几条事件")
    health_stale_s: float = Field(default=30.0, gt=0)
    fallback_catchup_s: int = Field(default=120, ge=0, le=600)
    request_timeout_s: float = Field(default=10.0, gt=0)
    attachment_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0, le=200 * 1024 * 1024)
    attachment_pending_retry_delays_s: list[Annotated[float, Field(ge=0, le=5.0)]] = Field(
        default_factory=lambda: [0.5, 1.5, 3.0], max_length=5,
        description="附件未就绪或遇到临时错误时的重试间隔（秒），累计最多 5 秒，空列表关闭重试")
    channels: list[ChannelBinding]

    @field_validator("attachment_pending_retry_delays_s")
    @classmethod
    def limit_attachment_retry_wait(cls, delays):
        if fsum(delays) > 5.0:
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


def load_config(path) -> WechatConfig:
    return WechatConfig.model_validate(yaml.safe_load(Path(path).read_text()))


def _client_toml(config: WechatConfig, env) -> dict:
    path = Path(os.path.expanduser(config.client_config or env.get("HYPO_WECHAT_CLIENT_CONFIG")
                                   or DEFAULT_CLIENT_CONFIG))
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text())


def resolve_url(config: WechatConfig, env=None) -> str:
    env = os.environ if env is None else env
    return (config.url or env.get("HYPO_WECHAT_URL") or _client_toml(config, env).get("url")
            or DEFAULT_URL).rstrip("/")


def resolve_token(config: WechatConfig, env=None) -> str | None:
    """按 Hypo-WeChat 原有方式取令牌；只在内存里使用，不记日志。"""
    env = os.environ if env is None else env

    def read(path):
        try:
            return Path(os.path.expanduser(path)).read_text().strip() or None
        except OSError:
            return None

    # 与 Hypo-WeChat 客户端相同：显式文件 > HYPO_WECHAT_TOKEN_FILE > HYPO_WECHAT_TOKEN > 客户端配置的文件。
    for candidate in (config.token_file, env.get("HYPO_WECHAT_TOKEN_FILE")):
        if candidate and (token := read(candidate)):
            return token
    if env.get("HYPO_WECHAT_TOKEN", "").strip():
        return env["HYPO_WECHAT_TOKEN"].strip()
    configured = _client_toml(config, env).get("token_file")
    return read(configured) if configured else None


def resolve_send_token(binding: ChannelBinding) -> str | None:
    """只读取 ChannelBinding 指定的独立发送令牌文件，绝不回退到只读令牌。"""
    if not binding.send_token_file:
        return None
    try:
        return Path(os.path.expanduser(binding.send_token_file)).read_text().strip() or None
    except OSError:
        return None
