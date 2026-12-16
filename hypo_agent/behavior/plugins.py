"""Built-in interaction rules. Storage and transport remain with the host."""
from datetime import datetime
import re

from pydantic import Field

from .models import Fragment, PluginSpec, RouteVote, Value


class EmotionSettings(Value):
    enabled: bool = False
    groups: tuple[str, ...] = ()
    familiar_groups: tuple[str, ...] = ()
    retort_hint: str = Field(default="", max_length=400)


class Stickers:
    spec = PluginSpec(id="stickers", priority=100,
                      hooks=("on_message_received", "before_context_render", "after_message_sent"))

    def __init__(self, collect, consider):
        self.collect = collect
        self.consider = consider

    async def on_message_received(self, view, settings):
        if view.media:
            await self.collect(view.event_id, view.media)

    @staticmethod
    def text_only(view):
        return view.formal or "serious_work" in view.exempt_reasons

    async def before_context_render(self, view, settings):
        if self.text_only(view):
            return (Fragment(key="stickers", value="这轮用文字回答，避免配表情。"),)
        return ()

    async def after_message_sent(self, view, settings):
        if not (self.text_only(view) or view.lightweight):
            self.consider(view)


class ChimeIn:
    spec = PluginSpec(id="chime_in", priority=150, hooks=("before_route_dispatch", "before_context_render"))
    reason = "已授权群聊触发主动插话判断，默认保持静默"

    async def before_route_dispatch(self, view, settings):
        if view.chime_signal:
            return RouteVote(kind="offer_reply", reason_code="group_chime_in", reason=self.reason)
        return RouteVote()

    async def before_context_render(self, view, settings):
        if view.route_reason_code == "group_chime_in":
            return (Fragment(key="chime_in", value=(
                "这轮主动插话默认保持静默。只有明确需要补充事实、给出技术判断或确有互动必要时，"
                "才在原群短回一两句。普通随口吐槽、感叹或没必要接话时，直接结束，不调用 outbox.send。"
            )),)
        return ()


class PeerQuota:
    spec = PluginSpec(id="peer_quota", priority=250, hooks=("before_context_render",))

    def __init__(self, remaining):
        self.remaining = remaining

    async def before_context_render(self, view, settings):
        remaining = self.remaining(view)
        if remaining == 1:
            return (Fragment(key="peer_quota", value="成功交付图片时顺口提一句，今天还能再画一张。"),)
        if remaining == 0:
            return (Fragment(key="peer_quota", value="对方要生图时，用日常口吻说今天的次数用完了，可以明天再画或先帮忙改提示词。"),)
        return ()


APOLOGY = re.compile(r"对不起|抱歉|我错了|刚才.*开玩笑|sorry", re.IGNORECASE)
THANKS = re.compile(r"谢谢|辛苦了|thank(?:s| you)", re.IGNORECASE)


def decayed(score, updated_at, at):
    seconds = max(0, (at - datetime.fromisoformat(updated_at)).total_seconds()) if updated_at else 0
    return 0.0 if seconds >= 6 * 3600 else score * .5 ** (seconds / 1800)


class EmotionDemo:
    spec = PluginSpec(id="emotion_demo", priority=200,
                      hooks=("before_route_dispatch", "before_context_render"))

    def __init__(self, track, read):
        self.track = track
        self.read = read

    @staticmethod
    def enabled(view, settings):
        return any(key in settings.groups for key in (view.reply_place, view.meta.conversation_key))

    async def before_route_dispatch(self, view, settings):
        message = view.messages[-1]
        if (not self.enabled(view, settings) or not view.emotion_eligible or view.formal
                or message.is_owner or not message.requester_key or message.backfill or message.from_self or message.passive):
            return RouteVote()
        score, streak, reason = self.track(view, message)
        if view.exempt_reasons or score > -2 or view.intent != "troll_or_inject":
            return RouteVote(reason_code=reason)
        familiar = any(key in settings.familiar_groups for key in (view.reply_place, view.meta.conversation_key))
        if streak == 2 and familiar and settings.retort_hint:
            return RouteVote(kind="offer_reply", reason_code="emotion_retort", reason="熟人群里轻轻接一句")
        return RouteVote(kind="suppress", reason_code="emotion_cold_ignore", reason="连续挑衅，这轮先不接话")

    async def before_context_render(self, view, settings):
        if (not self.enabled(view, settings) or view.formal or view.exempt_reasons or not view.requester_key
                or view.route_reason_code != "emotion_retort"):
            return ()
        if self.read(view)[0] <= -2.0 + .01:
            return (Fragment(key="emotion", value="可以轻轻吐槽一句，语气友好，避免人身攻击。口头禅参考：" +
                             settings.retort_hint),)
        return ()
