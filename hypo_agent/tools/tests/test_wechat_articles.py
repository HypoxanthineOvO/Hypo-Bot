import asyncio
import json

from adapters.wechat.tests.fake_hypo_wechat import agent_message, local_message
from hypo_agent.archive.articles import identifier
from hypo_agent.config.models import Channel
from .test_contact_requests import invoke, new_delivery, wechat
from .test_wechat_query import GROUP, KEY

URL = "https://mp.weixin.qq.com/s/abc"
IMAGES = ["https://example.org/a.png", "https://example.org/b(1).jpg?x=1&y=2"]
BODY = f"文章正文\n![图一]({IMAGES[0]})\n![]({IMAGES[1]} \"说明\")"


def share(upstream, mid, place, url=URL):
    row = agent_message(mid, place, "teacher", None)
    row.update(kind="link", metadata={"app": {"title": "转发", "url": url}})
    key = "wechat", row["id"]
    upstream.details[key] = row
    upstream.articles[key] = dict(title="冬季观察", author="作者", accountName="自然笔记",
                                  publishedAt="2026-12-01", url=url, markdown=BODY)
    upstream.add_event("wechat", row)
    return row


async def drain(ctx):
    await asyncio.gather(*(task for task, _ in ctx.inbox.articles.tasks.values()))


async def test_article_inbox_search_and_read(ctx, wechat, monkeypatch):
    adapter, upstream = wechat
    started, release = asyncio.Event(), asyncio.Event()
    original = adapter.source.article

    async def delayed(*args):
        started.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(adapter.source, "article", delayed)
    row = share(upstream, 21, GROUP)
    upstream.add_event("wechat", row)
    share(upstream, 22, "teacher")
    await asyncio.wait_for(adapter.step(), 5)
    await asyncio.wait_for(started.wait(), 2)
    event, = ctx.store.events.list(dedup_key="wechat:up-21")
    assert URL in event.content[0].text and BODY not in event.model_dump_json()
    release.set()
    await drain(ctx)
    share(upstream, 23, GROUP, URL + "?scene=2#wechat_redirect")
    await adapter.step()
    await drain(ctx)
    calls = [path for method, path, _ in upstream.requests if path.endswith("/article")]
    assert calls == ["/v1/accounts/wechat/messages/up-21/article"]

    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda _: [event], reply_place=KEY)
    for query, place in [("冬季观察", KEY), ("自然笔记", "wechat:teacher"), (event.id, KEY), (URL, KEY)]:
        result = await invoke(ctx, node, delivery, "archive.search", query, {"query": query, "place_key": place})
        item, = result["items"]
        assert "文章正文" not in str(item) and len(item["source_refs"]) == 3
        pointer = json.loads(item["data"]["body"])
        assert pointer == dict(title="冬季观察", account_name="自然笔记", url=URL,
                               image_count=2, archive_id=item["id"])
    assert item["id"].startswith("arc_")
    history = await invoke(ctx, node, delivery, "context.messages", "history", {"evt_ids": [event.id]})
    message, = history["items"]
    assert item["id"] in message["text"] and "文章正文" not in message["text"]
    result = await invoke(ctx, node, delivery, "archive.read", "read", {"id": item["id"]})
    article = result["item"]["data"]["article"]
    assert article["markdown"] == BODY and article["images"] == IMAGES
    assert article["sender"]["account"] == "teacher" and article["place_key"] == KEY
    assert article["evt_id"] == event.id and article["message_id"] == "up-21"
    assert article["published_at"] == "2026-12-01" and article["author"] == "作者"


async def test_article_shared_across_groups_ignores_tracking_and_html_escapes(ctx, wechat):
    adapter, upstream = wechat
    first = "https://mp.weixin.qq.com/s?__biz=abc&mid=42&idx=1&sn=abc123&scene=1&chksm=a#rd"
    second = ("https://mp.weixin.qq.com/s?scene=2&amp;sn=abc123&amp;mid=42&amp;chksm=b"
              "&amp;idx=1&amp;__biz=abc&amp;xtrack=xyz&amp;mpshare=1#wechat_redirect")
    # 模拟卡片已移除但正文记录仍在的情况。
    key = identifier(first)
    ctx.store.db.execute("INSERT INTO meta(key,value) VALUES(?,?)", ("archive_article:" + key, "{}"))
    share(upstream, 26, GROUP, first)
    share(upstream, 27, "901@chatroom", second)
    await adapter.step()
    await drain(ctx)
    assert [path for _, path, _ in upstream.requests if path.endswith("/article")] == [
        "/v1/accounts/wechat/messages/up-26/article"]
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda _: [])
    result = await invoke(ctx, node, delivery, "archive.search", "shared", {"query": "冬季观察"})
    item, = result["items"]
    assert item["id"] == key and len(item["source_refs"]) == 2
    assert identifier(first.replace("idx=1", "idx=2")) != key
    result = await invoke(ctx, node, delivery, "archive.read", "rebuilt", {"id": key})
    assert result["item"]["data"]["article"]["markdown"] == BODY


async def test_article_unavailable_and_owner_skipped(ctx, wechat, caplog):
    adapter, upstream = wechat
    ctx.config.current.channels.channels.append(Channel(
        id="wechat_owner", endpoint="http://adapter/wechat_owner", token="core-owner",
        seen_from="owner", self_account="owner"))
    upstream.add_event("wechat-local", local_message(7, "peer", "peer", URL))
    share(upstream, 24, GROUP)
    upstream.articles["wechat", "up-24"] = {"error": "deleted"}
    share(upstream, 25, GROUP, "https://mp.weixin.qq.com.example.org/test")
    await adapter.step()
    await drain(ctx)
    assert ctx.store.events.list(dedup_key="wechat:up-24")
    assert ctx.store.events.list(dedup_key="wechat_owner:message_0.db:Msg_abc:7")
    assert "公众号归档失败" in caplog.text
    assert [path for _, path, _ in upstream.requests if path.endswith("/article")] == [
        "/v1/accounts/wechat/messages/up-24/article"]
    assert not any(c.type == "wechat_article" for c in ctx.store.objects.list(limit=None))


async def test_article_link_arrives_on_message_update(ctx, wechat):
    adapter, upstream = wechat
    row = agent_message(31, "peer", "peer", "分享")
    upstream.add_event("wechat", row)
    updated = dict(row, link={"title": "冬季观察", "url": URL})
    upstream.details["wechat", "up-31"] = updated
    upstream.articles["wechat", "up-31"] = dict(title="冬季观察", accountName="自然笔记", markdown=BODY)
    upstream.add_event("wechat", updated, type_="message.updated")
    await adapter.step()
    await drain(ctx)
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda _: [])
    result = await invoke(ctx, node, delivery, "archive.search", "update", {"query": URL})
    item, = result["items"]
    result = await invoke(ctx, node, delivery, "archive.read", "read", {"id": item["id"]})
    assert result["item"]["data"]["article"]["message_id"] == "up-31"
    history = await invoke(ctx, node, delivery, "context.messages", "history", {"evt_ids": item["source_refs"]})
    assert item["id"] in history["items"][0]["text"]
