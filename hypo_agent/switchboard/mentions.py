"""判断一条入站消息是否在找本人；不把助手账号的自发消息当成本人。"""
import re
import unicodedata

from .state import text_of


def _normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _is_owner(event, owner):
    return (event.channel_id == "console" or (event.seen_from == "owner" and event.from_self)
            or bool(event.sender and owner and any(a.channel_id == event.channel_id and a.account == event.sender.account
                                                  for a in owner.accounts)))


def matches_owner_name(text, owner, extra=()):
    """正文匹配；英文别名不能只是另一个单词、账号或链接的一部分。"""
    names = list(extra)
    if owner:
        names += [owner.name, *getattr(owner, "aliases", ())]
        profile = owner.profile
        if profile:
            names.extend(profile.aliases)
            nickname = getattr(profile, "nickname", None)
            if nickname:
                names.append(nickname)
    normalized = re.sub(r"https?://\S+|www\.\S+", "", _normalized(text))
    for name in names:
        alias = _normalized(name.strip())
        if len(alias) < 2:
            continue
        token = re.escape(alias)
        if alias.isascii() and any(c.isalnum() for c in alias):
            token = rf"(?<![a-z0-9_.+-]){token}(?![a-z0-9_.+@-])"
        if re.search(token, normalized):
            return True
    return False


def _reply(ctx, event):
    if not event.reply_to or not event.channel_id or not event.place:
        return None
    ref = event.reply_to
    target = ctx.store.events.get(ref)
    if target is None:
        channel_ref = ref if ref.startswith(f"{event.channel_id}:") else f"{event.channel_id}:{ref}"
        # 直接用唯一 dedup_key 索引；一些适配器只保存渠道原消息编号。
        row = ctx.store.db.execute("SELECT data FROM events WHERE json_extract(data,'$.dedup_key')=?",
                                   (channel_ref,)).fetchone()
        target = ctx.store.events.model.model_validate_json(row[0]) if row else None
    if (target and target.kind == "message" and target.channel_id == event.channel_id and target.place
            and target.place.id == event.place.id and target.occurred_at <= event.occurred_at and target.id != event.id):
        return target
    return None


_UNSET = object()


def mentions_owner(event, ctx, *, owner=_UNSET) -> bool:
    """@本人、回复本人或正文点名；本人自己发言及非消息事件不算。"""
    if event.kind != "message":
        return False
    if owner is _UNSET:
        owners = ctx.store.persons.list(is_owner=True, limit=1)
        owner = owners[0] if owners else None
    if _is_owner(event, owner):
        return False
    assistant_mention = event.addressed_to_assistant and event.mentions_owner_explicit is not True
    # 老消息只有 mentions_owner，仍沿用原有的明确点名判定。
    if event.mentions_owner_explicit or (event.mentions_owner
            and (not assistant_mention or event.mentions_owner_explicit is None)):
        return True
    target = _reply(ctx, event)
    if target and _is_owner(target, owner):
        return True
    text = text_of((event,))
    if assistant_mention:
        # 保留 @，避免把邮箱的本地部分变成独立的英文别名。
        text = re.sub(r'[@＠][^\s\u2005]+', '@', text)
    return matches_owner_name(text, owner)


def explicitly_addresses_owner(ctx, event):
    explicit = event.mentions_owner if event.mentions_owner_explicit is None else event.mentions_owner_explicit
    if explicit:
        return True
    target = _reply(ctx, event)
    return bool(target and _is_owner(target, ctx.owner()))
