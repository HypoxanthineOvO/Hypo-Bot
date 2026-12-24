"""构造总机和离线评测共用的模型输入。"""
import asyncio
from dataclasses import dataclass, replace, field
from datetime import datetime, timedelta
from xml.etree import ElementTree
from hypo_agent.timezones import get_timezone

from hypo_agent.schema import NodeCard
from .actions import ACTION_IDS
from .background import BatchBackground
from hypo_agent.shared.text_budget import fit_for_model, fit_text
from .input_privacy import redact_bounded, system_brief
from .media import AttachmentContext as AttachmentContext, MediaInput, can_inline_audio
from .request import MAX_REQUEST_BYTES

from .constants import B2, UNRELATED_URGENT as UNRELATED_URGENT

# One character budget for the whole judge input, derived from the request byte cap: CJK text costs
# up to three bytes per character, and the remaining quarter covers questions and JSON overhead.
JUDGE_INPUT_CHARS = MAX_REQUEST_BYTES // 4
TEXT_CHARS = JUDGE_INPUT_CHARS * 2 // 5
HISTORY_CHARS = JUDGE_INPUT_CHARS // 5
SPEAKER_CHARS = JUDGE_INPUT_CHARS // 8
CANDIDATE_CHARS = JUDGE_INPUT_CHARS // 16
ATTACHMENT_CHARS = JUDGE_INPUT_CHARS // 16
GEMINI_TEXT_CHARS = 8_000
GEMINI_HISTORY_ITEM_CHARS = 2_000
GEMINI_HISTORY_CHARS = 12_000
HISTORY_HEADER = "前文（仅供参考，不判断）\n"
MAX_CANDIDATES = 20
MEDIA_HISTORY_WINDOW = timedelta(minutes=10)


def local_time(when, tz=None):
    if when is None or when.tzinfo is None:
        return "时间未登记"
    when = when.astimezone(get_timezone(tz))
    return f"{when:%m-%d} 周{'一二三四五六日'[when.weekday()]} {when:%H:%M}"


def b2_question_ids(apply_rules, all_owner, to_assistant):
    return ("matter",) if apply_rules and all_owner and not to_assistant else B2


def effective_b2(category, choices, probabilities, only_matter):
    if only_matter:
        return {"about_owner": 1, "needs_action": int(category == "idea"), "urgent": 0}
    if choices.get("about_owner") in ("否", "no"):
        return {**probabilities, "urgent": 0}
    return probabilities



def aware_timestamp(when, default=None):
    if not isinstance(when, datetime) or when.utcoffset() is None:
        return default
    return when.timestamp()


def elapsed(when, evaluated_at):
    start, end = aware_timestamp(when), aware_timestamp(evaluated_at)
    if start is None or end is None or end < start:
        return None
    seconds = int(end - start)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m" if seconds < 3600 else f"{seconds // 3600}h"


def _relative(when, evaluated_at):
    age = elapsed(when, evaluated_at)
    if not age:
        return ""
    return " 刚刚" if age.endswith("s") else f" {age}前"


def history_line(when, message, detailed=False, tz=None, evaluated_at=None):
    text = " ".join(message.text.splitlines()).strip()
    if not text:
        return ""
    name = " ".join(message.speaker_name.splitlines())
    at = local_time(when, tz) if detailed or when is None or when.tzinfo is None else f"{when.astimezone(get_timezone(tz)):%Y-%m-%d %H:%M}"
    return f"{at}{_relative(when, evaluated_at)} {name}：{text}"


@dataclass(frozen=True)
class MessageContext:
    text: str
    sender_name: str = ""
    sender_is_owner: bool = False
    mentions_owner: bool = False
    mentions_assistant: bool = False
    at: datetime | None = None
    person_id: str = ""
    attachments: tuple[AttachmentContext, ...] = ()
    sender_is_assistant: bool = False

    @property
    def speaker_name(self):
        if self.sender_is_assistant:
            return "助手"
        return "本人" if self.sender_is_owner else self.sender_name.strip() or "未登记的人"


def b2_inputs(text, fields, *, place_kind="", place_title="", messages=(), history=""):
    inputs = {"text": text}
    if "place" in fields and place_kind in ("group", "direct"):
        kind = "群聊" if place_kind == "group" else "私聊"
        inputs["place"] = f"{kind}：{place_title}" if place_title else kind
    if "speaker" in fields and messages:
        last = messages[-1]
        inputs["speaker"] = "本人" if last.sender_is_owner else f"他人：{last.speaker_name}"
        if len(messages) > 1 and text == "\n".join(msg.text for msg in messages if msg.text):
            inputs["text"] = "\n".join(f"{msg.speaker_name}：{line}" for msg in messages if msg.text
                                       for line in msg.text.split("\n"))
    if "mentions" in fields:
        mentions = []
        if any(msg.mentions_owner for msg in messages):
            mentions.append("提到本人")
        if any(msg.mentions_assistant for msg in messages):
            mentions.append("提到助手")
        inputs["mentions"] = "、".join(mentions)
    if "history" in fields:
        inputs["history"] = HISTORY_HEADER + (history or "（无前文）")
    return inputs


def owner_node_inputs(candidates, notes=None, accounts=()):
    notes = notes or {}
    rows, descriptions = [], {}
    share = max(CANDIDATE_CHARS // max(len(candidates), 1), 200)
    for n in candidates:
        name = system_brief(n.name, accounts) or "未登记节点"
        scope = fit_text(system_brief(n.scope, accounts), share)
        note = fit_text(system_brief(notes.get(n.id), accounts), share // 2)
        rows.append({"id": n.id, "name": name, "scope": scope})
        descriptions[n.id] = "：".join(x for x in (name, scope) if x) + (f" {note}" if note else "")
    descriptions["none"] = "不属于以上任何部门，或看不出归属"
    return {"candidates": rows, "_options": list(descriptions), "_option_descriptions": descriptions}


ATTACHMENT_LABELS = {"image": "图片", "file": "文件", "sticker": "表情", "link": "链接卡片",
                     "voice": "语音", "video": "视频", "location": "位置"}


def attachment_label(kind, title=""):
    return f"[{ATTACHMENT_LABELS.get(kind, '附件')}：{title or '附件内容未知'}]"


def describe_xml_card(text, accounts=()):
    if "<appmsg" not in text or not text.lstrip().startswith("<"):
        return text
    try:
        node = ElementTree.fromstring(text.lstrip())
        title = node.findtext("title" if node.tag == "appmsg" else ".//appmsg/title")
    except ElementTree.ParseError:
        title = None
    return attachment_label("link", system_brief(title, accounts))


@dataclass(frozen=True)
class BatchJudgeContext:
    text: str
    messages: tuple[MessageContext, ...]
    place_kind: str = ""
    place_title: str = ""
    history: tuple[MessageContext, ...] = ()
    background: BatchBackground = field(default_factory=BatchBackground)
    candidates: tuple[NodeCard, ...] = ()
    bound: bool = False
    owner_to_assistant: bool = False
    last_message_at: datetime | None = None
    evaluated_at: datetime | None = None
    kind: str = "message"
    private_accounts: frozenset[str] = field(default_factory=frozenset)
    folded: bool = False
    non_owner_to_assistant: bool | None = None
    chime_in_eligible: bool = False
    timezone: str | None = None
    chime_in_rules: tuple[str, ...] = ()
    place_status: dict = field(default_factory=dict)


@dataclass(frozen=True)
class QuestionBatch:
    ids: tuple[str, ...]
    inputs: dict


@dataclass(frozen=True)
class BatchQuestions:
    matter: QuestionBatch | None = None
    ownership: QuestionBatch | None = None
    only_matter: bool = False


def ownership_candidates(nodes, place_key, limit):
    active = [n for n in nodes if n.state == "active"]
    bound = next((n for n in active if place_key in n.places), None)
    return bound, tuple(n for n in active if n.kind != "director")[:min(limit, MAX_CANDIDATES)]


def has_gemini_route(cfg):
    return cfg.implementation != "fake" and any(
        route.implementation == "gemini_decisions" for route in (cfg, *cfg.fallbacks))


async def can_use_voice_input(attachments, part_count):
    """A partial set of visible attachments cannot replace a failed transcript."""
    return len(attachments) == part_count and await asyncio.to_thread(can_inline_audio, attachments)


def batch_fields(cfg, *, mention_intent=False, chime_in=False):
    if cfg.action_judging or mention_intent or chime_in:
        return (*cfg.context_fields, "place", "speaker", "mentions", "history")
    return cfg.context_fields


def _timestring(when, tz=None):
    return when.astimezone(get_timezone(tz)).isoformat(timespec="seconds") if when and when.tzinfo else "时间未登记"


def _speaker_backgrounds(messages, background):
    rows = []
    for speaker, person_id, owner in dict.fromkeys((m.speaker_name, m.person_id, m.sender_is_owner) for m in messages):
        data = background.speakers.get(person_id)
        if not data:
            rows.append(f"{speaker}：未登记")
            continue
        identity = [f"角色：{data.role or '未登记'}"]
        if not owner:
            identity.insert(0, f"与本人关系：{data.relationship or '未登记'}")
            if data.priority:
                identity.append(f"优先级：{data.priority}")
            identity.append(f"往来要点：{'、'.join(data.interaction_points) or '未登记'}")
        if data.current_facts:
            identity.append("相关近况：" + "、".join(data.current_facts))
        rows.append(f"{speaker}：" + "；".join(identity))
    return "\n".join(rows) or "未登记"


def skip_folded(cfg, place, owner, messages):
    if not cfg.skip_folded_places or not place or place.attention != "folded":
        return False
    words = [*cfg.folded_keep_keywords, *([owner.name] if owner else [])]
    if owner and owner.profile:
        words.extend(owner.profile.aliases)
    hints = tuple(word.strip().casefold() for word in words if word.strip())
    return not any(m.sender_is_owner or m.mentions_owner or m.mentions_assistant
                   or any(word in m.text.casefold() for word in hints) for m in messages)


def _safe_message(message, accounts, show_attachments, limit=None):
    raw = describe_xml_card(message.text, accounts) if show_attachments else message.text
    return replace(message, text=redact_bounded(raw, accounts, limit), sender_name=system_brief(message.sender_name, accounts))


def _media_inputs(batch, messages):
    anchor = max((m.at for m in messages if aware_timestamp(m.at) is not None), default=batch.last_message_at)
    history = [m for m in batch.history if aware_timestamp(anchor) is not None and aware_timestamp(m.at) is not None
               and anchor - MEDIA_HISTORY_WINDOW <= m.at <= anchor and m.attachments]
    current = [m for m in messages if m.attachments]
    media, labels = [], []
    for scope, group in (("前文", history), ("本批", current)):
        for m in sorted(group, key=lambda m: aware_timestamp(m.at, float("-inf"))):
            name = system_brief(m.speaker_name, batch.private_accounts)
            attribution = f"{scope} {local_time(m.at, batch.timezone)}{_relative(m.at, batch.evaluated_at)} {name} "
            for att in m.attachments:
                media.append(MediaInput(att, attribution, m.at if aware_timestamp(m.at) is not None else None))
                label = attachment_label(att.kind, system_brief(att.title, batch.private_accounts))
                labels.append(f"{attribution}{label}" if scope == "前文" else label)
    return tuple(media), labels


def _conversation_inputs(batch, cfg, fields, *, show_attachments, gemini=False, media_labels=None):
    show_time = cfg.action_judging or cfg.include_message_times
    accounts = batch.private_accounts
    raw_text = batch.text
    canonical = raw_text == "\n".join(msg.text for msg in batch.messages if msg.text)
    messages = tuple(_safe_message(msg, accounts, show_attachments) for msg in batch.messages)
    raw_text = ("\n".join(msg.text for msg in messages if msg.text) if canonical else
                redact_bounded(describe_xml_card(raw_text, accounts) if show_attachments else raw_text, accounts))
    current_attachments = [att for msg in messages for att in msg.attachments
                           if media_labels is not None or not att.late] if show_attachments else []
    attachments = media_labels if media_labels is not None else [
        attachment_label(att.kind, system_brief(att.title, accounts)) for att in current_attachments]
    has_content = bool(raw_text.strip() or current_attachments)
    if not has_content:
        raw_text, canonical = "（本条消息没有文字）", False
    if show_time:
        detailed_text = ("\n".join(f"{local_time(m.at, batch.timezone)}{_relative(m.at, batch.evaluated_at)} {m.speaker_name}：{line}"
                          for m in messages if m.text for line in m.text.split("\n")) if canonical else raw_text)
    else:
        detailed_text = None
    history = ""
    if "history" in fields:
        limit = GEMINI_HISTORY_ITEM_CHARS if gemini else None
        lines = [history_line(m.at, _safe_message(m, accounts, show_attachments, limit),
                              show_time, batch.timezone, batch.evaluated_at)
                 for m in batch.history[-cfg.history_limit:]]
        history = fit_for_model(lines, GEMINI_HISTORY_CHARS - len(HISTORY_HEADER) if gemini else HISTORY_CHARS)
    inputs = b2_inputs(raw_text, fields, place_kind=batch.place_kind, place_title=system_brief(batch.place_title, accounts),
                       messages=messages, history=history)
    full_text = detailed_text if detailed_text is not None else inputs["text"]
    text_limit = GEMINI_TEXT_CHARS if gemini else TEXT_CHARS
    inputs["text"] = fit_text(full_text, text_limit)
    if batch.place_status:
        inputs["place_status"] = batch.place_status
    decisions = gemini or cfg.implementation == "decisions"
    if decisions and batch.evaluated_at and (not show_time or not canonical or any(not m.text for m in messages)):
        inputs["message_times"] = [local_time(m.at, batch.timezone) + _relative(m.at, batch.evaluated_at)
                                   for m in messages]
    if detailed_text is not None or (decisions and batch.evaluated_at):
        inputs["last_message_at"] = _timestring(batch.last_message_at, batch.timezone)
        inputs["evaluated_at"] = _timestring(batch.evaluated_at, batch.timezone)
    if attachments:
        inputs["attachments"] = "\n".join(attachments) if gemini else fit_for_model(
            attachments, ATTACHMENT_CHARS, newest_first=False)
    solo_text = raw_text or "\n".join(attachments)
    return inputs, fit_text(solo_text, text_limit), has_content, messages


def build_batch_questions(batch: BatchJudgeContext, cfg) -> BatchQuestions:
    """唯一的收件判断合同：确定给模型看的字段、规则和调用分组。"""
    if batch.kind != "message" or batch.folded:
        return BatchQuestions()
    addressed = batch.non_owner_to_assistant
    if addressed is None and batch.messages:
        last = batch.messages[-1]
        addressed = last.mentions_assistant and not last.sender_is_owner
    mention_intent = addressed and "mention_intent" in cfg.questions
    chime_in = batch.chime_in_eligible and "chime_in" in cfg.questions
    fields = batch_fields(cfg, mention_intent=mention_intent, chime_in=chime_in)
    gemini = cfg.implementation == "gemini_decisions"
    show_attachments = cfg.action_judging or cfg.include_attachment_metadata or chime_in
    media, labels = _media_inputs(batch, batch.messages) if has_gemini_route(cfg) else ((), None)
    inputs, solo_text, has_content, messages = _conversation_inputs(
        batch, cfg, fields, show_attachments=gemini or show_attachments,
        gemini=gemini, media_labels=labels if gemini else None)
    if not (has_content or mention_intent or chime_in):
        return BatchQuestions()
    alternate_key, alternate_solo = None, {}
    if labels is not None:
        alternate_key = "_legacy_text_fields" if gemini else "_gemini_text_fields"
        alternate, alternate_text, _, _ = _conversation_inputs(
            batch, cfg, fields, show_attachments=True, gemini=not gemini, media_labels=labels)
        inputs[alternate_key] = alternate
        alternate_solo = {"text": alternate_text}
        if media:
            alternate_solo["attachments"] = alternate["attachments"]
    if media:
        inputs["_media"] = media
    show_background = cfg.action_judging or cfg.include_speaker_identity
    show_place_data = cfg.action_judging or cfg.include_place_metadata
    accounts = batch.private_accounts
    bg = batch.background
    if show_background:
        inputs["speaker_identities"] = redact_bounded(_speaker_backgrounds(messages, bg), accounts, SPEAKER_CHARS)
    if show_place_data:
        inputs["owner_role_in_place"] = system_brief(bg.owner_role, accounts) or "未登记"
        if batch.place_kind == "group":
            inputs["group_size"] = bg.member_count if bg.member_count is not None else "未知"
            inputs["group_members"] = "、".join(f"{name}（{role}）" if role else name for n, r in bg.key_members
                if (name := system_brief(n, accounts)) for role in (system_brief(r, accounts),)) or "未知"
    if batch.place_kind == "group" and (show_place_data or chime_in):
        inputs["group_purpose"] = system_brief(bg.purpose, accounts) or "未登记"
    if bg.place_facts and (show_background or show_place_data):
        inputs["place_context"] = "\n".join(clean for fact in bg.place_facts if (clean := system_brief(fact, accounts)))
    ids = b2_question_ids(cfg.apply_question_rules, bool(messages) and all(m.sender_is_owner for m in messages),
                         batch.owner_to_assistant)
    only_matter = ids == ("matter",)
    if cfg.action_judging:
        ids = (*ids, *ACTION_IDS)
    if mention_intent:
        ids = (*ids, "mention_intent")
    if chime_in:
        ids = (*ids, "chime_in")
        if batch.chime_in_rules:
            inputs["chime_in_rules"] = "\n".join(batch.chime_in_rules)
    solo = None
    if not batch.owner_to_assistant and not batch.bound and batch.candidates:
        owner = owner_node_inputs(batch.candidates[:MAX_CANDIDATES], cfg.owner_node_notes, accounts)
        if cfg.merge_owner_node:
            owner["_options"] = {"owner_node": owner["_options"]}
            inputs.update(owner)
            ids = (*ids, "owner_node")
        else:
            solo_inputs = {"text": solo_text, **owner}
            if alternate_key:
                solo_inputs[alternate_key] = alternate_solo
            if media:
                solo_inputs["_media"] = media
                if gemini:
                    solo_inputs["attachments"] = inputs["attachments"]
            solo = QuestionBatch(("owner_node",), solo_inputs)
    return BatchQuestions(QuestionBatch(ids, inputs), solo, only_matter)
