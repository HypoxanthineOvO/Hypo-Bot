import httpx
import pytest

from adapters.wechat.tests.fake_hypo_wechat import agent_message
from adapters.wechat.tests.send_contract import SendRequest
from hypo_agent.proactive.cli import adapter_sender, core_sender, main
from hypo_agent.proactive.x_radar import parse_feed_xml
from hypo_agent.tools.tests.test_contact_requests import wechat
from hypo_agent.tools.tests.test_wechat_stage1 import GROUP, setup_turn

COVER = "https://cdn.example.org/pic.jpg"


@pytest.mark.parametrize("url", [
    "https://mp.weixin.qq.com/s/abc", "https://www.xiaohongshu.com/explore/123",
    "https://xhslink.com/a/abc", "https://x.com/a/status/12", "https://twitter.com/a/status/12",
    "http://news.example.org/article?q=1",
])
async def test_news_through_core_and_wechat_contract(ctx, wechat, url):
    _, upstream = wechat
    setup_turn(ctx)
    assert await core_sender(ctx)("wechat", GROUP, "值得一看\n" + url, "news", url=url,
                                 title="原文", description="摘要", thumbnail_url=COVER)
    text, card = upstream.send_calls
    assert text["text"] == "值得一看"
    body = {k: v for k, v in card.items() if k not in {"account", "idempotency_key"}}
    assert SendRequest.model_validate(body).kind == "link"
    assert body["link"] == {"title": "原文", "description": "摘要", "url": url, "thumbnailUrl": COVER}


@pytest.mark.parametrize("kind,app_type,host", [
    ("link", None, "x.com"), ("unknown", 5, "xiaohongshu.com"),
    ("link", 5, "bilibili.com"), ("link", 5, "mp.weixin.qq.com"),
])
async def test_forward_received_card(ctx, wechat, kind, app_type, host):
    adapter, upstream = wechat
    setup_turn(ctx)
    original = dict(agent_message(31, GROUP, "u", "原文"), kind=kind, appMessageType=app_type,
                    metadata={"app": {"title": "原文", "url": f"https://{host}/a"}})
    upstream.details["wechat", "up-31"] = original
    upstream.add_event("wechat", original)
    await adapter.step()
    event, = ctx.store.events.list(dedup_key="wechat:up-31")
    assert await core_sender(ctx)("wechat", GROUP, "推荐", "forward", source_evt_id=event.id,
                                 url="https://example.org", title="备用")
    assert upstream.actions[-1][2] == {"destination": GROUP, "messageIds": ["up-31"],
                                       "sourceThreadId": GROUP, "mode": "separate", "note": "推荐"}
    assert not upstream.send_calls


async def test_adapter_card_only_and_legacy_text(ctx, wechat, monkeypatch):
    _, upstream = wechat
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=ctx.http._transport, **kw))
    send = adapter_sender(ctx.config.current)
    assert await send("wechat", GROUP, "", "card", url="https://xhslink.com/a", title="标题", thumbnail_url=COVER)
    assert await send("wechat", GROUP, "普通消息", "plain")
    card, plain = upstream.send_calls
    assert card["link"]["thumbnailUrl"] == COVER
    assert plain["text"] == "普通消息"


async def test_adapter_forward_legacy_event(ctx, wechat, monkeypatch):
    _, upstream = wechat
    _, delivery = setup_turn(ctx)
    event = delivery.events[0]
    original = agent_message(2, GROUP, "u", "原文")
    upstream.details["wechat", "up-2"] = original
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=ctx.http._transport, **kw))
    send = adapter_sender(ctx.config.current, core_path=ctx.store.db_path)
    with pytest.raises(ValueError, match="原消息不是"):
        await send("wechat", GROUP, "", "original", source_evt_id=event.id)
    assert not upstream.actions
    original["appMessageType"] = 5
    assert await send("wechat", GROUP, "", "original", source_evt_id=event.id)
    assert upstream.actions[-1][2] == {"destination": GROUP, "messageIds": ["up-2"],
                                       "sourceThreadId": GROUP, "mode": "separate"}


def test_cli_dry_run(ctx, wechat, monkeypatch, capsys):
    monkeypatch.setattr("hypo_agent.proactive.cli.load", lambda _: ctx.config.current)
    assert main(["send", "--target", "wechat:" + GROUP, "--url", "https://x.com/post",
                 "--title", "文章", "--thumbnail-url", COVER, "--dry-run"]) == 0
    assert "dry_run" in capsys.readouterr().out
    assert not wechat[1].send_calls


async def test_core_text_without_metadata(ctx):
    assert await core_sender(ctx)("console", "owner", "普通消息", "plain")
    text, = ctx.store.sends.require("snd_proactive_plain").content
    assert text.type == "text" and text.text == "普通消息"


@pytest.mark.parametrize("field", ["url", "thumbnail_url"])
async def test_reject_non_web_card_url(ctx, wechat, field):
    args = {"title": "标题", "url": "https://news.example.org", field: "file:///example"}
    with pytest.raises(ValueError, match="HTTP"):
        await core_sender(ctx)("wechat", GROUP, "", "invalid", **args)
    assert not wechat[1].send_calls


def test_feed_thumbnail():
    item, = parse_feed_xml(f'<rss><channel><item><title>新闻</title><link>https://news.example.org/1</link>'
                           f'<enclosure type="image/jpeg" url="{COVER}"/></item></channel></rss>')
    assert item["thumbnail_url"] == COVER
