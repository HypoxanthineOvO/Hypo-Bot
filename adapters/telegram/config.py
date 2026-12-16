"""Telegram 适配器配置，Bot API 令牌只从独立 env 文件读取。"""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import Field, StrictInt, ValidationError, model_validator

from hypo_agent.schema import AgentError, Model


class TelegramAgendaConfig(Model):
    enabled: bool = False
    topic: str = Field(default="schedule", min_length=1)
    owner_user_id: StrictInt | None = Field(default=None, gt=0)
    works_url: str = "http://127.0.0.1:4173"
    rich_messages: bool = True
    sync_interval_s: float = Field(default=6.0, gt=0)
    daily_hour: int = Field(default=9, ge=0, le=23)
    daily_catchup_minutes: int = Field(default=45, ge=0, le=59)
    reminder_lead_minutes: int = Field(default=30, ge=0)
    reminder_catchup_s: int = Field(default=1800, ge=0)
    core_archive_enabled: bool = True


class TelegramWorksUndoConfig(Model):
    owner_user_id: StrictInt | None = Field(default=None, gt=0)
    unix_socket: str = Field(min_length=1)


class TelegramIssuesBoardConfig(Model):
    enabled: bool = True
    topic: str = Field(default="issues", min_length=1)
    sync_interval_s: float = Field(default=6.0, gt=0)


class TelegramChannelBinding(Model):
    channel_id: str = "tg"
    token_env_file: str = Field(min_length=1)
    proxy_url: str | None = None
    allowed_chat_ids: list[StrictInt] = Field(min_length=1)
    topics_file: str | None = None
    silent_topics: list[str] = Field(default_factory=list)
    allow_send: bool = True
    agenda: TelegramAgendaConfig | None = None
    issues_board: TelegramIssuesBoardConfig | None = None
    works_undo: TelegramWorksUndoConfig | None = None


class TelegramAdapterConfig(Model):
    poll_timeout_s: int = Field(default=20, ge=0, le=50)
    poll_interval_s: float = Field(default=1.0, gt=0)
    push_batch_size: int = Field(default=100, ge=1, le=500)
    health_stale_s: float = Field(default=90.0, gt=0)
    core_files_dir: str | None = None
    channels: list[TelegramChannelBinding]

    @model_validator(mode="after")
    def unique_channels(self):
        if len({binding.channel_id for binding in self.channels}) != len(self.channels):
            raise ValueError("Telegram 渠道编号不能重复")
        return self


def load_config(path) -> TelegramAdapterConfig:
    try:
        return TelegramAdapterConfig.model_validate(yaml.safe_load(Path(path).expanduser().read_text()))
    except (ValidationError, yaml.YAMLError, UnicodeError):
        raise ValueError("Telegram 适配器配置无效，请检查配置字段与类型") from None


def load_env_file(path) -> dict[str, str]:
    values = {}
    for line in Path(path).expanduser().read_text().splitlines():
        line = line.strip().removeprefix("export ").strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
            continue
        if value.startswith(("'", '"')):
            end = value.find(value[0], 1)
            if end != -1:
                values[key] = value[1:end]
        else:
            values[key] = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
    return values


@dataclass(frozen=True)
class TopicDirectory:
    chat_id: int | None = None
    by_thread: dict[int, tuple[str, str]] = field(default_factory=dict)

    @classmethod
    def load(cls, path):
        if path is None:
            return cls()
        try:
            data = json.loads(Path(path).expanduser().read_text())
            chat_id = data["chat_id"]
            if type(chat_id) is not int:
                raise ValueError
            topics = {}
            for key, topic in data["topics"].items():
                thread, name = topic["thread_id"], topic["name"]
                if type(thread) is not int or thread <= 0 or thread in topics or not isinstance(name, str):
                    raise ValueError
                topics[thread] = (key, name)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("无法读取 Telegram 话题配置") from None
        return cls(chat_id, topics)

    def names(self) -> dict[int, str]:
        return {thread: name for thread, (_, name) in self.by_thread.items()}

    def aliases(self, chat_id, thread_id) -> set[str]:
        if thread_id is None:
            return set()
        aliases = {str(thread_id)}
        if chat_id == self.chat_id:
            aliases.update(self.by_thread.get(thread_id, ()))
        return aliases

    def resolve(self, chat_id, topic) -> int:
        if re.fullmatch(r"[0-9]+", topic) and (thread := int(topic)) > 0:
            return thread
        if chat_id == self.chat_id:
            matches = [thread for thread, aliases in self.by_thread.items() if topic in aliases]
            if len(matches) == 1:
                return matches[0]
        raise AgentError("invalid_request", "Telegram 话题不存在或名称不唯一")


def allowed_chat(binding, place_id: str) -> int:
    chat, _, _ = place_id.partition(":")
    if not re.fullmatch(r"-?[0-9]+", chat):
        raise AgentError("invalid_request", "Telegram 会话编号格式不正确")
    chat_id = int(chat)
    if chat_id not in binding.allowed_chat_ids:
        raise AgentError("forbidden", "Telegram 会话不在发送白名单")
    return chat_id


def resolve_destination(binding, topics, place_id: str, topic: str | None) -> tuple[int, int | None]:
    chat_id = allowed_chat(binding, place_id)
    _, separator, thread = place_id.partition(":")
    if separator:
        if not re.fullmatch(r"[0-9]+", thread) or int(thread) <= 0:
            raise AgentError("invalid_request", "Telegram 话题编号格式不正确")
        return chat_id, int(thread)
    return chat_id, topics.resolve(chat_id, topic.strip()) if topic is not None else None
