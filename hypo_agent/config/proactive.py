from functools import cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from croniter import croniter
from pydantic import ConfigDict, Field, field_validator, model_validator
import yaml
from hypo_agent.schema import Model

DEFAULT_WORKS_ORIGIN = "http://127.0.0.1:4173"
DEFAULT_WORKS_SOURCE = "AI 写入 · Hypo-Agent"
DEFAULT_SMARTHOME_ENDPOINT = "http://127.0.0.1:18440"
DEFAULT_CORE_DB_PATH = Path("data/core.db")
DEFAULT_PROACTIVE_STATE_DB_PATH = "~/.local/share/hypo-agent/proactive_state.db"


class ClassmateProjectAuditRule(Model):
    person_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    linux_user: str = Field(default="", max_length=64)
    project_roots: list[str] = Field(default_factory=list, strict=True)
    machines: list[str] = Field(default_factory=list, strict=True)
    allow_reactive: bool = True
    allow_idle_scan: bool = True


class ProactiveModel(Model):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


def is_claude_model(model: str) -> bool:
    return "claude" in model.casefold()


class LlmProviderConfig(ProactiveModel):
    kind: Literal["openai_compat", "zcode_cli", "agy_acp", "opencode_cli"]
    base_url: str | None = None
    api_key_env: str | None = None
    api_key_file: str | None = None
    binary: str | None = None
    provider_config_file: str | None = None
    extra_env: dict[str, str] = Field(default_factory=dict)
    proxy_url: str | None = None
    timeout_s: float = Field(default=60.0, gt=0)
    strip_think_tags: bool = True


class PulseConfig(ProactiveModel):
    enabled: bool = False
    cron: str = "*/30 8-23,0-2 * * *"
    checkpoint_cron: str = ""
    recap_cron: str = "0 23 * * *"
    model: str = ""
    checkpoint_model: str = ""
    recap_model: str = ""
    lookback_minutes: int = Field(default=35, gt=0)
    checkpoint_lookback_minutes: int = Field(default=300, gt=0)
    recap_mode: Literal["pulse", "director_agent"] = "pulse"
    recap_target_node: str = ""
    recap_prompt: str = ""
    skip_when_idle: bool = True
    direct_write_enabled: bool = True
    works_origin: str = DEFAULT_WORKS_ORIGIN
    works_source_label: str = Field(default=DEFAULT_WORKS_SOURCE, min_length=1, max_length=100)
    works_timeout_s: float = Field(default=5.0, gt=0, le=60)
    works_undo_db_path: str | None = None
    works_undo_hours: int = Field(default=24, ge=1)
    include_devices: bool = False
    receipt_topic: str = "schedule"
    ask_owner_channel: str = ""
    ask_owner_place: str = ""
    ask_dedup_hours: int = Field(default=24, ge=1)
    coding_nudge_mode: Literal["immediate", "checkpoint_digest", "off"] = "immediate"
    coding_active_suppress_minutes: int = Field(default=60, ge=0, le=720)
    coding_stale_min_minutes: int = Field(default=120, ge=0, le=1440)
    coding_exclude_providers: list[str] = Field(default_factory=list)
    core_db_path: str | None = None
    state_db_path: str = "~/.local/share/hypo-agent/proactive_state.db"

    @field_validator("cron", "recap_cron")
    @classmethod
    def valid_cron(cls, value):
        if not croniter.is_valid(value):
            raise ValueError("cron 格式不正确")
        return value

    @field_validator("checkpoint_cron")
    @classmethod
    def valid_optional_cron(cls, value):
        if value and not croniter.is_valid(value):
            raise ValueError("cron 格式不正确")
        return value


class XRadarGroupRoute(ProactiveModel):
    target: str
    enabled: bool = True
    topics: list[str] = Field(default_factory=list)
    min_score: float = Field(default=0.7, ge=0.0, le=1.0)
    max_items_per_run: int | None = Field(default=None, ge=1, le=100)
    daily_cap: int | None = Field(default=None, ge=1, le=500)
    include_screenshots: bool = True
    include_url: bool = True
    require_group_copy: bool = False
    tone_hint: str = Field(default="", max_length=500)
    dedup_lookback_hours: float | None = Field(default=None, gt=0, le=2160)
    chat_place_keys: list[str] = Field(default_factory=list)


class AgentReachSource(ProactiveModel):
    channel: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    action: Literal["search", "hot"] = "search"
    query: str = ""
    limit: int = Field(default=10, ge=1, le=50)
    name: str = ""
    topics: list[str] = Field(default_factory=list)
    target_routes: list[str] = Field(default_factory=list)
    max_age_hours: float | None = Field(default=None, gt=0, le=2160)

    @model_validator(mode="after")
    def check_query(self):
        if self.action == "search" and (not self.query.strip() or self.query.strip().startswith("-")):
            raise ValueError("agent-reach search requires a non-option query")
        return self


class RssFeedConfig(ProactiveModel):
    target_routes: list[str] = Field(default_factory=list)
    url: str
    name: str = ""
    topics: list[str] = Field(default_factory=list)
    max_items: int = Field(default=15, ge=1, le=50)
    max_age_hours: float | None = Field(default=None, gt=0, le=2160)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        value = value.strip()
        try:
            parsed = urlsplit(value)
            port = parsed.port
            valid = (parsed.scheme in ("http", "https") and parsed.hostname
                     and parsed.username is None and (port is None or port > 0)
                     and not any(char.isspace() or ord(char) < 32 for char in value))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("RSS feed URL must be an HTTP(S) URL without user information")
        return value


class MPAccountConfig(ProactiveModel):
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)


class MPRadarConfig(ProactiveModel):
    enabled: bool = False
    cron: str = "*/30 * * * *"
    accounts: dict[str, MPAccountConfig] = Field(default_factory=dict)
    max_age_hours: int = Field(default=24, gt=0)
    overlap_minutes: int = Field(default=60, ge=0)
    include: list[str] = Field(default_factory=lambda: ["AI", "大模型", "智能体", "Agent", "开源", "推理", "芯片"])
    exclude: list[str] = Field(default_factory=lambda: ["抽奖", "课程促销"])
    max_per_run: int = Field(default=3, gt=0)
    fetch_body: bool = False
    max_body_per_run: int = Field(default=1, ge=0)
    tg_topic: str = Field(default="content", min_length=1)
    owner_only: bool = True
    feed_into_group_radar: bool = False
    state_db_path: str = DEFAULT_PROACTIVE_STATE_DB_PATH

    @field_validator("cron")
    @classmethod
    def valid_cron(cls, value):
        return PulseConfig.valid_cron(value)


class XRadarConfig(ProactiveModel):
    enabled: bool = False
    cron: str = "15 9-23 * * *"
    model: str = ""
    fallback_model: str | None = None
    share_model: str = ""
    cdp_url: str = "http://127.0.0.1:9225"
    cdp_timeout_s: float = Field(default=20.0, gt=0, le=120)
    target_urls: list[str] = Field(default_factory=list)
    agent_reach_sources: list[AgentReachSource] = Field(default_factory=list)
    agent_reach_bin: str = "agent-reach"
    rss_feeds: list[RssFeedConfig] = Field(default_factory=list)
    feed_timeout_s: float = Field(default=15.0, gt=0, le=60)
    feed_proxy_url: str | None = Field(default=None, repr=False)
    alert_topic: str = "ops"
    scroll_steps: int = Field(default=3, ge=0, le=10)
    max_posts_per_run: int = Field(default=30, ge=1)
    max_highlights: int = Field(default=5, ge=1)
    min_score: float = Field(default=0.7, ge=0, le=1)
    filter_guidance: str = ""
    capture_screenshots: bool = False
    screenshot_dir: str = "~/.local/share/hypo-agent/x_radar_screenshots"
    materials_jsonl_path: str | None = None
    tg_topic: str = "content"
    wechat_targets: list[str] = Field(default_factory=list)
    group_routes: list[XRadarGroupRoute] = Field(default_factory=list)
    core_db_path: Path | None = Field(default=None, strict=False)
    notify_owner_dm: bool = False
    state_db_path: str = "~/.local/share/hypo-agent/proactive_state.db"
    drip_delivery: bool = False
    drip_min_delay_minutes: int = Field(default=3, ge=0, le=240)
    drip_max_delay_minutes: int = Field(default=20, ge=0, le=480)
    drip_min_gap_minutes: int = Field(default=35, ge=1, le=720)
    drip_max_gap_minutes: int = Field(default=90, ge=1, le=1440)
    drip_quiet_start_hour: int | None = Field(default=23, ge=0, le=23)
    drip_quiet_end_hour: int | None = Field(default=9, ge=0, le=23)
    drip_expire_hours: float = Field(default=24.0, gt=0, le=72.0)
    drip_max_pending_per_group: int = Field(default=3, ge=1, le=30)
    decisions_prefilter: bool = False
    decisions_endpoint: str = "https://api.openai.com/v1/decisions"
    decisions_model: str = "gpt-6-luna"
    decisions_api_key_env: str = "OPENAI_API_KEY"
    decisions_timeout_s: float = Field(default=12.0, gt=0, le=60)
    decisions_keep_threshold: float = Field(default=0.45, ge=0, le=1)
    decisions_max_per_bucket: int = Field(default=8, ge=1, le=50)
    max_post_age_hours: float | None = Field(default=None, gt=0, le=2160)
    dedup_lookback_hours: float = Field(default=120.0, gt=0, le=2160)
    group_chat_lookback_hours: float = Field(default=48.0, ge=0, le=168)

    @field_validator("cron")
    @classmethod
    def valid_cron(cls, value):
        return PulseConfig.valid_cron(value)

    @model_validator(mode="after")
    def valid_drip_bounds(self):
        if self.drip_max_delay_minutes < self.drip_min_delay_minutes:
            raise ValueError("drip_max_delay_minutes 必须大于等于 drip_min_delay_minutes")
        if self.drip_max_gap_minutes < self.drip_min_gap_minutes:
            raise ValueError("drip_max_gap_minutes 必须大于等于 drip_min_gap_minutes")
        return self


DEFAULT_FAMILY_CORE_DB_PATH = Path("data/core.db")


class FamilyCareConfig(ProactiveModel):
    enabled: bool = False
    cron: str = "30 12,19 * * *"
    model: str = ""
    target_place: str = ""
    owner_place_key: str = ""
    city: str = ""
    member_cities: dict[str, str] = Field(default_factory=dict)
    member_names: dict[str, str] = Field(default_factory=dict)  # account or person ID -> family name
    weather_url: str = ""
    weather_command: str = ""  # e.g. hypo-map (weather CITY --all)
    owner_mention_name: str = ""
    lookback_hours: int = Field(default=36, ge=1, le=168)
    daily_cap: int = Field(default=2, ge=1, le=10)
    min_interval_hours: float = Field(default=6.0, ge=0.5, le=72.0)
    core_db_path: Path = Field(default=DEFAULT_FAMILY_CORE_DB_PATH, strict=False)
    works_origin: str = DEFAULT_WORKS_ORIGIN
    state_db_path: Path = Field(default=Path("~/.local/share/hypo-agent/proactive_state.db"), strict=False)

    @field_validator("cron")
    @classmethod
    def valid_cron(cls, value):
        return PulseConfig.valid_cron(value)


class IdleTaskSpec(ProactiveModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: Literal["research", "deep_dive", "repo_cleanup", "prototype"]
    approval: Literal["auto", "propose"] = "auto"
    prompt: str = Field(min_length=1)
    preferred_providers: list[str] = Field(default_factory=list)
    required_pools: list[str] = Field(default_factory=list)
    pool_strategy: Literal["any", "all"] = "any"
    cooldown_hours: int = Field(default=72, ge=1)
    enabled: bool = True
    repo_path: str | None = None
    branch_base: str | None = None
    execution_mode: Literal["readonly", "branch_worker", "classmate_audit"] | None = None


class IdlePoolPolicy(ProactiveModel):
    provider: str = ""
    window_key: str | None = None
    model_spec: str = ""
    any_time_min_remaining: float | None = Field(default=None, ge=0, le=100)
    near_reset_hours: float | None = Field(default=None, gt=0)
    near_reset_min_remaining: float | None = Field(default=None, ge=0, le=100)
    partner_min_remaining: float = Field(default=20.0, ge=0, le=100)
    use_when_reset_credits: bool = False
    propose_only: bool = False
    priority_boost: float = 0.0
    suitable_for: list[str] = Field(default_factory=list)
    enabled: bool = True
    tier: Literal["primary", "secondary"] = "secondary"
    use_pace_surplus: bool = False
    window_days: float = Field(default=7.0, gt=0)
    min_reserve_percent: float = Field(default=5.0, ge=0, le=100)
    burst_buffer_percent: float = Field(default=15.0, ge=0, le=100)
    short_window_key: str | None = None
    short_window_min_remaining: float = Field(default=85.0, ge=0, le=100)
    mid_cycle_ask_min_slack: float | None = Field(default=None, ge=0, le=100)
    shared_with: list[str] = Field(default_factory=list)
    yield_when_owner_coding: bool = True


class IdleDynamicProposeConfig(ProactiveModel):
    enabled: bool = False
    matcher_model: str = ""
    max_suggestions: int = Field(default=2, ge=1, le=5)
    dedup_hours: int = Field(default=12, ge=1)
    max_backlog_items: int = Field(default=30, ge=1, le=100)


class IdleActiveAuditConfig(ProactiveModel):
    enabled: bool = False
    model: str = ""
    pool_id: str | None = None
    scan_roots: list[str] = Field(default_factory=list)
    explicit_repos: list[str] = Field(default_factory=list)
    max_repos_per_run: int = Field(default=1, ge=1, le=5)
    cooldown_hours: int = Field(default=72, ge=1)
    write_board_md: bool = True
    auto_enqueue_readonly_tasks: bool = False
    max_findings_per_repo: int = Field(default=5, ge=1, le=10)


@cache
def _legacy_idle_defaults():
    return yaml.safe_load(Path(__file__).with_name("default_idle_exclusions.yaml").read_text(encoding="utf-8"))


class IdleSchedulerConfig(ProactiveModel):
    enabled: bool = False
    director_owned: bool = False
    director_cooldown_minutes: int = Field(default=120, ge=0)
    cron: str = "20 */2 * * *"
    works_origin: str = DEFAULT_WORKS_ORIGIN
    works_timeout_s: float = Field(default=5.0, gt=0, le=60)
    yield_when_owner_coding: bool = True
    owner_coding_window_minutes: int = Field(default=120, ge=1)
    excluded_providers: list[str] = Field(default_factory=list)
    legacy_excluded_models: list[str] = Field(default_factory=list)
    provider_model_map: dict[str, str] = Field(default_factory=dict)
    boost_providers: list[str] = Field(default_factory=list)
    min_remaining_percent: float = Field(default=65.0, ge=0, le=100)
    urgent_reset_hours: float = Field(default=24.0, gt=0)
    max_tasks_per_run: int = Field(default=1, ge=1, le=5)
    report_topic: str = "content"
    propose_channel: str = ""
    propose_place: str = ""
    propose_quiet_start_hour: int | None = Field(default=None, ge=0, le=23)
    propose_quiet_end_hour: int | None = Field(default=None, ge=0, le=23)
    prototype_auto_branch: bool = False
    prototype_timeout_s: int | None = Field(default=None, ge=60)
    prototype_branch_prefix: str = Field(default="idle", pattern=r"^[A-Za-z0-9._/-]+$")
    prototype_worktree_root: str = "~/.local/share/hypo-agent/idle-worktrees"
    prototype_codex_binary: str = "codex"
    active_audit: IdleActiveAuditConfig = Field(default_factory=IdleActiveAuditConfig)
    state_db_path: str = "~/.local/share/hypo-agent/proactive_state.db"
    core_db_path: str | None = None
    context_lookback_hours: float = Field(default=48.0, gt=0, le=168)
    schedule_lookahead_hours: float = Field(default=72.0, gt=0, le=336)
    tasks_file: str | None = None
    tasks: list[IdleTaskSpec] = Field(default_factory=list)
    pool_policies: dict[str, IdlePoolPolicy] = Field(default_factory=dict)
    dynamic_propose: IdleDynamicProposeConfig = Field(default_factory=IdleDynamicProposeConfig)

    @model_validator(mode="before")
    @classmethod
    def legacy_defaults(cls, data):
        if isinstance(data, dict) and not data.get("pool_policies"):
            return {**_legacy_idle_defaults(), **data}
        return data

    @field_validator("cron")
    @classmethod
    def valid_cron(cls, value):
        return PulseConfig.valid_cron(value)


class ProactiveConfig(ProactiveModel):
    llm_providers: dict[str, LlmProviderConfig] = Field(default_factory=dict)
    pulse: PulseConfig = Field(default_factory=PulseConfig)
    mp_radar: MPRadarConfig = Field(default_factory=MPRadarConfig)
    x_radar: XRadarConfig = Field(default_factory=XRadarConfig)
    family_care: FamilyCareConfig = Field(default_factory=FamilyCareConfig)
    idle_scheduler: IdleSchedulerConfig = Field(default_factory=IdleSchedulerConfig)
