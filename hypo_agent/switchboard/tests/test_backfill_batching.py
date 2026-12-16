"""断线补收：积压按原发时间间隔切批；实时路径不变。"""
from datetime import timedelta

import pytest

from hypo_agent.schema import BatchDetail, Content, Place, RawEvent, Sender

# 17:41 恢复时一次到达的 20 条（11-20 观察底稿案 4 的形态）：原发 17:35–17:39，
# 中间 17:36:05→17:37:10、17:38:20→17:39:30 两处停顿超过一分钟。
OFFSETS = [  # 距 17:35:00 的秒数
    0, 12, 30, 41, 58, 65,                                              # 17:35 吐槽
    130, 133, 136, 140, 145, 150, 155, 160, 166, 171, 180, 190, 200,    # 17:37 课程扣分讨论
    270,                                                                # 17:39:30 本人要先出 PDF
]
SPEAKERS = ["c15", "c15", "c15", "o2", "o2", "o2", "c15", "c15", "o2", "c15",
            "owner", "c15", "c15", "o2", "c15", "c15", "c15", "c15", "c15", "owner"]


def raw(i, occurred, place="ta-group"):
    return RawEvent(dedup_key=f"sim_qq:backfill-{place}-{i}", occurred_at=occurred,
        seen_from="assistant", from_self=False, place=Place(id=place, kind="group", title="助教群"),
        sender=Sender(account=SPEAKERS[i % len(SPEAKERS)], display_name="群友"),
        content=[Content(type="text", text=f"第 {i} 条")])


def batches_of(ctx, events):
    return [ctx.store.batches.require(id) for id in dict.fromkeys(e.bat_id for e in events)]


async def drain_open(ctx):
    ctx.clock_offset_s += 10
    await ctx.switchboard.tick()


def backlog(start, place):
    return [raw(i, start + timedelta(seconds=s), place) for i, s in enumerate(OFFSETS)]


@pytest.mark.asyncio
async def test_backlog_of_twenty_is_split_by_original_time(ctx):
    events = await ctx.inbox.accept("sim_qq", backlog(ctx.now() - timedelta(minutes=6), "ta-group"))
    await drain_open(ctx)
    batches = batches_of(ctx, events)
    assert [len(b.event_ids) for b in batches] == [6, 13, 1]
    assert all(b.close_reason != "max_size" for b in batches)
    assert [b.close_reason for b in batches[:2]] == ["backfill_gap", "backfill_gap"]
    by_id = {e.id: e for e in events}
    previous_end = None
    for batch in batches:
        times = sorted(by_id[id].occurred_at for id in batch.event_ids)
        # 每批内部原发时间连续：相邻间隔都不超过切分间隔；批与批之间隔开超过间隔
        assert all((b - a).total_seconds() <= 60 for a, b in zip(times, times[1:]))
        if previous_end:
            assert (times[0] - previous_end).total_seconds() > 60
        previous_end = times[-1]
    closes = [j for b in batches for j in ctx.store.journal.list(trace_id=b.id, module="B5", limit=None)
              if j.summary == "批次关闭"]
    details = [BatchDetail.model_validate(j.detail) for j in closes]
    assert len(details) == 3
    assert all(d.backfill and d.backfill_gap_s == 60 and d.backfill_max_lag_s > 60 for d in details)
    assert all(ctx.switchboard.is_backfill(b) for b in batches)


@pytest.mark.asyncio
async def test_continuous_backlog_still_respects_max_size(ctx):
    start = ctx.now() - timedelta(minutes=10)
    raws = [raw(i, start + timedelta(seconds=5 * i), "busy") for i in range(25)]
    events = await ctx.inbox.accept("sim_qq", raws)
    await drain_open(ctx)
    batches = batches_of(ctx, events)
    assert [len(b.event_ids) for b in batches] == [20, 5]
    assert batches[0].close_reason == "max_size"


@pytest.mark.asyncio
async def test_gap_threshold_is_configurable(ctx):
    ctx.config.current.routing.backfill.gap_s = 300
    events = await ctx.inbox.accept("sim_qq", backlog(ctx.now() - timedelta(minutes=6), "wide"))
    await drain_open(ctx)
    assert [len(b.event_ids) for b in batches_of(ctx, events)] == [20]


@pytest.mark.asyncio
async def test_gap_never_below_rhythm_window(ctx):
    ctx.config.current.routing.backfill.gap_s = 1
    ctx.config.current.routing.rhythm.window_s = 120
    events = await ctx.inbox.accept("sim_qq", backlog(ctx.now() - timedelta(minutes=6), "slow"))
    await drain_open(ctx)
    assert [len(b.event_ids) for b in batches_of(ctx, events)] == [20]


@pytest.mark.asyncio
async def test_backfill_switch_off_keeps_old_behaviour(ctx):
    ctx.config.current.routing.backfill.enabled = False
    events = await ctx.inbox.accept("sim_qq", backlog(ctx.now() - timedelta(minutes=6), "off"))
    batches = batches_of(ctx, events)
    assert [len(b.event_ids) for b in batches] == [20] and batches[0].close_reason == "max_size"
    detail = BatchDetail.model_validate(ctx.switchboard.batch_detail(batches[0]))
    assert detail.backfill is False


@pytest.mark.asyncio
async def test_realtime_messages_batch_as_before(ctx):
    # 实时：原发≈收到，同一窗口内连发仍攒成一批，满 20 条照旧关闭。
    events = []
    for i in range(22):
        events += await ctx.inbox.accept("sim_qq", [raw(i, ctx.now(), "live")])
        ctx.clock_offset_s += .02
    batches = batches_of(ctx, events)
    assert [len(b.event_ids) for b in batches] == [20, 2]
    assert batches[0].close_reason == "max_size"
    detail = BatchDetail.model_validate(ctx.switchboard.batch_detail(batches[0]))
    assert detail.backfill is False and detail.backfill_max_lag_s is None
    # 实时消息隔开超过窗口时照旧按窗口关闭，不是补收切分。
    ctx.clock_offset_s += 2
    later = await ctx.inbox.accept("sim_qq", [raw(99, ctx.now(), "live")])
    assert ctx.store.batches.require(batches[1].id).close_reason == "window"
    assert later[0].bat_id != batches[1].id


@pytest.mark.asyncio
async def test_realtime_after_backlog_opens_new_batch(ctx):
    start = ctx.now() - timedelta(minutes=6)
    old = await ctx.inbox.accept("sim_qq", [raw(0, start, "mix"), raw(1, start + timedelta(seconds=20), "mix")])
    live = await ctx.inbox.accept("sim_qq", [raw(2, ctx.now(), "mix")])
    assert old[0].bat_id == old[1].bat_id != live[0].bat_id
    assert ctx.store.batches.require(old[0].bat_id).close_reason == "backfill_gap"


@pytest.mark.asyncio
async def test_out_of_order_backlog_is_sorted_before_splitting(ctx):
    start = ctx.now() - timedelta(minutes=6)
    raws = backlog(start, "shuffled")
    order = [19, 3, 7, 0, 12, 5, 1, 18, 6, 2, 15, 4, 9, 11, 8, 17, 10, 13, 16, 14]
    events = await ctx.inbox.accept("sim_qq", [raws[i] for i in order])
    # 返回顺序仍与推送顺序一致
    assert [e.dedup_key for e in events] == [raws[i].dedup_key for i in order]
    await drain_open(ctx)
    batches = sorted(batches_of(ctx, events), key=lambda b: b.opened_at)
    assert [len(b.event_ids) for b in batches] == [6, 13, 1]
    by_id = {e.id: e for e in events}
    for batch in batches:
        times = sorted(by_id[id].occurred_at for id in batch.event_ids)
        assert all((b - a).total_seconds() <= 60 for a, b in zip(times, times[1:]))


@pytest.mark.asyncio
async def test_backlog_crossing_lag_boundary_stays_continuous(ctx):
    # 最早几条超过 lag（积压），后几条在 lag 内（近乎实时）；原发连续，不应在边界处切开。
    now = ctx.now()
    raws = [raw(i, now - timedelta(seconds=s), "edge") for i, s in enumerate((150, 120, 95, 70, 50, 30, 10))]
    events = await ctx.inbox.accept("sim_qq", raws)
    await drain_open(ctx)
    batches = batches_of(ctx, events)
    assert [len(b.event_ids) for b in batches] == [7]
    detail = BatchDetail.model_validate(ctx.switchboard.batch_detail(batches[0]))
    assert detail.backfill and detail.backfill_max_lag_s >= 150


@pytest.mark.asyncio
async def test_realtime_push_keeps_order(ctx):
    now = ctx.now()
    raws = [raw(i, now - timedelta(seconds=s), "rt") for i, s in enumerate((1, 3, 2))]
    events = await ctx.inbox.accept("sim_qq", raws)
    batch = ctx.store.batches.require(events[0].bat_id)
    assert batch.event_ids == [e.id for e in events]


@pytest.mark.asyncio
async def test_second_push_out_of_order_joins_by_adjacent_message(ctx):
    # 第一次推送：原发 0–200 秒、相邻都不超过 60 秒的积压，攒在一个开着的批里。
    start = ctx.now() - timedelta(minutes=10)
    first = await ctx.inbox.accept("sim_qq", [raw(i, start + timedelta(seconds=s), "two-push")
                                               for i, s in enumerate((0, 30, 60, 90, 120, 150, 180, 200))])
    main = ctx.store.batches.require(first[0].bat_id)
    assert main.status == "open" and len(main.event_ids) == 8
    # 第二次推送：原发落在批中间（40 秒）。和最晚一条（200 秒）比会误切；和相邻的 30/60 秒比应并入。
    middle, = await ctx.inbox.accept("sim_qq", [raw(20, start + timedelta(seconds=40), "two-push")])
    assert middle.bat_id == main.id
    main = ctx.store.batches.require(main.id)
    assert main.status == "open" and len(main.event_ids) == 9
    # 第三次推送：原发比整批早 5 分钟。不能关掉当前批，另开一批并标 backfill。
    early, = await ctx.inbox.accept("sim_qq", [raw(21, start - timedelta(minutes=5), "two-push")])
    assert early.bat_id != main.id and ctx.store.batches.require(main.id).status == "open"
    inserted = ctx.store.batches.require(early.bat_id)
    assert ctx.switchboard.is_insert(inserted) and ctx.switchboard.is_backfill(inserted)
    # 与插入批相邻的下一条迟到消息并入插入批。
    near, = await ctx.inbox.accept("sim_qq", [raw(22, start - timedelta(minutes=5) + timedelta(seconds=20), "two-push")])
    assert near.bat_id == inserted.id
    await drain_open(ctx)
    detail = BatchDetail.model_validate(ctx.switchboard.batch_detail(ctx.store.batches.require(inserted.id)))
    assert detail.backfill and detail.backfill_insert


@pytest.mark.asyncio
async def test_late_message_between_closed_batches_after_restart_leaves_old_batches_alone(ctx):
    from hypo_agent.switchboard import build
    start = ctx.now() - timedelta(minutes=10)
    events = await ctx.inbox.accept("sim_qq", backlog(start, "restart"))
    await drain_open(ctx)
    old = batches_of(ctx, events)
    assert [len(b.event_ids) for b in old] == [6, 13, 1] and all(b.status != "open" for b in old)
    before = [b.model_dump() for b in old]
    # 进程重启：新的分流器只靠存盘状态。迟到消息原发落在前两批之间（17:36:30）。
    ctx.switchboard = build(ctx)
    late, = await ctx.inbox.accept("sim_qq", [raw(30, start + timedelta(seconds=95), "restart")])
    assert late.bat_id not in {b.id for b in old}
    assert [ctx.store.batches.require(b.id).model_dump() for b in old] == before
    inserted = ctx.store.batches.require(late.bat_id)
    ctx.switchboard = build(ctx)  # 再重启一次，插入标记仍在
    assert ctx.switchboard.is_insert(inserted) and ctx.switchboard.is_backfill(inserted)
    await drain_open(ctx)
    closed = ctx.store.batches.require(inserted.id)
    assert closed.status != "open" and closed.event_ids == [late.id]
    # 之后的实时消息照常进普通批，不并入插入批。
    live, = await ctx.inbox.accept("sim_qq", [raw(31, ctx.now(), "restart")])
    assert live.bat_id != inserted.id and not ctx.switchboard.is_insert(ctx.store.batches.require(live.bat_id))
