"""Configuration for the official QQ Bot channel."""
import os
import re
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator

from adapters.kit.profile import adapter_settings
from hypo_agent.config.loader import ConfigLoadError, load_channels
from hypo_agent.config.models import Channel, ChannelID
from hypo_agent.schema import Model

DEFAULT_INTENTS = (1 << 25) | (1 << 30) | (1 << 12) | (1 << 26)
INLINE_MAX_BYTES = 5 * 1024 * 1024
UPLOAD_MAX_BYTES = 100 * 1024 * 1024
OPENID = re.compile(r"[a-zA-Z0-9_-]+")


class QQBotBinding(Model):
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
        if not all(OPENID.fullmatch(value) for value in self.allowed_groups | self.allowed_users):
            raise ValueError("QQ 白名单中的 OpenID 格式不正确")
        return self

    def allows(self, kind: str, openid: str) -> bool:
        if kind == "group":
            return self.allow_all_groups or openid in self.allowed_groups
        return self.allow_all_users or openid in self.allowed_users


class QQBotConfig(Model):
    core_files_dir: Path = Path("data/files")
    intents: int = Field(default=DEFAULT_INTENTS, ge=0)
    inline_upload_max_bytes: int = Field(default=INLINE_MAX_BYTES, gt=0)
    max_upload_bytes: int = Field(default=UPLOAD_MAX_BYTES, gt=0, le=UPLOAD_MAX_BYTES)
    passive_reply_ttl_s: float = Field(default=3600.0, gt=0, allow_inf_nan=False)
    group_passive_reply_ttl_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    direct_passive_reply_ttl_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_passive_replies: int = Field(default=5, ge=1, le=5)
    group_name_ttl_s: float = Field(default=3600, gt=0, allow_inf_nan=False)
    push_interval_s: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    push_batch_size: int = Field(default=100, ge=1, le=500)
    channels: list[QQBotBinding] = Field(default_factory=lambda: [QQBotBinding()], min_length=1, max_length=1)

    @field_validator("inline_upload_max_bytes")
    @classmethod
    def clamp_inline_limit(cls, value):
        # Older examples explicitly configured 10 MiB.
        return min(value, INLINE_MAX_BYTES)

    @model_validator(mode="after")
    def check_upload_limits(self):
        if self.inline_upload_max_bytes > self.max_upload_bytes:
            raise ValueError("QQ 内联上传上限不能超过文件大小上限")
        return self


def load_config(path: Path, config_dir: Path) -> tuple[QQBotConfig, Channel]:
    try:
        config = adapter_settings(path, QQBotConfig, config_dir)
        channels = load_channels(config_dir).channels
    except ConfigLoadError as exc:
        raise ValueError(str(exc)) from None
    channel = next((channel for channel in channels if channel.id == config.channels[0].channel_id), None)
    if channel is None:
        raise ValueError("channels.yaml 中缺少绑定的 QQ Bot 渠道")
    if channel.enabled and (not channel.token.strip() or channel.seen_from != "assistant"):
        raise ValueError("启用 QQ Bot 渠道需要渠道令牌和 seen_from: assistant")
    return config, channel


def load_credentials(binding: QQBotBinding, config_path: Path) -> tuple[str, SecretStr]:
    keys = ("QQ_APP_ID", "QQ_CLIENT_SECRET")
    values = {key: os.environ.get(key, "").strip() for key in keys}
    if not all(values.values()) and binding.credentials_env_file is not None:
        path = config_path.parent / binding.credentials_env_file.expanduser()
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                key, separator, value = line.strip().removeprefix("export ").partition("=")
                key = key.strip()
                if not separator or key not in keys or values[key]:
                    continue
                value = re.split(r"\s+#", value.strip(), maxsplit=1)[0].rstrip()
                if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
                    value = value[1:-1]
                values[key] = value
        except (OSError, UnicodeError, ValueError):
            raise ValueError("无法读取 QQ Bot 凭据文件") from None
    if not re.fullmatch(r"[0-9]+", values["QQ_APP_ID"]) or not values["QQ_CLIENT_SECRET"]:
        raise ValueError("请配置 QQ_APP_ID 和 QQ_CLIENT_SECRET")
    return values["QQ_APP_ID"], SecretStr(values["QQ_CLIENT_SECRET"])
