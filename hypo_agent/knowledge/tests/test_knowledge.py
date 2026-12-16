"""群知识整理：规则命中、来源、掩码、去重追加、未确认、确认/驳回、范围检索、不出站、开关和时刻。"""
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import httpx
import pytest

from hypo_agent import knowledge
from hypo_agent.config.models import KnowledgeRule
from hypo_agent.schema import ArchiveSearchArgs, Content, Place, RawEvent, Sender, new_id

POLARIS = "sim_qq:polaris"
CRYO = "sim_qq:cryo"


@pytest.fixture(autouse=True)
def categories(ctx):
    cfg = ctx.config.current.routing.knowledge
    cfg.categories = {
        **cfg.categories,
        "model": KnowledgeRule(title="型号", pattern=r"\b(R\d{4})\b", key="match"),
        "incident": KnowledgeRule(title="异常", pattern=r"(?=.*报错|.*掉卡|.*宕机)\b(R\d{4})\b", key="match"),
        "ticket": KnowledgeRule(title="工单", pattern=r"工单号 (RMA[0-9]+)", key="match"),
        "note": KnowledgeRule(title="记录", keywords=["跑通", "进度"]),
    }


async def say(ctx, text, place="polaris", account="junior-qq", title="示例大学4U Polaris"):
    raw = RawEvent(dedup_key=f"sim_qq:{new_id('evt')}", occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place=Place(id=place, kind="group", title=title),
        sender=Sender(account=account, display_name="群友"), content=[Content(type="text", text=text)])
    event = (await ctx.inbox.accept("sim_qq", [raw]))[0]
    ctx.clock_offset_s += 2
    return event


def capture(ctx, *keys):
    ctx.config.current.routing.knowledge.place_keys = list(keys)


def by_category(ctx, place=POLARIS):
    out = {}
    for e in knowledge.all_entries(ctx):
        if e.place_key == place:
            out.setdefault(e.category, []).append(e)
    return out


@pytest.mark.asyncio
async def test_rules_capture_server_facts_with_sources_and_masking(ctx):
    capture(ctx, POLARIS, CRYO)
    fault = await say(ctx, "R7525 那台风扇报错了，已经报修，工单号 RMA12345")
    phone = await say(ctx, "售后工程师电话 13812345678，邮箱 alice.wang@vendor.example.test", account="visitor-qq")
    await say(ctx, "低温模拟这周跑通了", place="cryo", title="低温项目对接群")
    await say(ctx, "下周需要提交测试报告", place="cryo", title="低温项目对接群")
    summary = await knowledge.run(ctx, force=True)
    assert summary[POLARIS]["added"] > 0 and summary[CRYO]["added"] > 0
    cats = by_category(ctx)
    assert [e.title for e in cats["model"]] == ["型号：R7525"]
    assert cats["incident"][0].title == "异常：R7525"
    assert {e.title for e in cats["ticket"]} == {"工单：RMA12345"}
    contact, = cats["contact"]
    assert contact.title == "联系人：小李"
    # 主题键只存带盐摘要，不留明文。
    assert all(e.key.startswith("h_") and len(e.key) == 34 for e in knowledge.all_entries(ctx))
    quote = contact.evidence[0].quote
    assert "13812345678" not in quote and "[手机号]" in quote and "[邮箱]" in quote and "vendor.example.test" not in quote
    ev = cats["incident"][0].evidence[0]
    assert (ev.evt_id, ev.at, ev.place_key) == (fault.id, fault.occurred_at, POLARIS)
    assert cats["incident"][0].person_ids == [p.id for p in ctx.store.persons.list(limit=None) if p.name == "学弟小王"]
    assert all(e.status == "unconfirmed" for e in knowledge.all_entries(ctx))
    cryo = by_category(ctx, CRYO)
    assert "note" in cryo and "todo" in cryo
    assert phone.id in {e.evt_id for x in cats["contact"] for e in x.evidence}
    assert not ctx.store.sends.list(limit=None)


@pytest.mark.asyncio
async def test_dedup_appends_new_evidence_without_overwriting(ctx):
    capture(ctx, POLARIS)
    first = await say(ctx, "R7525 掉卡了")
    await knowledge.run(ctx, force=True)
    await knowledge.run(ctx, force=True)  # 重跑不重复
    entry, = by_category(ctx)["incident"]
    assert [e.evt_id for e in entry.evidence] == [first.id]
    second = await say(ctx, "R7525 又宕机了", account="visitor-qq")
    await knowledge.run(ctx, force=True)
    entry, = by_category(ctx)["incident"]
    assert [e.evt_id for e in entry.evidence] == [first.id, second.id]
    assert len(entry.person_ids) == 2


@pytest.mark.asyncio
async def test_confirm_and_reject_only_change_status(ctx, adapter_mock):
    from fastapi import FastAPI
    from hypo_agent.core.app import install_errors
    capture(ctx, POLARIS)
    await say(ctx, "R7525 风扇报错")
    await knowledge.run(ctx, force=True)
    fault = by_category(ctx)["incident"][0]
    model = by_category(ctx)["model"][0]
    app = FastAPI()
    install_errors(app)
    ctx.console.register(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": f"Bearer {ctx.config.current.runtime.console_token}"}) as client:
        body = (await client.get("/v1/console/knowledge?status=unconfirmed")).json()
        assert {i["id"] for i in body["items"]} >= {fault.id, model.id}
        ok = await client.post(f"/v1/console/knowledge/{fault.id}/confirm")
        assert ok.status_code == 200 and ok.json()["item"]["status"] == "confirmed"
        assert (await client.post(f"/v1/console/knowledge/{model.id}/reject")).json()["item"]["status"] == "rejected"
        assert (await client.post("/v1/console/knowledge/kn_missing/confirm")).status_code == 404
        assert (await client.get("/v1/console/knowledge?status=wrong")).status_code == 400
    assert not ctx.store.sends.list(limit=None) and not adapter_mock.sent
    logs = [j for j in ctx.store.journal.list(trace_id="system", module="F4", limit=None)
            if j.detail.get("kind") == "knowledge_decision"]
    assert len(logs) == 2 and logs[0].detail["source_refs"]
    # 已驳回的主题有新证据才重新提出；已确认的追加证据并标记有更新
    await say(ctx, "R7525 风扇又报错")
    await knowledge.run(ctx, force=True)
    assert knowledge.get(ctx, model.id).status == "unconfirmed"
    updated = knowledge.get(ctx, fault.id)
    assert updated.status == "confirmed" and updated.updated_since_decision and len(updated.evidence) == 2


@pytest.mark.asyncio
async def test_scoped_retrieval_not_in_archive_search(ctx):
    capture(ctx, POLARIS)
    event = await say(ctx, "R7525 风扇报错")
    await knowledge.run(ctx, force=True)
    person_id = by_category(ctx)["incident"][0].person_ids[0]
    assert knowledge.knowledge_for(ctx, place_key=POLARIS)
    assert knowledge.knowledge_for(ctx, person_ids=[person_id])
    assert knowledge.knowledge_for(ctx, place_key="sim_qq:other") == []
    assert knowledge.knowledge_for(ctx) == []
    result = await ctx.archive.search(ArchiveSearchArgs(query="R7525"), ctx.nodes.director().id)
    assert result.items == [] and event


async def test_confirmed_group_knowledge_reaches_judge_and_node_context(ctx):
    from hypo_agent.runtime.context_inject import make_context
    from hypo_agent.schema import Delivery
    from hypo_agent.switchboard.state import initial_tags
    from hypo_agent.switchboard.tagging import read_judge_context

    capture(ctx, POLARIS)
    await say(ctx, "R7525 风扇报错")
    await knowledge.run(ctx, force=True)
    entry = by_category(ctx)["model"][0]
    knowledge.decide(ctx, entry.id, "confirmed")
    ctx.clock_offset_s += 2
    event = await say(ctx, "现在有进展了吗？")
    batch = ctx.store.batches.require(event.bat_id)
    batch.tags = initial_tags(ctx, event)
    cfg = ctx.config.current
    judge = read_judge_context(ctx, batch, [event], cfg)
    assert judge.background.place_facts == (entry.title,)
    node = ctx.nodes.director()
    delivery = Delivery(id=new_id("dlv"), trace_id=batch.id, node_id=node.id,
                        events=[event], expect="reply", reply_place=POLARIS)
    context, _, _ = make_context(ctx, node, delivery, "test-session", [event])
    assert context.place_facts == [entry.title]
    ctx.config.current.gate.owner_private_places = [POLARIS]
    assert not read_judge_context(ctx, batch, [event], cfg).background.place_facts


async def test_delayed_delivery_uses_current_freshness_for_group_knowledge(ctx):
    from hypo_agent.runtime.context_inject import make_context
    from hypo_agent.schema import Delivery
    from hypo_agent.switchboard.state import initial_tags
    from hypo_agent.switchboard.tagging import read_judge_context

    capture(ctx, POLARIS)
    cfg = ctx.config.current
    cfg.routing.knowledge.categories["model"].temporal_kind = "stable_fact"
    incident = await say(ctx, "R7525 掉卡了")
    await knowledge.run(ctx, force=True)
    stable = by_category(ctx)["model"][0]
    snapshot = by_category(ctx)["incident"][0]
    assert stable.temporal_kind == "stable_fact"
    assert snapshot.temporal_kind == "ephemeral_state" and snapshot.as_of == incident.occurred_at
    # Simulate a pre-upgrade incident row, a historically superseded row, and an explicit expiry.
    expired = snapshot.model_copy(update={"expires_at": ctx.now() + timedelta(minutes=10)})
    legacy = snapshot.model_copy(update={"id": "kn_legacy", "title": "旧版故障",
                                        "temporal_kind": None, "as_of": None})
    superseded = snapshot.model_copy(update={"id": "kn_superseded", "title": "旧故障",
                                            "superseded_by": snapshot.id})
    for entry in (stable, expired, legacy, superseded):
        knowledge.put(ctx, entry)
        knowledge.decide(ctx, entry.id, "confirmed")
    stored_legacy = knowledge.get(ctx, legacy.id)
    assert stored_legacy.temporal_kind is None and "temporal_kind" not in stored_legacy.model_dump_json()
    ctx.clock_offset_s += 2
    event = await say(ctx, "现在处理到哪一步？")
    batch = ctx.store.batches.require(event.bat_id)
    batch.tags = initial_tags(ctx, event)
    node = ctx.nodes.director()
    delivery = Delivery(id=new_id("dlv"), trace_id=batch.id, node_id=node.id,
                        events=[event], expect="reply", reply_place=POLARIS)

    def both_projections():
        judge = read_judge_context(ctx, batch, [event], cfg)
        context, _, _ = make_context(ctx, node, delivery, "freshness-check", [event])
        assert set(judge.background.place_facts) == set(context.place_facts)
        return context.place_facts

    fresh = both_projections()
    assert stable.title in fresh and len(fresh) == 3
    assert any(fact.startswith("状态快照（") and fact.endswith(snapshot.title) for fact in fresh)
    assert any(fact.startswith("状态快照（") and fact.endswith(legacy.title) for fact in fresh)
    ctx.clock_offset_s += 20 * 60
    assert len(both_projections()) == 2
    ctx.clock_offset_s += 31 * 24 * 3600
    assert both_projections() == [stable.title]
    assert {entry.id for entry in knowledge.knowledge_for(ctx, place_key=POLARIS)} >= {
        stable.id, snapshot.id, legacy.id, superseded.id}


@pytest.mark.asyncio
async def test_only_flagged_groups_and_caps(ctx, monkeypatch):
    await say(ctx, "R7525 风扇报错", place="normal-group", title="普通群")
    assert await knowledge.run(ctx, force=True) is None
    # 场所字段 knowledge_capture（B 线落地后由 PlaceCard 提供）
    real = ctx.store.places.list
    monkeypatch.setattr(ctx.store.places, "list", lambda **kw: [SimpleNamespace(
        **{**p.model_dump(), "knowledge_capture": p.place_key == POLARIS}) for p in real(**kw)])
    for i in range(5):
        await say(ctx, f"R75{i}0 风扇报错")
    ctx.config.current.routing.knowledge.max_entries_per_place_per_day = 3
    summary = await knowledge.run(ctx, force=True)
    assert list(summary) == [POLARIS] and summary[POLARIS]["added"] == 3
    for _ in range(3):
        await knowledge.run(ctx, force=True)  # 余下的接着整理，不丢
    total = sum(len(e.evidence) for e in knowledge.all_entries(ctx))
    assert total == 10  # 5 条消息 × （型号 + 故障）


@pytest.mark.asyncio
async def test_daily_time_and_switch(ctx):
    capture(ctx, POLARIS)
    await say(ctx, "R7525 风扇报错")
    local = ctx.now()
    target = datetime.combine(local.date(), time(22, 0), tzinfo=ctx.timezone())
    ctx.clock_offset_s += (target - local).total_seconds()
    assert await knowledge.run(ctx) is None             # 还没到 23:00
    ctx.clock_offset_s += 3600 + 60
    assert await knowledge.run(ctx) is not None         # 过了 23:00 跑一次
    assert await knowledge.run(ctx) is None             # 同一天不再跑
    ctx.config.current.routing.knowledge.enabled = False
    ctx.clock_offset_s += 86400
    assert await knowledge.run(ctx) is None
    await ctx.duty.run_once()
    assert not ctx.store.sends.list(limit=None)


def test_mask_and_extract_rules():
    assert knowledge.mask("打 021-68881234 或 13900001111") == "打 [电话] 或 [手机号]"
    cats = {c for c, _, _ in knowledge.extract("决定使用新文档，明天截止", "小王")}
    assert cats == {"decision", "todo", "resource"}
    assert knowledge.extract("哈哈哈", "小王") == []
    assert timedelta  # 保留导入


@pytest.mark.parametrize("raw,leak,mark", [
    ("售后电话 138 1234 5678 记一下", "1234", "[手机号]"),
    ("售后电话 138-1234-5678 记一下", "1234", "[手机号]"),
    ("售后电话 +86 13812345678 记一下", "13812345678", "[手机号]"),
    ("售后电话 +86-138-1234-5678 记一下", "1234", "[手机号]"),
    ("售后座机 021-68881234 记一下", "68881234", "[电话]"),
    ("售后座机 (0755) 86001234 记一下", "86001234", "[电话]"),
    ("售后邮箱 alice.wang@vendor.example.test 记一下", "alice.wang", "[邮箱]"),
    ("售后微信 wxid_ab12cd34ef 记一下", "wxid_ab12cd34ef", "[账号]"),
])
def test_mask_covers_each_contact_format_and_matches_judge(raw, leak, mark):
    from hypo_agent.judge.input_privacy import redact_text
    masked = knowledge.mask(raw)
    assert leak not in masked and mark in masked and masked == redact_text(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("contact", ["138 1234 5678", "138-1234-5678", "+86 13812345678", "021-68881234",
                                     "alice.wang@vendor.example.test", "wxid_ab12cd34ef"])
async def test_every_persisted_field_is_redacted(ctx, contact):
    capture(ctx, POLARIS)
    # 待办主题键取自正文开头、工单号字段取自正文：两处都不能留原文。
    await say(ctx, f"{contact} 明天记得回电，工单号 13812345678 也要跟", title=f"示例大学4U Polaris {contact}")
    await knowledge.run(ctx, force=True)
    stored = "".join(v for (v,) in ctx.store.db.execute("SELECT value FROM meta WHERE key LIKE 'knowledge:%'"))
    assert stored
    for leak in (contact, contact.replace(" ", "").replace("-", ""), "13812345678", "alice.wang", "wxid_ab12cd34ef"):
        assert leak not in stored
    todo = next(e for e in knowledge.all_entries(ctx) if e.category == "todo")
    assert todo.key.startswith("h_") and contact not in todo.title


@pytest.mark.asyncio
async def test_topic_digest_is_stable_and_salted(ctx):
    a = knowledge.topic_digest(ctx, POLARIS, "todo", "明天记得回电")
    assert a == knowledge.topic_digest(ctx, POLARIS, "todo", "明天记得回电")
    assert a != knowledge.topic_digest(ctx, CRYO, "todo", "明天记得回电")
    import hashlib
    assert a[2:] not in hashlib.sha256("明天记得回电".encode()).hexdigest()
