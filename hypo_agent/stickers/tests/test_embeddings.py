import asyncio
from base64 import b64decode
import json
from math import sqrt

import httpx
from PIL import Image
import pytest

from hypo_agent.schema import Delivery, Event, PlaceCard
from hypo_agent.stickers import embeddings
from hypo_agent.stickers.catalog import Sticker
from hypo_agent.stickers.settings import StickerSettings


ROUTE = "sim_wechat:friend"
KEY_ENV = "STICKER_EMBEDDING_TEST_KEY"


def vector_response(cosine):
    values = [cosine, sqrt(1 - cosine * cosine), *([0] * 766)]
    return httpx.Response(200, json={"embedding": {"values": values}})


@pytest.fixture
async def recall_case(ctx, monkeypatch):
    ctx.config.current.judges.implementation = "decisions"
    for ch in ctx.config.current.channels.channels:
        if ch.id == "sim_wechat":
            ch.paired_with = "sim_wechat_owner"
        elif ch.id == "sim_wechat_owner":
            ch.paired_with = "sim_wechat"
    ctx.store.places.put(PlaceCard(place_key=ROUTE, kind="direct", title="同学"))
    monkeypatch.setenv(KEY_ENV, "fixture")
    monkeypatch.setattr(embeddings, "REQUEST_INTERVAL_S", 0)
    settings = StickerSettings(decisions_key_env=KEY_ENV, decisions_endpoint="https://judge.test/v1beta/decisions")
    catalog = ctx.stickers.catalog(settings)
    catalog.root.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1, 1), "red").save(catalog.root / "original.png")
    with catalog.edit() as items:
        items.append(Sticker(id="candidate-0", creator="saved", source={"kind": "file", "path": "original.png"},
            scopes=["global"], literal="0", usage_note="在 secret-group@chatroom 收集的表情包"))
        for index in range(1, 22):
            scopes = ["sim_wechat_owner:friend"] if index == 21 else ["global"]
            items.append(Sticker(id=f"candidate-{index}", creator="saved",
                source={"kind": "saved", "stickerId": f"native-{index}"}, scopes=scopes, literal=str(index)))
        items.append(Sticker(id="out-of-scope", creator="saved", source={"kind": "saved", "stickerId": "private"},
            scopes=["sim_wechat_owner:other"], literal="不在当前会话"))
    candidates = ctx.stickers.screening(ROUTE, settings)
    assert len(candidates) == 22
    try:
        yield settings, catalog, candidates
    finally:
        await ctx.stickers.embeddings.stop()


def embed_parts(request):
    assert request.url == httpx.URL(embeddings.ENDPOINT)
    assert request.headers["x-goog-api-key"] == "fixture"
    body = json.loads(request.content)
    assert body["output_dimensionality"] == 768
    return body["content"]["parts"]


def index_response(parts):
    index = int(parts[0]["text"].removeprefix("title: none | text: "))
    return vector_response((19 if index == 21 else index) / 100)


async def test_embeddings_warm_in_background_and_send_top_20_to_judge(ctx, recall_case):
    settings, catalog, candidates = recall_case
    assert settings.recall_top_k == 20
    image_attempts, picked_options = [], []
    history = ["刚才又翻车了", "还好救回来了"]
    events = [Event(id=f"evt_{index}", kind="message", dedup_key=f"message-{index}",
                    occurred_at=ctx.now(), received_at=ctx.now(), bat_id="bat_embedding", channel_id="sim_wechat",
                    place={"id": "friend", "kind": "direct", "title": "同学"},
                    content=[{"type": "text", "text": text}])
              for index, text in enumerate(history)]
    delivery = Delivery(id="dlv_embedding", trace_id="bat_embedding", node_id=ctx.nodes.director().id,
                        expect="reply", events=events)

    def respond(request):
        if request.url.host == "judge.test":
            criteria = json.loads(request.content)["questions"]["pick_sticker"]["criteria"]
            picked_options.extend(criteria.values())
            return httpx.Response(200, json={"answers": {
                "should_send_sticker": {"type": "noul", "noul": .95},
                "pick_sticker": {"type": "choice", "choice": "sticker_0", "confidence": 1,
                    "probabilities": {option: int(option == "sticker_0") for option in criteria}},
            }})
        parts = embed_parts(request)
        if parts[0]["text"].startswith("task: search result"):
            assert parts == [{"text": "task: search result | query: 适合表达这段回复情绪和态度的表情包：选一张表情"
                                      "\n前文：刚才又翻车了 还好救回来了"}]
            return vector_response(1)
        if len(parts) > 1:
            image_attempts.append(parts)
            assert parts[0] == {"text": "0"}
            image = parts[1]["inline_data"]
            assert image["mime_type"] == "image/png"
            assert b64decode(image["data"]) == (catalog.root / "original.png").read_bytes()
            return httpx.Response(400)
        return index_response(parts)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cache = ctx.stickers.embeddings
    assert await cache.recall(candidates, catalog, ROUTE, "选一张表情", [], settings) == candidates
    await asyncio.wait_for(cache.fill_task, 3)
    assert len(image_attempts) == 1
    rows = ctx.store.db.execute("SELECT length(vector) FROM sticker_embeddings").fetchall()
    assert rows == [(768 * 4,)] * 22

    selected = await ctx.stickers._select_for_send(ROUTE, settings, delivery.events, "选一张表情",
                                                  candidates, trace_id="embedding-test")
    assert selected["ids"] == ["candidate-21"]
    assert picked_options == [f"画面：{index}" for index in range(21, 1, -1)]
    picked_options.clear()

    selected = await ctx.stickers._select_for_send(ROUTE, settings, delivery.events, "选一张表情",
                                                  candidates, trace_id="embedding-test")
    # A judgment alone is not a sent receipt.
    assert selected["ids"] == ["candidate-21"]
    assert picked_options == [f"画面：{index}" for index in range(21, 1, -1)]
    assert len(image_attempts) == 1


@pytest.mark.parametrize("failure", ["rate_limited", "timeout", "no_key", "fake"])
async def test_embeddings_fall_back_to_wider_keyword_recall(ctx, recall_case, failure, monkeypatch):
    settings, catalog, candidates = recall_case
    queries = 0

    async def respond(request):
        nonlocal queries
        parts = embed_parts(request)
        if parts[0]["text"].startswith("task: search result"):
            queries += 1
            if failure == "rate_limited":
                return httpx.Response(429)
            if failure == "timeout":
                await asyncio.sleep(10)
            pytest.fail("unexpected embedding query")
        return index_response(parts)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cache = ctx.stickers.embeddings
    assert await cache.recall(candidates, catalog, ROUTE, "答复", [], settings) == candidates
    await asyncio.wait_for(cache.fill_task, 3)
    if failure == "no_key":
        monkeypatch.delenv(KEY_ENV)
    elif failure == "fake":
        ctx.config.current.judges.implementation = "fake"
    elif failure == "timeout":
        monkeypatch.setattr(embeddings, "TIMEOUT_S", .03)
    candidates[-1].tags = ["晚安"]
    candidates[1].tags = ["噪声", "规则"]
    history = ["噪声", "会话指南：规则"]
    recalled = await asyncio.wait_for(cache.recall(candidates, catalog, ROUTE, "晚安", history, settings), .5)
    assert recalled == [candidates[-1], *candidates[:-1]]
    assert queries == int(failure in ("rate_limited", "timeout"))


async def test_missing_vector_competes_with_cached_items(ctx, recall_case):
    settings, catalog, candidates = recall_case
    cache = ctx.stickers.embeddings

    def respond(request):
        parts = embed_parts(request)
        return vector_response(1) if parts[0]["text"].startswith("task: search result") else index_response(parts)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    await cache.recall(candidates, catalog, ROUTE, "试试", [], settings)
    await cache.fill_task
    ctx.store.db.execute("DELETE FROM sticker_embeddings WHERE sticker_id='candidate-1'")
    candidates[1].tags = ["庆祝"]
    recalled = await cache.recall(candidates, catalog, ROUTE, "庆祝", [], settings)
    assert len(recalled) == 20
    assert recalled[:2] == [candidates[21], candidates[20]]
    assert recalled.index(candidates[14]) > recalled.index(candidates[1]) > recalled.index(candidates[16])


async def test_semantic_match_beats_many_keyword_hits(ctx, recall_case):
    settings, catalog, candidates = recall_case
    settings.recall_top_k = 1
    cache = ctx.stickers.embeddings
    draft = "项目 进度 工作 更新"
    candidates[1].tags = draft.split()
    assert embeddings.keyword_score(candidates[1], embeddings.search_terms(draft), automatic=True) == .15
    assert embeddings.keyword_score(candidates[-1], embeddings.search_terms(draft), automatic=True) == 0

    def respond(request):
        text = embed_parts(request)[0]["text"]
        if text.startswith("task: search result"):
            return vector_response(1)
        return vector_response(.85 if text.endswith(": 21") else .10)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    await cache.recall(candidates, catalog, ROUTE, draft, [], settings)
    await cache.fill_task
    assert await cache.recall(candidates, catalog, ROUTE, draft, [], settings) == [candidates[-1]]


async def test_pack_name_enters_embedding_and_cold_match_survives_partial_index(ctx, recall_case):
    settings, catalog, candidates = recall_case
    cache = ctx.stickers.embeddings

    def respond(request):
        text = embed_parts(request)[0]["text"]
        return vector_response(1 if text.startswith("task: search result") else .8)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    await cache.recall(candidates, catalog, ROUTE, "试试", [], settings)
    await cache.fill_task
    cat = candidates[-2]
    cat.pack_title = "呆猫八条"
    cat.tags = ["惊讶"]
    item = embeddings._input(cat, catalog)
    assert "呆猫八条" in item.text and "惊讶" in item.text
    ranked = await cache.recall(candidates, catalog, ROUTE, "呆猫八条太可爱了笑死我了哈哈哈", [], settings)
    assert len(ranked) == 20 and ranked[-1] == cat
    assert ranked[0] == candidates[-1]


def test_chinese_number_does_not_swallow_bigrams():
    assert {"1下", "1下子笑死我了", "笑死"} <= embeddings.search_terms("哈哈哈一下子笑死我了")
    assert {"呆猫", "8条", "8条太可爱", "可爱"} <= embeddings.search_terms("呆猫八条太可爱")


async def test_small_catalog_warms_even_when_every_candidate_fits(ctx, recall_case):
    settings, catalog, candidates = recall_case
    cache = ctx.stickers.embeddings
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: index_response(embed_parts(request))))
    await cache.recall(candidates[1:3], catalog, ROUTE, "晚安", [], settings)
    await cache.fill_task
    assert ctx.store.db.execute("SELECT count(*) FROM sticker_embeddings").fetchone() == (2,)
