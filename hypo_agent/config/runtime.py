import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfoNotFoundError
from croniter import croniter
from pydantic import Field, field_validator, model_validator
import yaml
from hypo_agent.schema import Model, Capability
from hypo_agent.shared.text_budget import CONTEXT_CHARS, CONTEXT_ITEM_CHARS, DELIVERY_FACTS_CHARS
from hypo_agent.timezones import DEFAULT_TIMEZONE, get_timezone
from .models import (ChannelsConfig, TranscribeConfig, JudgesConfig,
                     RoutingConfig, GateConfig, NotifyConfig, FeaturesConfig)
from .proactive import ProactiveConfig


def valid_timezone(value: str) -> str:
    try:
        get_timezone(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("时区必须是有效的 IANA 时区") from exc
    return value


class Schedule(Model):
    id: str
    cron: str
    tz: str | None = None
    to: str
    payload: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_cron(self):
        if not croniter.is_valid(self.cron):
            raise ValueError("cron 格式不正确")
        if self.tz is not None:
            valid_timezone(self.tz)
        return self


class ScheduleConfig(Model):
    items: list[Schedule] = Field(default_factory=list)


class CapabilitiesConfig(Model):
    capabilities: list[Capability]


class ModelProfile(Model):
    driver: Literal["pi_worker", "codex", "agy_acp", "acp", "zcode", "shell_readonly"]
    model: str
    reasoning_effort: Literal["low", "medium", "high", "xhigh"] | None = None
    service_tier: Literal["default", "fast", "priority"] | None = None
    role: str = ""
    binary: str | None = None
    args: list[str] = Field(default_factory=list)
    strip_ssh_env: bool = False
    provider_config_file: str | None = None
    extra_env: dict[str, str] = Field(default_factory=dict)


class WorkerBudget(Model):
    max_steps: int | None = Field(default=None, ge=1, le=10000)
    timeout_s: int | None = Field(default=None, ge=10)
    max_concurrent: int = Field(default=2, ge=1, le=20)
    cooldown_s: int = Field(default=60, ge=0)


class Machine(Model):
    machine: str
    acp_endpoint: str = ""
    abilities: list[str] = Field(default_factory=list)
    scope: Literal["public_service", "personal_only"] = "public_service"
    transport: Literal["local", "ssh"] = "local"
    ssh_host: str | None = None
    ssh_user: str | None = None
    workspace: str | None = None
    drivers: list[Literal["pi_worker", "codex", "agy_acp", "acp", "zcode", "shell_readonly"]] = Field(
        default_factory=lambda: ["codex", "agy_acp"]
    )


def default_model_profiles() -> dict[str, ModelProfile]:
    profiles = yaml.safe_load(Path(__file__).with_name("default_model_profiles.yaml").read_text(encoding="utf-8"))
    return {name: ModelProfile.model_validate(profile) for name, profile in profiles.items()}


class ExecutorsConfig(Model):
    machines: list[Machine] = Field(default_factory=list)
    model_profiles: dict[str, ModelProfile] = Field(default_factory=default_model_profiles)
    budget: WorkerBudget = Field(default_factory=WorkerBudget)
    redline_actions: list[Literal[
        "delete_data", "auth_secret_change", "core_code_deploy",
        "config_change", "service_restart", "data_write", "office_write", "vault_access",
    ]] = Field(
        default_factory=lambda: ["delete_data", "auth_secret_change", "core_code_deploy"]
    )
    vault_provider: Literal["none", "passbridge", "keepassxc_bridge"] = "none"

    @field_validator("vault_provider")
    @classmethod
    def normalize_vault_provider(cls, value: str) -> str:
        return "passbridge" if value == "keepassxc_bridge" else value


class PiCompatProvider(Model):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    api: Literal["openai-completions", "openai-responses"] = "openai-completions"
    base_url: str
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    api_key_file: str | None = None
    models: list[str] = Field(min_length=1)
    reasoning: bool = False
    context_window: int = Field(default=128_000, gt=0)
    max_tokens: int = Field(default=16_384, gt=0)
    direct: bool = False

    @field_validator("base_url")
    @classmethod
    def valid_base_url(cls, value: str) -> str:
        raw = value.strip()
        try:
            parsed = urlsplit(raw)
            valid = (
                parsed.scheme in ("http", "https")
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("pi_compat_providers.base_url 必须为合法 HTTP(S) URL")
        return raw.rstrip("/")

    @model_validator(mode="after")
    def valid_provider(self):
        if self.name in {"openai-compatible", "anthropic-compatible", "agy-acp", "google-ai-ultra"}:
            raise ValueError("pi_compat_providers.name 不能与内置 provider 冲突")
        if not self.api_key_env and not self.api_key_file:
            raise ValueError("pi_compat_providers 必须配置 api_key_env 或 api_key_file")
        if any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", m) for m in self.models):
            raise ValueError("pi_compat_providers.models 包含非法模型 ID")
        return self


class ACPProvider(Model):
    prefix: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*/?$")
    binary: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("prefix")
    @classmethod
    def canonical_prefix(cls, value: str) -> str:
        return value.removesuffix("/")

    @model_validator(mode="after")
    def valid_launch(self):
        if not self.binary.strip() or "\0" in self.binary or any("\0" in arg for arg in self.args):
            raise ValueError("ACP 启动命令格式无效")
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or "\0" in value
               for name, value in self.env.items()):
            raise ValueError("ACP 环境变量格式无效")
        return self


class LoggingConfig(Model):
    directory: str | None = None
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    max_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    backup_count: int = Field(default=5, ge=0)
    compress: bool = True


class RuntimeConfig(Model):
    backend: Literal["fake", "pi"] = "fake"
    endpoint: str | None = None
    prompts_dir: str = "prompts"
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    timezone: str = DEFAULT_TIMEZONE

    _valid_timezone = field_validator("timezone")(valid_timezone)

    models: dict[str, str] = Field(default_factory=dict)
    pi_socket: str | None = None
    pi_endpoint: str | None = None
    pi_max_steps_per_delivery: int | None = Field(default=None, ge=1, le=10000)
    pi_skills_dir: str = "~/.agents/skills"
    pi_dynamic_skills_dir: str | None = None
    pi_sessions_dir: str | None = None
    pi_auto_start: bool = False
    auth_path: str | None = None
    pi_cpa_base_url: str | None = None
    pi_cpa_key_file: str | None = None
    pi_cpa_models: list[str] = Field(default_factory=list)
    pi_claude_base_url: str | None = None
    pi_claude_key_file: str | None = None
    pi_claude_models: list[str] = Field(default_factory=list)
    pi_compat_providers: list[PiCompatProvider] = Field(default_factory=list)
    pi_fallback_model: str | None = None
    pi_fallback_models: list[str] = Field(default_factory=list)
    pi_agy_binary: str | None = None
    acp_providers: list[ACPProvider] = Field(default_factory=list)
    pi_acp_silence_s: float = Field(default=75, gt=0, le=3600)
    pi_acp_rebuild_ratio: float = Field(default=0.60, gt=0.0, le=1.0)
    pi_acp_nightly_rebuild_hour: int | None = Field(default=4, ge=0, le=23)
    pi_office_commands_file: str | None = None
    archive_search_all_words: bool = False
    notify_recovered_sends: bool = False
    context_injection_enabled: bool = True
    context_max_messages: int = Field(default=12, ge=0)
    context_delta_max_messages: int = Field(default=12, ge=0)
    context_max_chars: int = Field(default=CONTEXT_CHARS, ge=32)
    context_item_max_chars: int = Field(default=CONTEXT_ITEM_CHARS, ge=1)
    delivery_facts_max_chars: int = Field(default=DELIVERY_FACTS_CHARS, ge=256)
    context_window_hours: int = Field(default=24, ge=1)
    delivery_timeout_s: float = Field(default=60, gt=0)
    retries: int = Field(default=2, ge=0)
    retry_interval_s: float = Field(default=.5, ge=0)
    test_hooks: bool = False
    console_token: str
    host: Literal["127.0.0.1", "::1", "localhost"] = "127.0.0.1"
    port: int = Field(default=18420, ge=1, le=65535)
    fixtures_dir: str = "fixtures"
    seed_dir: str = "seed"
    modules_path: str = "architecture/modules.yaml"
    console_dist_dir: str | None = None

    @field_validator("auth_path")
    @classmethod
    def normalize_auth_path(cls, value: str | None) -> str | None:
        return (value or "").strip() or None

    @model_validator(mode="after")
    def pi_listener_is_local(self):
        if self.pi_endpoint:
            try:
                target = urlsplit(self.pi_endpoint)
                valid = (target.scheme == "http" and target.hostname == "127.0.0.1"
                         and target.port and not target.username and not target.password
                         and target.path in ("", "/") and not target.query and not target.fragment)
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("pi_endpoint 必须为 http://127.0.0.1:<port>")
        if self.backend == "pi" and self.host == "::1":
            raise ValueError("Pi 工具回调需要 Core 监听 IPv4 本机地址")
        names = [p.name for p in self.pi_compat_providers]
        if len(names) != len(set(names)):
            raise ValueError("pi_compat_providers.name 不能重复")
        prefixes = [provider.prefix for provider in self.acp_providers]
        if len(prefixes) != len(set(prefixes)) or set(prefixes).intersection(
                names + ["openai", "anthropic", "google", "gemini", "google-ai-ultra",
                         "openai-compatible", "anthropic-compatible"]):
            raise ValueError("acp_providers.prefix 重复或与标准模型提供方冲突")
        return self


class AdapterProcess(Model):
    enabled: bool = False
    port: int = Field(ge=1, le=65535)
    config_file: str | None = None
    presets_file: str | None = None


ADAPTER_PORTS = {"sim": 18421, "wechat": 18423, "qqbot": 18436, "qq": 18424}


class AdaptersConfig(Model):
    sim: AdapterProcess = Field(default_factory=lambda: AdapterProcess(port=ADAPTER_PORTS["sim"]))
    wechat: AdapterProcess = Field(default_factory=lambda: AdapterProcess(port=ADAPTER_PORTS["wechat"]))
    qqbot: AdapterProcess = Field(default_factory=lambda: AdapterProcess(port=ADAPTER_PORTS["qqbot"]))
    qq: AdapterProcess = Field(default_factory=lambda: AdapterProcess(port=ADAPTER_PORTS["qq"]))


class Snapshot(Model):
    channels: ChannelsConfig
    transcribe: TranscribeConfig
    judges: JudgesConfig
    routing: RoutingConfig
    gate: GateConfig
    notify: NotifyConfig
    schedule: ScheduleConfig
    capabilities: CapabilitiesConfig
    executors: ExecutorsConfig
    runtime: RuntimeConfig
    features: FeaturesConfig = Field(default_factory=FeaturesConfig)
    proactive: ProactiveConfig = Field(default_factory=ProactiveConfig)
    adapters: AdaptersConfig = Field(default_factory=AdaptersConfig)

    @classmethod
    def from_stored(cls, data):
        # Historical snapshots are also loaded from SQLite during startup.
        if not isinstance(data, dict):
            return cls.model_validate(data)
        data = dict(data)
        for section, retired in (
            ("gate", {"works_auto_allow", "storage_ops_delegates", "storage_ops_owner_user"}),
            ("runtime", {"dsh_launch_socket", "dsh_slots", "dsh_max_steps_per_delivery",
                         "dsh_narrow_chat_target", "dsh_resubmit_send_summary"}),
        ):
            if isinstance(data.get(section), dict):
                data[section] = {key: value for key, value in data[section].items() if key not in retired}
        if isinstance(data.get("runtime"), dict) and data["runtime"].get("backend") == "dsh":
            data["runtime"]["backend"] = "fake"
        return cls.model_validate(data)
