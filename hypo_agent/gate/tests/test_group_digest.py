"""晚间汇总分群小节：只给 attention=digest 的群，用已有判断结果摘句，受 dry_run 约束。"""
from types import SimpleNamespace

import pytest

from hypo_agent.gate import group_digest
from hypo_agent.schema import ActionScore, Matter
from hypo_agent.switchboard.state import initial_tags
from hypo_agent.switchboard.tests.helpers import accept

PLACE = "sim_qq:media-group"


def place_fields(ctx, monkeypatch, mapping):
    """给场所临时加上 B 线才落地的字段（digest、watch_topics 等），全部按 getattr 读取。"""
    real = ctx.store.places.list

    def listed(**kwargs):
        rows = {p.place_key: p.model_dump() for p in real(**kwargs)}
        for key in mapping:
            rows.setdefault(key, {"place_key": key, "title": f"群{key[-5:]}", "kind": "group"})
        return [SimpleNamespace(**{**data, **mapping.get(key, {})}) for key, data in rows.items()]
    monkeypatch.setattr(ctx.store.places, "list", listed)


def attention_of(ctx, monkeypatch, mapping):
    place_fields(ctx, monkeypatch, {k: {"attention": v} for k, v in mapping.items()})


async def message(ctx, text, account="junior-qq", place="media-group", category="chat", action=None, kind="group"):
    batch = await accept(ctx, text=text, place=place, account=account, kind=kind)
    event = ctx.store.events.require(batch.event_ids[-1])
    batch.tags = initial_tags(ctx, event)
    batch.tags.matter = Matter(category=category, about_owner=.2, needs_action=.1, urgent=0)
    if action:
        batch.tags.actions = {action: ActionScore(probability=.9, threshold=.5, met=True, suggested=True)}
    batch.status = "done"
    ctx.store.batches.put(batch)
    return batch


async def seed(ctx):
    await message(ctx, "哈哈哈")
    await message(ctx, "今天天气不错", account="visitor-qq")
    await message(ctx, "公众号这周的选题大家怎么看", account="visitor-qq")
    await message(ctx, "谁能帮我看下这份合同？", category="question", action="follow_up")
    await message(ctx, "别的群的事", place="other-group", category="task", action="record_todo")
    await message(ctx, "折叠群的任务", place="folded-group", category="task", action="record_todo")


@pytest.mark.asyncio
async def test_digest_group_section_uses_existing_judgements(ctx, monkeypatch):
    attention_of(ctx, monkeypatch, {PLACE: "digest", "sim_qq:folded-group": "folded"})
    await seed(ctx)
    groups = group_digest.groups(ctx)
    assert [g.place_key for g in groups] == [PLACE]
    g, = groups
    assert g.message_count == 4
    assert len(g.highlights) == 2
    assert g.highlights[1].endswith("谁能帮我看下这份合同？")
    assert g.highlights[0].endswith("公众号这周的选题大家怎么看")
    assert len(g.points) == 1 and g.points[0].startswith("活跃：")
    assert not any("哈哈" in h for h in g.highlights)


@pytest.mark.asyncio
async def test_nightly_digest_includes_group_section_and_stays_dry_run(ctx, monkeypatch, adapter_mock):
    ctx.config.current.gate.dry_run = True
    attention_of(ctx, monkeypatch, {PLACE: "digest", "sim_qq:folded-group": "folded"})
    await seed(ctx)
    result = await ctx.gate.flush_digest("digest-test")
    assert result and result.status == "dry_run"
    text = result.content[0].text
    assert "分群小结" in text and "（4 条）" in text and "合同" in text
    assert "活跃：" not in text and "建议：" not in text and "未登记" not in text
    assert "值得看：" not in text
    assert "折叠群" not in text and "别的群" not in text
    assert not adapter_mock.sent
    from hypo_agent.console.actions import digest
    preview = digest(ctx)
    assert [g.place_key for g in preview.groups] == [PLACE] and "分群小结" in preview.text


@pytest.mark.asyncio
async def test_no_digest_places_keeps_old_behaviour(ctx):
    await seed(ctx)
    assert group_digest.groups(ctx) == []
    assert await ctx.gate.flush_digest("digest-test") is None


@pytest.mark.asyncio
async def test_digest_flag_selects_groups_only(ctx, monkeypatch):
    place_fields(ctx, monkeypatch, {PLACE: {"digest": True, "attention": "watch"},
                                    "sim_qq:dm": {"digest": True, "kind": "direct"}})
    await seed(ctx)
    await message(ctx, "私聊也问一下合同", place="dm", kind="direct", category="question", action="follow_up")
    assert [g.place_key for g in group_digest.groups(ctx)] == [PLACE]


@pytest.mark.asyncio
async def test_day_counts_by_original_time(ctx, monkeypatch):
    from datetime import timedelta
    from hypo_agent.schema import Content, Place, RawEvent, Sender
    place_fields(ctx, monkeypatch, {PLACE: {"digest": True}})
    await seed(ctx)
    yesterday = group_digest.day_start(ctx) - timedelta(minutes=5)
    await ctx.inbox.accept("sim_qq", [RawEvent(dedup_key="sim_qq:late", occurred_at=yesterday,
        seen_from="assistant", from_self=False, place=Place(id="media-group", kind="group", title="交流群"),
        sender=Sender(account="visitor-qq", display_name="群友"), content=[Content(type="text", text="昨晚的公众号选题")])])
    g, = group_digest.groups(ctx)
    assert g.message_count == 4 and not any("昨晚" in h for h in g.highlights)


@pytest.mark.asyncio
async def test_watch_topics_cite_the_matching_message_and_add_hint(ctx, monkeypatch):
    from hypo_agent.schema import Content, Place, RawEvent, Sender
    hint = "相关内容可以分享给丁哥他们"
    place_fields(ctx, monkeypatch, {"sim_qq:3dgs": {"digest": True, "watch_topics": ["3DGS", "高斯泼溅"],
                                                     "digest_hint": hint}})
    now = ctx.now()

    def raw(i, text):
        return RawEvent(dedup_key=f"sim_qq:g{i}", occurred_at=now, seen_from="assistant", from_self=False,
            place=Place(id="3dgs", kind="group", title="3DGS 群"), sender=Sender(account="visitor-qq", display_name="群友"),
            content=[Content(type="text", text=text)])
    # 一批两条：命中主题的是第一条；判断器给了动作建议的是整批（挂在最后一条）
    events = await ctx.inbox.accept("sim_qq", [raw(1, "新出的 3dgs 压缩论文"), raw(2, "大家周末去哪玩")])
    batch = ctx.store.batches.require(events[0].bat_id)
    ctx.switchboard.close(batch, "window")
    batch = ctx.store.batches.require(batch.id)
    batch.tags = initial_tags(ctx, events[-1])
    batch.tags.actions = {"record_todo": ActionScore(probability=.9, threshold=.5, met=True, suggested=True)}
    ctx.store.batches.put(batch)
    later = await ctx.inbox.accept("sim_qq", [raw(3, "今天吃什么")])
    g, = group_digest.groups(ctx)
    assert g.message_count == 3
    assert len(g.highlights) == 1 and g.highlights[0].endswith("：新出的 3dgs 压缩论文")
    assert g.evt_ids == [events[0].id] and g.bat_ids == [events[0].bat_id]
    assert g.hint == hint and group_digest.render([g]).endswith(f"\n  关注点：{hint}")
    assert group_digest.render([g]).startswith("3DGS 群（3 条）：") and "新出的 3dgs 压缩论文" in group_digest.render([g])
    assert later


@pytest.mark.asyncio
@pytest.mark.parametrize(("topics", "hint"), [([], "分享给丁哥"), (["未命中主题"], "")])
async def test_hint_without_topics_or_hit(ctx, monkeypatch, topics, hint):
    place_fields(ctx, monkeypatch, {PLACE: {"digest": True, "digest_hint": "分享给丁哥", "watch_topics": topics}})
    await seed(ctx)
    g, = group_digest.groups(ctx)
    assert g.hint == hint


@pytest.mark.asyncio
async def test_digest_id_fixed_per_trigger_with_snapshot(ctx, monkeypatch):
    ctx.config.current.gate.dry_run = True
    place_fields(ctx, monkeypatch, {PLACE: {"digest": True}})
    await seed(ctx)
    first = await ctx.gate.flush_digest("bat_trigger_1")
    await message(ctx, "又一条公众号选题")
    again = await ctx.gate.flush_digest("bat_trigger_1")
    assert again.id == first.id and again.content == first.content
    snapshot = ctx.gate.meta_get("gate:digest_groups:" + first.id)
    assert snapshot[0]["place_key"] == PLACE and snapshot[0]["message_count"] == 4
    other = await ctx.gate.flush_digest("bat_trigger_2")
    assert other.id != first.id


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_replayed_trigger_after_deferred_settled_dispatches_once(ctx, monkeypatch, adapter_mock, dry_run):
    """同一触发首次含分群小节和 deferred；发送/演习后 deferred 已结算，B4 完成前中断，再重放。"""
    ctx.config.current.gate.dry_run = dry_run
    place_fields(ctx, monkeypatch, {PLACE: {"digest": True}})
    await seed(ctx)
    pending = await ctx.gate.notify_owner("nightly", "晚上再说的记录", topic="项目")
    assert ctx.store.sends.require(pending.id).status == "deferred"
    calls = []
    real = ctx.gate.dispatch

    async def counted(request):
        calls.append(request.id)
        return await real(request)
    monkeypatch.setattr(ctx.gate, "dispatch", counted)
    first = await ctx.gate.flush_digest("bat_timer_crash")
    assert first.status == ("dry_run" if dry_run else "sent")
    assert ctx.store.sends.require(pending.id).status != "deferred"
    # 进程中断后重放同一个 timer 批：不需要新消息，也不能再生成新编号、再派一次。
    again = await ctx.gate.flush_digest("bat_timer_crash")
    assert calls == [first.id] and again.id == first.id and again.content == first.content
    digests = [s for s in ctx.store.sends.list(limit=None) if s.id.startswith("snd_digest_")]
    assert [s.id for s in digests] == [first.id]


def test_render_skips_quiet_groups_and_clean_quote_drops_system_messages():
    from hypo_agent.schema import DigestGroup
    quiet = DigestGroup(place_key="a", title="闲聊群", message_count=9, highlights=[], points=["活跃：甲 9"], hint="跳过废话")
    busy = DigestGroup(place_key="b", title="课程群", message_count=3, highlights=["老师找你：明天交作业"],
                       points=["活跃：老师 3"], hint="低成本捞干货")
    assert group_digest.render([quiet, busy]) == "课程群（3 条）：老师找你：明天交作业\n  关注点：低成本捞干货"
    assert group_digest.render([quiet]) == ""
    assert group_digest.clean_quote('10000000005@chatroom: <sysmsg type="sysmsg">') == ""
    assert group_digest.clean_quote("[图片] [附件暂未就绪，可按消息编号补查]") == ""
    assert group_digest.clean_quote("看这个 [图片]") == "看这个"


@pytest.mark.asyncio
async def test_every_worthwhile_message_is_kept_with_its_full_quote(ctx, monkeypatch):
    attention_of(ctx, monkeypatch, {PLACE: "digest"})
    long = "下周三下午两点在信息楼开组会，请每个人准备十分钟的进展汇报并把幻灯片提前发到群文件里，逾期就排到最后"
    for index in range(5):
        await message(ctx, f"第{index}件事：{long}", category="task", action="record_todo")
    g, = group_digest.groups(ctx)
    assert len(g.highlights) == 5
    assert all(h.endswith(long) for h in g.highlights)
