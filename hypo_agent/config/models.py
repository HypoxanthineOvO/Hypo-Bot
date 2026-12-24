import re
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from pydantic import Field, field_validator, model_validator
from hypo_agent.schema import ActionId, Confidence, Model, Rhythm, StandingVaultGrant, TemporalKind


ChannelID = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]


class Channel(Model):
    id: ChannelID
    kind: Literal["simulated", "real"] = "real"
    title: str = ""
    endpoint: str
    token: str
    seen_from: Literal["owner", "assistant"]
    self_account: str
    enabled: bool = True
    paired_with: ChannelID | None = None
    assistant_aliases: list[str] = Field(default_factory=list)
    supports_stickers: bool | None = None
    platform: str | None = None
    role: Literal["observer", "actor", "hybrid"] | None = None
    adapter_kind: str | None = None


class ChannelsConfig(Model):
    channels: list[Channel]

    @model_validator(mode="after")
    def unique(self):
        if len({c.id for c in self.channels}) != len(self.channels):
            raise ValueError("channels.id 不能重复")
        self.pairings()
        return self

    def pairings(self) -> dict[str, str]:
        by_id = {channel.id: channel for channel in self.channels}
        pairs = {}
        for channel in self.channels:
            if not channel.paired_with:
                continue
            peer = by_id.get(channel.paired_with)
            if (peer is None or channel.seen_from == peer.seen_from
                    or pairs.get(channel.id, peer.id) != peer.id
                    or pairs.get(peer.id, channel.id) != channel.id):
                raise ValueError("paired_with 必须对应唯一的另一视角渠道")
            pairs[channel.id], pairs[peer.id] = peer.id, channel.id
        return pairs


class TranscribeConfig(Model):
    mode: Literal["http", "native", "disabled"] = "http"
    endpoint: str | None = None
    retries: int = Field(default=2, ge=0)


class Question(Model):
    text: str
    options: list[str]
    threshold: float = Field(default=.8, ge=0, le=1)
    option_descriptions: dict[str, str] = Field(default_factory=dict)
    positive_option: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def valid_positive_option(self):
        if self.positive_option is not None and self.positive_option not in self.options:
            raise ValueError("positive_option 必须引用题目的选项")
        return self


class JudgeRouteConfig(Model):
    name: str = ""
    implementation: Literal["decisions", "gemini_decisions", "openai_responses", "openai_chat"]
    endpoint: str
    model: str
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    api_key_file: str | None = None
    timeout_s: float = Field(default=12.0, gt=0)
    direct: bool = False
    temperature: float | None = Field(default=0.0, ge=0, le=2)
    response_format: dict | None = None

    @field_validator("endpoint")
    @classmethod
    def valid_endpoint(cls, value: str) -> str:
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
            raise ValueError("judges.fallbacks.endpoint 必须为合法 HTTP(S) URL")
        return raw.rstrip("/")

    @model_validator(mode="after")
    def valid_auth(self):
        if not self.api_key_env and not self.api_key_file:
            raise ValueError("judges.fallbacks 必须配置 api_key_env 或 api_key_file")
        if not self.model.strip():
            raise ValueError("judges.fallbacks.model 不能为空")
        return self


class JudgesConfig(Model):
    implementation: Literal["fake", "decisions", "gemini_decisions", "openai_chat", "openai_responses"] = "fake"
    endpoint: str | None = None
    model: str | None = None
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    api_key_file: str | None = None
    timeout_s: float | None = Field(default=30, gt=0)
    direct: bool = False
    temperature: float | None = Field(default=0.0, ge=0, le=2)
    response_format: dict | None = None
    fallbacks: list[JudgeRouteConfig] = Field(default_factory=list)
    categories: dict[str, str]
    questions: dict[str, Question]
    context_fields: list[Literal["place", "speaker", "mentions", "history"]] = Field(default_factory=list)
    history_limit: int = Field(default=40, ge=1)
    merge_owner_node: bool = False
    include_message_times: bool = False
    include_speaker_identity: bool = False
    owner_context: str = Field(default="", max_length=4000)
    apply_question_rules: bool = False
    action_judging: bool = False
    action_thresholds: dict[ActionId, Confidence] = Field(default_factory=dict)
    action_infers_needs_action: bool = False
    action_speaker_guards: bool = False
    include_place_metadata: bool = False
    include_attachment_metadata: bool = False
    place_roles: dict[str, str] = Field(default_factory=dict)
    owner_node_notes: dict[str, str] = Field(default_factory=dict)
    skip_folded_places: bool = True
    folded_keep_keywords: list[str] = Field(default_factory=list, max_length=20)
    fixture: str | None = "fixtures/judge.yaml"


class BackfillConfig(Model):
    """断线补收：收到比原发晚过 lag_s 的消息按原发时间间隔另切批。"""
    enabled: bool = True
    lag_s: float = Field(default=60, gt=0)
    gap_s: float = Field(default=60, gt=0)


FOLLOW_UP_MAX_S = 1800


class FollowUpTierConfig(Model):
    timeout_s: int = Field(gt=0)
    keywords: list[str] = Field(default_factory=list)
    priority: bool = False


class FollowUpConfig(Model):
    """Reply reminders use the configured tiers and optional profile keywords."""
    enabled: bool = True
    route_to_director: bool = True
    director_timeout_s: int = Field(default=180, gt=0)
    general_s: int = Field(default=900, gt=0, le=FOLLOW_UP_MAX_S)
    teacher_s: int = Field(default=600, gt=0, le=FOLLOW_UP_MAX_S)
    lenient_teacher_s: int = Field(default=1800, gt=0, le=FOLLOW_UP_MAX_S)
    stale_after_s: int = Field(default=300, ge=0)
    tiers: dict[str, FollowUpTierConfig] = Field(default_factory=dict)
    default_tier: str = "normal"

    @model_validator(mode="before")
    @classmethod
    def migrate_timeouts(cls, data):
        if (isinstance(data, dict) and "default_tier" not in data and "tiers" not in data
                and {"general_s", "teacher_s", "lenient_teacher_s"}.intersection(data)):
            return {**data, "default_tier": "general"}
        return data

    def rules(self) -> dict[str, FollowUpTierConfig]:
        return {
            "high": FollowUpTierConfig(timeout_s=600, priority=True),
            "normal": FollowUpTierConfig(timeout_s=900),
            "low": FollowUpTierConfig(timeout_s=1800),
            "general": FollowUpTierConfig(timeout_s=self.general_s),
            "teacher": FollowUpTierConfig(timeout_s=self.teacher_s, priority=True),
            "lenient_teacher": FollowUpTierConfig(timeout_s=self.lenient_teacher_s, priority=True),
            **self.tiers,
        }

    @model_validator(mode="after")
    def valid_default(self):
        if self.default_tier not in self.rules():
            raise ValueError("default_tier 必须引用已登记档位")
        return self


class KnowledgeRule(Model):
    title: str = Field(min_length=1)
    keywords: list[str] = Field(default_factory=list)
    pattern: str | None = None
    key: Literal["text", "speaker", "match"] = "text"
    match_redacted: bool = False
    temporal_kind: TemporalKind | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("pattern")
    @classmethod
    def valid_pattern(cls, value):
        if value is not None:
            try:
                re.compile(value, re.I)
            except re.error as exc:
                raise ValueError("分类正则表达式无效") from exc
        return value


def knowledge_defaults():
    return {
        "decision": KnowledgeRule(title="决定", keywords=["决定", "确认采用", "agreed", "decided"]),
        "todo": KnowledgeRule(title="待办", keywords=["待办", "截止", "todo", "deadline", "下周", "明天", "尽快", "记得"]),
        "contact": KnowledgeRule(title="联系人", keywords=["联系人", "负责人", "电话", "邮箱", "contact"],
                                 key="speaker", match_redacted=True),
        "resource": KnowledgeRule(title="资源", keywords=["文档", "链接", "资料", "https://"]),
        "note": KnowledgeRule(title="备注", keywords=["备注", "记录", "完成", "更新", "note"]),
    }


class KnowledgeConfig(Model):
    """Daily rule-based group knowledge capture."""
    enabled: bool = True
    run_at: str = Field(default="23:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    max_entries_per_place_per_day: int = Field(default=30, ge=0)
    place_keys: list[str] = Field(default_factory=list)
    categories: dict[str, KnowledgeRule] = Field(default_factory=knowledge_defaults)


class StandInConfig(Model):
    enabled: bool = False
    channel_pairs: dict[str, str] = Field(default_factory=dict)
    schedule_exclude_keywords: list[str] = Field(default_factory=lambda: [
        "准备", "报名", "复习", "攻略", "订票", "买票"])
    hard_unavailable_keywords: list[str] = Field(default_factory=lambda: [
        "飞机", "航班", "飞行", "起飞", "登机", "flight", "考试", "面试"])
    soft_busy_keywords: list[str] = Field(default_factory=lambda: [
        "开会", "会议", "meeting", "上课", "答辩", "评审", "讲座"])
    flight_default_duration_minutes: int = Field(default=150, gt=0)
    meeting_default_duration_minutes: int = Field(default=60, gt=0)
    busy_owner_modes: list[str] = Field(default_factory=lambda: ["meeting", "teaching", "coding", "commute", "busy"])
    intimate_tiers: list[str] = Field(default_factory=lambda: ["partner", "family", "intimate"])
    intimate_keywords: list[str] = Field(default_factory=lambda: [
        "partner", "family", "女友", "男友", "伴侣", "配偶", "家人", "父母", "妈妈", "爸爸"])
    dismissal_keywords: list[str] = Field(default_factory=lambda: ["别管", "别代回", "不要代回", "不用代回"])
    familiar_allow_trusted: bool = True
    familiar_allow_confirmed: bool = True
    cooldown_s: int = Field(default=1200, ge=0)
    owner_recent_in_place_grace_s: int = Field(default=300, ge=0)
    soft_busy_preview_grace_s: int = Field(default=300, gt=0)
    schedule_cache_ttl_s: int = Field(default=300, gt=0)


class ChannelFailoverRule(Model):
    name: str = Field(min_length=1, max_length=64)
    primary_channel: ChannelID
    secondary_channel: ChannelID
    shared_places: list[str] = Field(default_factory=list)
    probe_interval_s: float = Field(default=30.0, ge=0)
    unhealthy_after_s: float = Field(default=60.0, ge=0)
    recover_after_s: float = Field(default=30.0, ge=0)
    notify_owner: bool = True

    @model_validator(mode="after")
    def distinct_channels(self):
        if self.primary_channel == self.secondary_channel:
            raise ValueError("channel_failover 的 primary_channel 与 secondary_channel 不能相同")
        return self


class RoutingConfig(Model):
    stand_in: StandInConfig = Field(default_factory=StandInConfig)
    channel_failover: list[ChannelFailoverRule] = Field(default_factory=list)
    direct_threshold: float = Field(default=.8, ge=0, le=1)
    needs_action_threshold: float = Field(default=.7, ge=0, le=1)
    about_owner_threshold: float = Field(default=.7, ge=0, le=1)
    candidate_limit: int = Field(default=10, ge=1)
    quick_ack_text: str = ""
    quick_ack_threshold: float = Field(default=.9, ge=0, le=1)
    quick_ack_delay_s: float = Field(default=8.0, ge=0, le=60)
    commentary_enabled: bool = True
    commentary_min_interval_s: float = Field(default=20.0, ge=0, le=300)
    commentary_max_per_delivery: int = Field(default=3, ge=0, le=10)
    commentary_max_worker_updates: int = Field(default=2, ge=0, le=15)
    commentary_worker_min_interval_s: float = Field(default=60.0, ge=0, le=600)
    unjudged_owner_direct: bool = True
    # 0 时只有一位主任。大于 0 时核心另建这么多个主任分身：本人私聊和内部事务仍归主主任，
    # 群聊和外部会话按规范化场所稳定分到各分道，同场所串行、跨场所并行。
    director_lanes: int = Field(default=0, ge=0, le=4)
    send_dedupe_window_s: float = Field(default=120.0, ge=0, le=3600)
    rhythm: Rhythm = Field(default_factory=Rhythm)
    group_rhythm: Rhythm | None = Field(default=None, exclude_if=lambda value: value is None)
    backfill: BackfillConfig = Field(default_factory=BackfillConfig)
    followup: FollowUpConfig = Field(default_factory=FollowUpConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)

    @model_validator(mode="after")
    def unique_failover_names(self):
        names = [rule.name for rule in self.channel_failover]
        if len(names) != len(set(names)):
            raise ValueError("routing.channel_failover.name 不能重复")
        return self


class WorkerDelegateRule(Model):
    """领域授权协作者规则：仅限本人已确认账号直接向助手发出的请求，在限定节点/机器/动作范围内免请示执行。"""
    id: str = Field(min_length=1, max_length=64)
    description: str = ""
    person_ids: list[str] = Field(default_factory=list, strict=True)
    owner_nodes: list[str] = Field(default_factory=list, strict=True)
    machines: list[str] = Field(default_factory=list, strict=True)
    action_kinds: list[Literal[
        "config_change", "service_restart", "data_write", "core_code_deploy",
    ]] = Field(default_factory=list, strict=True)
    keywords: list[str] = Field(default_factory=list, strict=True)


class VaultWhitelistRule(StandingVaultGrant):
    """静态或持久化的 Vault 只读授权范围。"""


class ClassmateProjectAuditRule(Model):
    person_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    linux_user: str = Field(default="", max_length=64)
    project_roots: list[str] = Field(default_factory=list, strict=True)
    machines: list[str] = Field(default_factory=list, strict=True)
    allow_reactive: bool = True
    allow_idle_scan: bool = True


class NightAutonomousConfig(Model):
    enabled: bool = False
    start_hour: int = Field(default=23, ge=0, le=23)
    start_minute: int = Field(default=30, ge=0, le=59)
    end_hour: int = Field(default=8, ge=0, le=23)
    end_minute: int = Field(default=0, ge=0, le=59)
    respect_sleep_state: bool = True
    active_owner_grace_minutes: int = Field(default=15, ge=0, le=240)
    auto_approve_known_reversible: bool = True
    suppress_non_urgent_owner_interrupts: bool = True


class GateConfig(Model):
    night_autonomous: NightAutonomousConfig = Field(default_factory=NightAutonomousConfig)
    ask_code_reset_daily: bool = False
    vault_read_whitelist: list[VaultWhitelistRule] = Field(default_factory=list)
    classmate_project_audits: list[ClassmateProjectAuditRule] = Field(default_factory=list)
    trusted_requesters: list[str] = Field(default_factory=list, strict=True,
        description="熟人白名单：可填写 person_id、显示名或 channel:account；白名单内成员提出的可逆办公/配置请求允许自动执行")
    worker_delegates: list[WorkerDelegateRule] = Field(default_factory=list,
        description="领域授权协作者规则：允许白名单内成员直接对助手发起限定范围内的修复/部署请求")
    info_class_names: dict[str, str] = Field(default_factory=dict)
    info_class_descriptions: dict[str, str] = Field(default_factory=dict)
    dry_run: bool = False
    dry_run_channels: list[str] = Field(default_factory=list)
    dry_run_places: list[str] = Field(default_factory=list)
    review_categories: list[str] = Field(default_factory=list)
    ask_ttl_s: int = Field(default=3600, gt=0)
    ask_before_send: bool = Field(default=True,
        description="启用标签分级时，等级不足向本人请示；关闭时直接放行。不影响凭据审查")
    unprompted_reply_classes: list[str] = Field(default_factory=list,
        description="仅为配置兼容保留，不参与裁决")
    ask_expire_enabled: bool = True
    owner_private_places: list[str] = Field(default_factory=list,
        description="仅本人使用的专属群/场所 place_key，视为本人私密出口，不受外部防泄密拦截")
    block_external_secrets: bool = Field(default=True,
        description="发给本人及本人专属群以外的对象时检查凭据：私钥、密码等硬凭据拦下，可分享 Key 与疑似凭据请本人特别授权")
    enforce_label_levels: bool = Field(default=False,
        description="是否启用旧版 0-4 级标签矩阵与历史读取污点隔离；默认关闭，保持内部节点全透明")
    block_owner_readonly_channels: bool = Field(default=False,
        description="是否硬拦截向 seen_from='owner' 渠道发消息；默认关闭，由实际渠道适配器能力决定")


class NotifyRoute(Model):
    channel_id: str
    place_id: str
    topics: dict[str, str] = Field(default_factory=dict)


class VoiceBypassConfig(Model):
    enabled: bool = False
    endpoint: str = ""
    tiers: list[str] = Field(default_factory=lambda: ["important"])
    alarm_topics: list[str] = Field(default_factory=lambda: ["alarm", "闹钟", "叫醒"])
    alarm_prefixes: list[str] = Field(default_factory=lambda: ["snd_alarm_"])
    speaker_entity: str | None = None
    timeout_s: float = Field(default=4.0, gt=0, le=10.0)
    alarm_timeout_s: float = Field(default=20.0, gt=0, le=30.0)
    l2_buffer_s: int = Field(default=600, ge=0, le=3600)
    max_chars: int = Field(default=180, ge=20, le=300)


class NotifyConfig(Model):
    important: NotifyRoute
    nightly: NotifyRoute
    info: NotifyRoute
    fallbacks: list[NotifyRoute] = Field(default_factory=list)
    voice_bypass: VoiceBypassConfig | None = None


class FeaturesConfig(Model):
    comms: bool = True
    issues: bool = True
    stickers: bool = True
    # Individual plugin settings are validated at invocation so a typo affects only that plugin.
    chime_in: Any = True
    group_activity: Any = True  # Accepted for compatibility with older features.yaml files.
    peer_quota: Any = True
    emotion_demo: Any = Field(default_factory=lambda: {"enabled": False})
    knowledge: bool = True


from .proactive import (  # noqa: E402,F401
    ClassmateProjectAuditRule,
    DEFAULT_FAMILY_CORE_DB_PATH,
    DEFAULT_SMARTHOME_ENDPOINT,
    FamilyCareConfig,
    IdleActiveAuditConfig,
    IdleDynamicProposeConfig,
    IdlePoolPolicy,
    IdleSchedulerConfig,
    IdleTaskSpec,
    LlmProviderConfig,
    ProactiveConfig,
    ProactiveModel,
    PulseConfig,
    RssFeedConfig,
    XRadarConfig,
    XRadarGroupRoute,
)
