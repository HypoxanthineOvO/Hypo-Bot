"""公众号文章用对象卡索引，正文只在按编号读取时展开。"""
import hashlib
import html
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from hypo_agent.schema import ObjectCard
from hypo_agent.store.labels import event_labels, unique
from .details import write_detail


ARTICLE = "wechat_article"
LINK = re.compile(r"""https?://mp\.weixin\.qq\.com/[^\s<>"'【】。，！？）\]]+""", re.I)
IMAGE = re.compile(r'!\[(?:\\.|[^\]\\])*\]\(\s*<?(https?://(?:[^\s<>()]|\([^()\s]*\))+)')


def article_url(event):
    link = getattr(event, "metadata", {}).get("link")
    if isinstance(link, dict) and isinstance(url := link.get("url"), str) and LINK.fullmatch(url.strip()):
        return url.strip()
    for part in event.content:
        if part.type == "text" and (match := LINK.search((part.text or "").partition("\n[引用：")[0])):
            return match.group().rstrip(").,")
    return None


def identifier(url):
    canonical = html.unescape(url).partition("#")[0]
    parts = urlsplit(canonical)
    if parts.hostname == "mp.weixin.qq.com":
        if parts.path == "/s":
            params = parse_qs(parts.query)
            fields = ("__biz", "mid", "idx", "sn")
            # 缺少标识参数时保留原查询串，避免把不同文章合并。
            if all(key in params for key in fields):
                canonical = "https://mp.weixin.qq.com/s?" + urlencode([(key, params[key][0]) for key in fields])
        elif re.fullmatch(r"/s/[^/]+", parts.path):
            canonical = "https://mp.weixin.qq.com" + parts.path
    return "arc_" + hashlib.sha256(canonical.encode()).hexdigest()[:32]


def save(ctx, event, message_id, url, data):
    store = ctx.store
    key = identifier(url)
    with store.transaction():
        card = store.objects.get(key)
        if card and event.id in card.source_refs:
            return
        labels = event_labels(store, event)
        if card:
            card.source_refs.append(event.id)
            card.labels = unique([*card.labels, *labels])
            card.version += 1
            card.updated_at = ctx.now()
        else:
            images = IMAGE.findall(data["markdown"])
            pointer = dict(archive_id=key, title=data["title"] or "公众号文章", account_name=data["account_name"],
                           url=url, image_count=len(images))
            record = dict(data, **pointer, images=images, place_key=f"{event.channel_id}:{event.place.id}",
                          sender=event.sender.model_dump(mode="json"), evt_id=event.id, message_id=message_id)
            card = ObjectCard(id=key, type=ARTICLE, title=pointer["title"], body=json.dumps(pointer, ensure_ascii=False),
                              source_refs=[event.id], labels=labels, version=1, updated_at=ctx.now())
            store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                             ("archive_article:" + key, json.dumps(record, ensure_ascii=False)))
        store.objects.put(card, ctx.entry(event.bat_id, "F4", "archive_write", "关联公众号文章",
            evt_id=event.id, detail=write_detail("object", card, [event.id], before_version=card.version - 1)))


def expand(store, item):
    if item.kind == "object" and item.data["type"] == ARTICLE:
        row = store.db.execute("SELECT value FROM meta WHERE key=?", ("archive_article:" + item.id,)).fetchone()
        if row:
            item.data["article"] = json.loads(row[0])
