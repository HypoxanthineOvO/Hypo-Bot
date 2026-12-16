"""群知识整理（方案 a：规则抽取，不调模型）。

- 选群：场所 `knowledge_capture=true`（getattr 读），或配置 `routing.knowledge.place_keys` 兜底列出。
- 每天 `run_at`（配置时区）后跑一次；按场所游标增量扫描原发时间更晚的消息，重启不重扫、不漏扫。
- 按配置分类规则抽取；同一“场所+类别+主题键”只有一条，
  重复出现追加证据（消息 id、原发时间、群、发言人、摘句），不覆盖。
- 一律“未确认”；本人在控制台确认或驳回，只改这里的状态，不触发任何出站。
- 存在内部库 meta `knowledge:<id>`，不进 objects 表、不进 archive.search 或全局近况；
  只经 `knowledge_for(place_key, person_ids)` 按群或相关人检索。
- 不存联系方式原文：手机号（含空格、连字符、+86）、座机、邮箱、微信号在写入前脱敏，口径与判断请求共用
  `judge.input_privacy.redact_text`；所有落库字段（标题、主题、摘句、发言人、群名）先脱敏再写，摘句截到 80 字。
- 主题键只用于去重：用脱敏后的文本按本库的随机盐做 HMAC 摘要后存，不留明文。
"""
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, time, timedelta

from hypo_agent.schema import AgentError, Event, KnowledgeEntry, KnowledgeEvidence, KnowledgeResponse
from hypo_agent.shared.temporal import assess
from hypo_agent.shared.text_budget import fit_text

PREFIX = "knowledge:"
CURSOR = "knowledge_cursor:"
LAST_RUN = "knowledge_last_run"
QUOTE_LEN = 1000
SCAN_LIMIT = 2000

SALT = "knowledge_salt"
STATE_CATEGORIES = frozenset({"decision", "todo", "note", "incident", "ticket"})


def mask(text, accounts=()):
    from hypo_agent.judge.input_privacy import redact_text
    return redact_text(text or "", accounts)


def salt(ctx):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (SALT,)).fetchone()
    if row:
        return row[0]
    value = secrets.token_hex(16)
    ctx.store.db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (SALT, value))
    return ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (SALT,)).fetchone()[0]


def topic_digest(ctx, place_key, category, key):
    """主题键只用来去重：脱敏后再按本库的随机盐做 HMAC，不存明文。"""
    message = f"{place_key}|{category}|{key}".encode()
    return "h_" + hmac.new(salt(ctx).encode(), message, hashlib.sha256).hexdigest()[:32]


# 存取 ---------------------------------------------------------------
def entry_id(place_key, category, key):
    return "kn_" + hashlib.sha1(f"{place_key}|{category}|{key}".encode()).hexdigest()[:20]


def get(ctx, id):
    if not ctx.config.current.features.knowledge:
        return None
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (PREFIX + id,)).fetchone()
    return KnowledgeEntry.model_validate_json(row[0]) if row else None


def put(ctx, entry):
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (PREFIX + entry.id, entry.model_dump_json()))
    return entry


def all_entries(ctx):
    if not ctx.config.current.features.knowledge:
        return []
    rows = ctx.store.db.execute("SELECT value FROM meta WHERE key GLOB ?", (PREFIX + "kn_*",)).fetchall()
    return sorted((KnowledgeEntry.model_validate_json(r[0]) for r in rows), key=lambda e: (e.updated_at, e.id),
                  reverse=True)


def knowledge_for(ctx, place_key=None, person_ids=()):
    """只按群或相关人检索；驳回的不返回。不提供全局列表给节点或判断器。"""
    if not ctx.config.current.features.knowledge:
        return []
    people = list(person_ids)
    if not place_key and not people:
        return []
    rows = ctx.store.db.execute("""SELECT data.value FROM meta data
        WHERE data.key GLOB 'knowledge:kn_*' AND json_extract(data.value,'$.status') <> 'rejected'
          AND (json_extract(data.value,'$.place_key') = ? OR EXISTS (
            SELECT 1 FROM json_each(data.value,'$.person_ids') member
            WHERE member.value IN (SELECT value FROM json_each(?))))
        ORDER BY json_extract(data.value,'$.updated_at') DESC, data.key DESC""", (place_key, json.dumps(people)))
    return [KnowledgeEntry.model_validate_json(row[0]) for row in rows]


def category_temporal_kind(ctx, category):
    rule = ctx.config.current.routing.knowledge.categories.get(category)
    return (rule.temporal_kind if rule else None) or ("ephemeral_state" if category in STATE_CATEGORIES else None)


def entry_freshness(ctx, entry, at):
    return assess(entry, at, fallback_kind=category_temporal_kind(ctx, entry.category),
                  observed_at=max((item.at for item in entry.evidence), default=None),
                  superseded=bool(entry.superseded_by))


# 抽取 ---------------------------------------------------------------
def capture_places(ctx, cfg):
    listed = set(cfg.place_keys)
    return [p for p in ctx.store.places.list(limit=None)
            if getattr(p, "kind", "group") == "group"
            and (getattr(p, "knowledge_capture", False) or p.place_key in listed)]


def extract(text, speaker, accounts=(), *, categories=None):
    """Return category, deduplication key and title from redacted input."""
    if categories is None:
        from hypo_agent.config.models import knowledge_defaults

        categories = knowledge_defaults()
    raw, text, speaker = text, mask(text, accounts), mask(speaker, accounts)
    found = []
    folded = text.casefold()
    for category, rule in categories.items():
        match = re.search(rule.pattern, text, re.I) if rule.pattern else None
        if not (match or any(word.strip() and word.casefold() in folded for word in rule.keywords)
                or rule.match_redacted and text != raw):
            continue
        if rule.key == "speaker":
            key = speaker
        elif rule.key == "match" and match:
            key = next((value for value in match.groups() if value), match.group()).strip()
        else:
            key = " ".join(text.split()).casefold()
        excerpt = speaker if rule.key == "speaker" else key if rule.key == "match" and match else text
        found.append((category, key or speaker, f"{mask(rule.title, accounts)}：{fit_text(excerpt, QUOTE_LEN)}"))
    return found


def new_events(ctx, place_key, after, limit=SCAN_LIMIT):
    channel, _, place_id = place_key.partition(":")
    rows = ctx.store.db.execute("""SELECT data FROM events WHERE
        json_extract(data,'$.channel_id') = ? AND json_extract(data,'$.place.id') = ?
        AND json_extract(data,'$.kind') = 'message'
        AND coalesce(json_extract(data,'$.disposition'),'accepted') = 'accepted'
        AND julianday(json_extract(data,'$.occurred_at')) > julianday(?)
        ORDER BY julianday(json_extract(data,'$.occurred_at')), rowid LIMIT ?""",
        (channel, place_id, after.isoformat(), limit)).fetchall()
    return [Event.model_validate_json(r[0]) for r in rows]


def capture_place(ctx, place, cfg, since):
    from hypo_agent.switchboard.state import identify, text_of
    from hypo_agent.switchboard.tagging import speaker_display
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (CURSOR + place.place_key,)).fetchone()
    cursor = datetime.fromisoformat(row[0]) if row else since
    added, touched, last = 0, set(), cursor
    accounts = [a for a in ctx.store.account_names() if len(a) >= 4]
    place_title = mask(place.title, accounts)
    for event in new_events(ctx, place.place_key, cursor):
        if added >= cfg.max_entries_per_place_per_day:
            break  # 当天额度用完：游标停在这里，余下的下一轮再整理
        text = text_of([event]).strip()
        if not text:
            last = max(last, event.occurred_at)
            continue
        person, owner, _ = identify(ctx, event)
        speaker = mask("本人" if owner else (speaker_display(event, person) or "未登记"), accounts)
        evidence = KnowledgeEvidence(evt_id=event.id, bat_id=event.bat_id, at=event.occurred_at, place_key=place.place_key,
                                     speaker=speaker, person_id=person.id if person else None,
                                     quote=fit_text(mask(text.replace("\n", " "), accounts), QUOTE_LEN))
        capped = False
        for category, clean_key, title in extract(text, speaker, accounts, categories=cfg.categories):
            key = topic_digest(ctx, place.place_key, category, clean_key)
            if added >= cfg.max_entries_per_place_per_day:
                capped = True  # 这条没整理完：不推进游标，下一轮从它接着来（已记的证据按消息去重）
                break
            id = entry_id(place.place_key, category, key)
            entry = get(ctx, id) or KnowledgeEntry(id=id, place_key=place.place_key, place_title=place_title,
                category=category, key=key, title=title, created_at=ctx.now(), updated_at=ctx.now())
            if any(e.evt_id == event.id for e in entry.evidence):
                continue
            entry.evidence.append(evidence)  # 追加，不覆盖旧证据
            if not entry.temporal_kind:
                entry.temporal_kind = category_temporal_kind(ctx, category)
            if entry.temporal_kind:
                entry.as_of = (max(entry.as_of, evidence.at) if entry.as_of is not None
                               else max(item.at for item in entry.evidence))
            if person and not person.is_owner and person.id not in entry.person_ids:
                entry.person_ids.append(person.id)
            entry.updated_at = ctx.now()
            if entry.status == "rejected":
                entry.status, entry.updated_since_decision = "unconfirmed", True  # 有新证据才重新提出
            elif entry.status == "confirmed":
                entry.updated_since_decision = True
            put(ctx, entry)
            added += 1
            touched.add(id)
        if capped:
            break
        last = max(last, event.occurred_at)
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (CURSOR + place.place_key, last.isoformat()))
    return added, touched


def due(ctx, cfg):
    now = ctx.now().astimezone(ctx.timezone())
    hour, minute = map(int, cfg.run_at.split(":"))
    if now.time() < time(hour, minute):
        return None
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (LAST_RUN,)).fetchone()
    if row and row[0] == now.date().isoformat():
        return None
    return now


async def run(ctx, force=False):
    cfg = ctx.config.current.routing.knowledge
    if not (ctx.config.current.features.knowledge and cfg.enabled):
        return None
    now = ctx.now().astimezone(ctx.timezone()) if force else due(ctx, cfg)
    if now is None:
        return None
    places = capture_places(ctx, cfg)
    if not places:
        return None
    since = datetime.combine(now.date(), time(), tzinfo=ctx.timezone()) - timedelta(days=1)
    summary = {}
    with ctx.store.transaction():
        for place in places:
            added, touched = capture_place(ctx, place, cfg, since)
            summary[place.place_key] = {"added": added, "entries": len(touched)}
        ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (LAST_RUN, now.date().isoformat()))
        ctx.log("system", "F4", "archive_write", "群知识整理：规则抽取，写入未确认条目",
                detail={"kind": "knowledge_capture", "places": summary, "model_calls": 0})
    return summary


# 控制台 -------------------------------------------------------------
def response(ctx, status=None, place_key=None, limit=300):
    items = [e for e in all_entries(ctx) if (not status or e.status == status)
             and (not place_key or e.place_key == place_key)]
    counts = {}
    for e in all_entries(ctx):
        counts[e.status] = counts.get(e.status, 0) + 1
    cfg = ctx.config.current
    return KnowledgeResponse(enabled=cfg.features.knowledge and cfg.routing.knowledge.enabled,
                             items=items[:limit], counts=counts)


def decide(ctx, id, status):
    """本人确认或驳回：只改未确认库的状态并记流水账，不触发任何出站。"""
    if status not in ("confirmed", "rejected"):
        raise AgentError("invalid_request", "只能确认或驳回")
    entry = get(ctx, id)
    if entry is None:
        raise AgentError("not_found", "没有找到这条群知识")
    entry.status, entry.decided_at, entry.updated_since_decision = status, ctx.now(), False
    with ctx.store.transaction():
        put(ctx, entry)
        ctx.log("system", "F4", "archive_write", "本人确认了一条群知识" if status == "confirmed" else "本人驳回了一条群知识",
                refs={"person_id": ctx.owner().id},
                detail={"kind": "knowledge_decision", "id": entry.id, "status": status, "title": entry.title,
                        "place_key": entry.place_key, "source_refs": [e.evt_id for e in entry.evidence]})
    return entry
