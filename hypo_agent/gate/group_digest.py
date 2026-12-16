"""晚间汇总的分群小节：只给标了 digest 的群，按已有判断结果和原文摘句提炼，不另调模型。

- 选群：kind=group，且 `digest=true`（兼容旧值 `attention=digest`）。
- 当天：按消息原发时间落在北京时间当天 00:00 至今。
- 值得看：动作建议分高、非闲聊（这两项属于判断过的那批，引用该批最后一条）、
  有人找本人、命中主题词（逐条消息判断，引用命中的那条）。群设了 watch_topics 时用它代替
  默认的自媒体词，且只收命中主题或有人找本人的消息。
- 摘句：值得看的消息全部保留原话，不按条数或字数截断；数量由当天群里实际值得看的内容决定。
- digest_hint：本人给这个群定的关注点，随正文一起给出，帮助本人按自己的口径读这几条。
"""
from collections import Counter
import re
from datetime import datetime, time

from hypo_agent.schema import DigestGroup, Event

MEDIA = ("公众号", "自媒体", "推文", "小红书", "视频号", "抖音", "B站", "涨粉", "流量", "爆款", "选题", "投放", "变现")
QUIET = {"chat", "unknown", "untranscribed"}


def wants_digest(place):
    return (getattr(place, "kind", "group") == "group"
            and bool(getattr(place, "digest", False) or getattr(place, "attention", "normal") == "digest"))


def digest_places(ctx, places=None):
    places = ctx.store.places.list(limit=None) if places is None else places
    return [p for p in places if wants_digest(p)]


def day_start(ctx):
    now = ctx.now().astimezone(ctx.timezone())
    return datetime.combine(now.date(), time(), tzinfo=ctx.timezone())


def day_events(ctx, place_key, start, end):
    channel, _, place_id = place_key.partition(":")
    rows = ctx.store.db.execute("""SELECT data FROM events WHERE
        json_extract(data,'$.channel_id') = ? AND json_extract(data,'$.place.id') = ?
        AND json_extract(data,'$.kind') = 'message'
        AND coalesce(json_extract(data,'$.disposition'),'accepted') = 'accepted'
        AND julianday(json_extract(data,'$.occurred_at')) >= julianday(?)
        AND julianday(json_extract(data,'$.occurred_at')) < julianday(?)
        ORDER BY julianday(json_extract(data,'$.occurred_at')), rowid""",
        (channel, place_id, start.isoformat(), end.isoformat())).fetchall()
    return [Event.model_validate_json(r[0]) for r in rows]


def topic_hits(text, words):
    folded = text.casefold()
    return [w for w in words if w and w.casefold() in folded]


_PLACEHOLDER = re.compile(r"\[(?:表情|图片|语音|视频|动画表情|文件|附件暂未就绪[^\]]*|引用[^\]]*|引用回复[^\]]*)\]")


def clean_quote(text):
    """去掉系统消息和附件占位，只留人说的话；什么都不剩就返回空串。"""
    raw = (text or "").strip()
    if not raw or "<sysmsg" in raw or raw.startswith("<?xml") or raw.startswith("<msg"):
        return ""
    return " ".join(_PLACEHOLDER.sub(" ", raw).split())


def group(ctx, place, start, end, *, persons=None):
    from hypo_agent.switchboard.mentions import mentions_owner
    from hypo_agent.switchboard.state import text_of
    from hypo_agent.switchboard.tagging import speaker_display
    events = day_events(ctx, place.place_key, start, end)
    if not events:
        return None
    if persons is None:
        persons = ctx.store.persons.list(limit=None)
    by_account = {(a.channel_id, a.account): p for p in persons for a in p.accounts}
    owner = next((p for p in persons if p.is_owner), None)
    topics = [t.strip() for t in (getattr(place, "watch_topics", None) or []) if t and t.strip()]
    words = topics or list(MEDIA)
    hint = (getattr(place, "digest_hint", "") or "").strip()
    batches, speakers, picks = {}, Counter(), []
    last_of = {event.bat_id: event.id for event in events}
    for event in events:
        if event.bat_id not in batches:
            batches[event.bat_id] = ctx.store.batches.get(event.bat_id)
        batch = batches[event.bat_id]
        person = (owner if event.channel_id == "console"
                  else by_account.get((event.channel_id, event.sender.account)) if event.sender else None)
        who = speaker_display(event, person) or "有人"
        speakers[who] += 1
        text = clean_quote(text_of([event]))
        if not text:
            continue
        score, why = 0.0, []
        tags = batch.tags if batch else None
        if tags and last_of[event.bat_id] == event.id:
            # 判断结果属于整批：挂在该批最后一条（判断时的当前发言）上，并引用这一条。
            acted = [v.probability for k, v in tags.actions.items() if k != "just_read" and v.suggested]
            if acted:
                score += max(acted)
            if tags.matter.category not in QUIET:
                score += .3
        found = mentions_owner(event, ctx, owner=owner)
        if found:
            score += .5
            why.append("找你")
        hits = topic_hits(text, words)
        if hits:
            score += .6 if topics else .3
            if topics:
                why.extend(hits[:2])
        if topics and not (hits or found):
            continue
        if score > 0:
            highlight = f"{who}{'找你' if found else ''}：{text}"
            picks.append((score, event.occurred_at, highlight, event.bat_id, event.id, bool(hits)))
    chosen = sorted(picks, key=lambda p: p[1])
    talkers = "、".join(f"{k} {v}" for k, v in speakers.most_common(3))
    points = [f"活跃：{talkers}"] if talkers else []
    return DigestGroup(place_key=place.place_key, title=place.title, message_count=len(events),
                       highlights=[p[2] for p in chosen], bat_ids=[p[3] for p in chosen],
                       evt_ids=[p[4] for p in chosen], points=points,
                       hint=hint if not topics or any(p[5] for p in chosen) else "")


def groups(ctx, *, persons=None, places=None):
    start, end = day_start(ctx), ctx.now()
    persons = ctx.store.persons.list(limit=None) if persons is None else persons
    return [g for p in digest_places(ctx, places) if (g := group(ctx, p, start, end, persons=persons))]


def render(items):
    """每个有重点的群：群名（条数）、谁说了什么，以及本人给这个群定的关注点。活跃度只留在快照里。"""
    lines = []
    for g in items:
        if not g.highlights:
            continue
        lines.append(f"{g.title}（{g.message_count} 条）：" + "；".join(g.highlights))
        if g.hint:
            lines.append(f"  关注点：{g.hint}")
    return "\n".join(lines)
