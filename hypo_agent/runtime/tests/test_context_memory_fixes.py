"""Regression tests for the missing-context bugs: event-less notes, session rebuilds,
truncated deltas, premature watermark advance, and the cross-line situation summary."""
import json
from datetime import timedelta

from hypo_agent.runtime.context_inject import (
    GENERATION_PREFIX, confirm_context, load_snapshot, prepare_context, reset_on_generation_change,
)
from hypo_agent.runtime.situation import recent_situation
from hypo_agent.schema import (
    Content, Delivery, Event, Label, Place, PlaceTarget, SendContent, SendRequest, Sender, Task, new_id,
)

WECHAT = "sim_wechat:owner-direct"
GROUP = "sim_qq:project-group"


def record_event(ctx, place, text, at, *, account="teacher-wx", kind=None):
    channel, room = place.split(":", 1)
    return ctx.store.events.put(Event(
        id=new_id("evt"), kind="message", dedup_key=f"{channel}:{new_id('evt')}", channel_id=channel,
        place=Place(id=room, kind=kind or ("group" if place == GROUP else "direct"), title=room),
        sender=Sender(account=account, display_name="测试发言人"), seen_from="assistant", from_self=False,
        content=[Content(type="text", text=text)], bat_id=new_id("bat"), occurred_at=at, received_at=at))


def record_send(ctx, node, place, text, at, *, labels=(), dlv_id=None):
    request = SendRequest(id=new_id("snd"), trace_id="test", from_node=node.id, dlv_id=dlv_id or new_id("dlv"),
                          status="sent", kind="say", target=PlaceTarget(place=place),
                          content=[SendContent(type="text", text=text)], content_hash=text,
                          channel_message_id=new_id("evt"), labels=list(labels))
    ctx.store.set_send_route(request.id, place)
    entry = ctx.entry(request.trace_id, "A4", "send", "测试", refs={"snd_id": request.id}).model_copy(update={"at": at})
    return ctx.store.sends.put(request, entry)


def worker_task(ctx, node, origin, title, *, status="running"):
    task = ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=origin.trace_id, owner_node=node.id, title=title,
                                    brief=title, status=status, updated_at=ctx.now()))
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)",
                         (f"worker:meta:{task.id}", json.dumps({"origin_dlv_id": origin.id})))
    return task


async def test_worker_report_without_events_gets_original_question_and_later_correction(ctx):
    director = ctx.nodes.director()
    at = ctx.now() - timedelta(minutes=10)
    question = record_event(ctx, GROUP, "帮我查一下周五实验室的服务器为什么连不上", at)
    origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=director.id,
        events=[question], expect="reply", reply_place=GROUP, status="finished"))
    task = worker_task(ctx, director, origin, "排查服务器连不上")
    correction = record_event(ctx, GROUP, "更正：不是周五，是周四那台 gpu3", at + timedelta(minutes=3))
    report = Delivery(id=f"dlv_worker_{task.id}", trace_id=task.trace_id, node_id=director.id, events=[],
                      expect="note", origin_dlv_id=origin.id, reply_place=GROUP,
                      facts={"type": "worker_report", "tsk_id": task.id})

    prepare_context(ctx, director, report, "ref-report")

    context = report.context
    assert context is not None
    assert [message.evt_id for message in context.origin_messages] == [question.id]
    assert correction.id in [message.evt_id for message in context.later_messages]


async def test_worker_report_without_reply_place_finds_anchor_through_task_meta(ctx):
    director = ctx.nodes.director()
    at = ctx.now() - timedelta(minutes=5)
    question = record_event(ctx, WECHAT, "帮我看一下论文图三的数据对不对", at)
    origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=director.id,
        events=[question], expect="reply", reply_place=WECHAT, status="finished"))
    task = worker_task(ctx, director, origin, "核对图三数据")
    report = Delivery(id=f"dlv_worker_{task.id}", trace_id=task.trace_id, node_id=director.id, events=[],
                      expect="note", facts={"type": "worker_report", "tsk_id": task.id})
    prepare_context(ctx, director, report, "ref-meta")
    assert [message.evt_id for message in report.context.origin_messages] == [question.id]


async def test_generation_change_clears_watermarks_so_next_context_is_a_full_window(ctx):
    director = ctx.nodes.director()
    ref = "ref-generation"
    at = ctx.now() - timedelta(minutes=5)
    earlier = record_event(ctx, WECHAT, "上午说好的方案 A", at)
    first_event = record_event(ctx, WECHAT, "第一轮", at + timedelta(seconds=10))
    first = Delivery(id=new_id("dlv"), trace_id=first_event.bat_id, node_id=director.id, events=[first_event],
                     expect="reply", reply_place=WECHAT)

    class Host:
        generation = 1

        async def warm(self, _ref):
            return self.generation

    host = Host()
    assert await reset_on_generation_change(ctx, host, director, first, ref) == 1
    prepare_context(ctx, director, first, ref)
    assert first.context.mode == "window"
    confirm_context(ctx.store, first.id, ref)
    assert ctx.store.context_watermark(ref, WECHAT) is not None

    second_event = record_event(ctx, WECHAT, "按刚才说的办", at + timedelta(seconds=20))
    second = Delivery(id=new_id("dlv"), trace_id=second_event.bat_id, node_id=director.id,
                      events=[second_event], expect="reply", reply_place=WECHAT)
    host.generation = 2  # The host silently started a fresh ACP conversation under the same ref.
    assert await reset_on_generation_change(ctx, host, director, second, ref) == 2
    assert ctx.store.context_watermark(ref, WECHAT) is None
    prepare_context(ctx, director, second, ref)
    assert second.context.mode == "window"
    assert earlier.id in [message.evt_id for message in second.context.recent_messages]
    assert ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (GENERATION_PREFIX + ref,)).fetchone()[0] == "2"
    entry = next(e for e in ctx.store.journal.list(trace_id=second.trace_id)
                 if e.detail.get("reason") == "session_generation_changed")
    assert entry.detail["previous_generation"] == 1 and entry.detail["generation"] == 2


def _turn(ctx, director, ref, text, at):
    event = record_event(ctx, WECHAT, text, at)
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="reply", reply_place=WECHAT)
    prepare_context(ctx, director, delivery, ref)
    confirm_context(ctx.store, delivery.id, ref)
    return delivery


async def test_truncated_delta_keeps_skipped_unread_messages_for_the_next_turn(ctx):
    director = ctx.nodes.director()
    cfg = ctx.config.current.runtime
    ref = "ref-delta-hold"
    at = ctx.now() - timedelta(minutes=30)
    _turn(ctx, director, ref, "开头", at)
    unread = [record_event(ctx, WECHAT, f"中间讨论第 {i} 条", at + timedelta(minutes=1, seconds=i))
              for i in range(10)]
    cfg.context_delta_max_messages = 3
    second = _turn(ctx, director, ref, "那就这么定了？", at + timedelta(minutes=5))
    shown = [message.evt_id for message in second.context.recent_messages]
    # The oldest unread rows are shown first in time order, plus the newest one for the current topic.
    assert second.context.mode == "delta"
    assert shown == [unread[0].id, unread[1].id, unread[9].id]
    assert "7 条未读" in second.context.omitted_summary
    assert len(second.context.model_dump_json()) <= cfg.context_max_chars

    third = _turn(ctx, director, ref, "继续", at + timedelta(minutes=6))
    assert [message.evt_id for message in third.context.recent_messages][:2] == [unread[2].id, unread[3].id]


async def test_backlog_larger_than_seen_key_cap_is_fully_reachable(ctx):
    director = ctx.nodes.director()
    cfg = ctx.config.current.runtime
    ref = "ref-big-backlog"
    at = ctx.now() - timedelta(hours=5)
    _turn(ctx, director, ref, "开头", at)
    backlog = [record_event(ctx, WECHAT, f"积压 {i}", at + timedelta(seconds=10 + i)) for i in range(310)]
    cfg.context_delta_max_messages = 12
    seen = set()
    for turn in range(80):
        delivery = _turn(ctx, director, ref, f"第 {turn} 轮", at + timedelta(seconds=400 + turn))
        seen.update(message.evt_id for message in (delivery.context.recent_messages if delivery.context else ()))
        if {event.id for event in backlog} <= seen:
            break
    assert {event.id for event in backlog} <= seen, f"unreachable: {len({e.id for e in backlog} - seen)}"


async def test_failed_turn_does_not_advance_context_watermark(ctx, monkeypatch):
    director = ctx.nodes.director()
    monkeypatch.setattr(ctx.runtime.backend, "script",
                        lambda *_: [{"type": "error", "data": {"reason": "inference_failed"}}])
    at = ctx.now() - timedelta(minutes=2)
    record_event(ctx, WECHAT, "之前的原话", at)
    event = record_event(ctx, WECHAT, "这条处理失败了", at + timedelta(seconds=5))
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="reply", reply_place=WECHAT)
    await ctx.runtime.deliver(delivery)
    await ctx.runtime.workers[director.id]
    assert ctx.store.deliveries.require(delivery.id).status == "failed"
    ref = ctx.store.nodes.require(director.id).session_ref
    assert ctx.store.context_watermark(ref, WECHAT) is None
    assert load_snapshot(ctx.store, delivery.id)["advances"]


async def test_finished_turn_advances_context_watermark(ctx, monkeypatch):
    director = ctx.nodes.director()
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    event = record_event(ctx, WECHAT, "收到", ctx.now() - timedelta(seconds=5))
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="note", reply_place=WECHAT)
    await ctx.runtime.deliver(delivery)
    await ctx.runtime.workers[director.id]
    ref = ctx.store.nodes.require(director.id).session_ref
    assert ctx.store.context_watermark(ref, WECHAT).at == event.occurred_at


async def test_recent_situation_owner_sees_all_lines_group_sees_only_its_own(ctx):
    director = ctx.nodes.director()
    at = ctx.now() - timedelta(minutes=20)
    owner_question = record_event(ctx, WECHAT, "帮我约下周的牙医", at, account="owner-wx")
    owner_origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=owner_question.bat_id,
        node_id=director.id, events=[owner_question], expect="reply", reply_place=WECHAT, status="finished"))
    worker_task(ctx, director, owner_origin, "预约牙医（私事）")
    group_question = record_event(ctx, GROUP, "服务器能修吗", at)
    group_origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=group_question.bat_id,
        node_id=director.id, events=[group_question], expect="reply", reply_place=GROUP, status="finished"))
    worker_task(ctx, director, group_origin, "修复项目服务器")
    other_group = "sim_qq:other-group"
    record_send(ctx, director, other_group, "另一个群：明天交报告", at + timedelta(minutes=5))
    record_send(ctx, director, GROUP, "本群：我已经派人去查服务器了", at + timedelta(minutes=6))
    record_send(ctx, director, GROUP, "账单金额 888", at + timedelta(minutes=7),
                labels=[Label(info_class="readonly_private")])

    owner_view = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id, events=[],
                          expect="reply", reply_place=WECHAT)
    summary, _ = recent_situation(ctx, director, owner_view)
    titles = {task["title"] for task in summary["active_tasks"]}
    assert titles == {"预约牙医（私事）", "修复项目服务器"}
    texts = [reply["text"] for reply in summary["recent_replies"]]
    assert "另一个群：明天交报告" in texts and "本群：我已经派人去查服务器了" in texts

    group_view = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id, events=[],
                          expect="reply", reply_place=GROUP)
    summary, labels = recent_situation(ctx, director, group_view)
    assert summary["scope"] == "仅本会话"
    assert [task["title"] for task in summary["active_tasks"]] == ["修复项目服务器"]
    dumped = json.dumps(summary, ensure_ascii=False)
    assert "牙医" not in dumped and "另一个群" not in dumped and "888" not in dumped
    assert "本群：我已经派人去查服务器了" in dumped
    assert all(label.info_class != "readonly_private" for label in labels)


async def test_recent_situation_reaches_the_delivery_facts(ctx):
    director = ctx.nodes.director()
    at = ctx.now() - timedelta(minutes=3)
    question = record_event(ctx, GROUP, "进度如何", at)
    origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=director.id,
        events=[question], expect="reply", reply_place=GROUP, status="finished"))
    worker_task(ctx, director, origin, "整理组会纪要")
    event = record_event(ctx, GROUP, "纪要好了吗", at + timedelta(minutes=1))
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="reply", reply_place=GROUP)
    prepare_context(ctx, director, delivery, "ref-facts")
    facts = load_snapshot(ctx.store, delivery.id)["delivery_facts"]
    assert facts["recent_situation"]["active_tasks"][0]["title"] == "整理组会纪要"


def test_director_prompt_requires_checking_recent_situation(ctx):
    instructions = ctx.nodes.bootstrap(ctx.nodes.director()).instructions
    assert "facts.recent_situation" in instructions and "context.messages" in instructions
    assert "禁止凭空编造" in instructions


async def test_global_guide_broadcast_to_group_lane_does_not_leak_owner_tasks(ctx):
    """P0: an event-less, place-less note (guide_updated broadcast) on a group lane gets no global view."""
    ctx.config.current.routing.director_lanes = 2
    lane = ctx.nodes.lanes()[0]
    director = ctx.nodes.director()
    at = ctx.now() - timedelta(minutes=5)
    question = record_event(ctx, WECHAT, "帮我约下周的牙医", at, account="owner-wx")
    origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=director.id,
        events=[question], expect="reply", reply_place=WECHAT, status="finished"))
    worker_task(ctx, director, origin, "预约牙医（私事）")
    broadcast = Delivery(id=new_id("dlv"), trace_id="system", node_id=lane.id, events=[], expect="note",
                         facts={"type": "guide_updated", "guide": {"id": "g", "version": 1}})
    summary, labels = recent_situation(ctx, lane, broadcast)
    assert summary is None and labels == []
    prepare_context(ctx, lane, broadcast, "ref-lane-broadcast")
    assert "牙医" not in json.dumps(load_snapshot(ctx.store, broadcast.id), ensure_ascii=False)
    # The primary director's internal work keeps the global view.
    primary_note = broadcast.model_copy(update={"id": new_id("dlv"), "node_id": director.id})
    summary, _ = recent_situation(ctx, director, primary_note)
    assert summary["scope"] == "全部主任线"


async def test_legacy_watermark_without_generation_record_is_reset(ctx):
    director = ctx.nodes.director()
    ref = "ref-legacy"
    at = ctx.now() - timedelta(minutes=5)
    earlier = record_event(ctx, WECHAT, "上午定好的方案", at)
    first = _turn(ctx, director, ref, "第一轮", at + timedelta(seconds=5))
    assert ctx.store.context_watermark(ref, WECHAT) is not None
    assert ctx.store.db.execute("SELECT 1 FROM meta WHERE key=?", (GENERATION_PREFIX + ref,)).fetchone() is None

    class Host:
        async def warm(self, _ref):
            return 3

    event = record_event(ctx, WECHAT, "按刚才说的", at + timedelta(seconds=20))
    second = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                      expect="reply", reply_place=WECHAT)
    await reset_on_generation_change(ctx, Host(), director, second, ref)
    prepare_context(ctx, director, second, ref)
    assert second.context.mode == "window"
    assert earlier.id in [message.evt_id for message in second.context.recent_messages]
    assert first.id


async def test_unanswered_reply_turn_does_not_advance_watermark(ctx, monkeypatch):
    """P1-8: turn_end without a reply makes the delivery failed; the watermark must stay put."""
    director = ctx.nodes.director()
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    event = record_event(ctx, WECHAT, "你在吗，帮我看一下", ctx.now() - timedelta(seconds=5))
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="reply", reply_place=WECHAT)
    await ctx.runtime.deliver(delivery)
    await ctx.runtime.workers[director.id]
    assert ctx.store.deliveries.require(delivery.id).status == "failed"
    ref = ctx.store.nodes.require(director.id).session_ref
    assert ctx.store.context_watermark(ref, WECHAT) is None


async def test_delivery_cancelled_while_warming_is_not_submitted(ctx, monkeypatch):
    """P1-2: a cancel that lands during the host warm-up must not be overwritten by submitted."""
    director = ctx.nodes.director()
    event = record_event(ctx, WECHAT, "算了不用了", ctx.now())
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="note", reply_place=WECHAT)
    submitted = []
    backend = ctx.runtime.backend
    original_submit = backend.submit

    async def warm(ref):
        current = ctx.store.deliveries.require(delivery.id)
        current.status = "cancelled"
        ctx.store.deliveries.put(current)
        return 1

    async def submit(ref, item):
        submitted.append(item.id)
        return await original_submit(ref, item)

    monkeypatch.setattr(backend, "warm", warm, raising=False)
    monkeypatch.setattr(backend, "submit", submit)
    await ctx.runtime.deliver(delivery)
    await ctx.runtime.workers[director.id]
    assert submitted == []
    assert ctx.store.deliveries.require(delivery.id).status == "cancelled"


async def test_slow_poll_across_idle_checkpoint_is_kept_while_host_is_busy(ctx, monkeypatch):
    """A poll that is still waiting at the idle checkpoint is not cancelled while the host is active;
    the same poll then delivers the terminal event."""
    import asyncio
    director = ctx.nodes.director()
    ctx.config.current.runtime.delivery_timeout_s = 0.3
    backend = ctx.runtime.backend
    monkeypatch.setattr(backend, "script", lambda *_: [])
    checks, polls, cancelled = [], [], []
    original_consume = ctx.runtime._consume

    async def consume(ref, node_id):
        polls.append(ref)
        if len(polls) == 1:
            try:
                await asyncio.sleep(0.8)  # slow host round trip straddling two idle checkpoints
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
        return await original_consume(ref, node_id)

    async def status_detail(ref, health=False):
        checks.append(ref)
        return {"status": "busy", "idle_ms": 10, "context_usage": None}

    monkeypatch.setattr(ctx.runtime, "_consume", consume)
    monkeypatch.setattr(backend, "status_detail", status_detail, raising=False)
    event = record_event(ctx, WECHAT, "收到", ctx.now())
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="note", reply_place=WECHAT)
    await ctx.runtime.deliver(delivery)
    await asyncio.wait_for(ctx.runtime.workers[director.id], timeout=5)
    assert checks, "host activity was never consulted at the idle checkpoint"
    assert not cancelled, "the in-flight poll was cancelled at the idle checkpoint"
    assert ctx.store.deliveries.require(delivery.id).status == "finished"


async def test_silent_host_still_fails_at_the_idle_deadline(ctx, monkeypatch):
    import asyncio
    director = ctx.nodes.director()
    ctx.config.current.runtime.delivery_timeout_s = 0.2
    backend = ctx.runtime.backend
    monkeypatch.setattr(backend, "script", lambda *_: [])

    async def consume(ref, node_id):
        await asyncio.sleep(30)
        return 0

    async def status_detail(ref, health=False):
        return {"status": "busy", "idle_ms": 60_000, "context_usage": None}

    monkeypatch.setattr(ctx.runtime, "_consume", consume)
    monkeypatch.setattr(backend, "status_detail", status_detail, raising=False)
    event = record_event(ctx, WECHAT, "收到", ctx.now())
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=director.id, events=[event],
                        expect="note", reply_place=WECHAT)
    await ctx.runtime.deliver(delivery)
    await asyncio.wait_for(ctx.runtime.workers[director.id], timeout=5)
    current = ctx.store.deliveries.require(delivery.id)
    assert current.status == "failed" and current.last_error.code == "timeout"


async def test_situation_summary_does_not_load_every_send_in_the_window(ctx, monkeypatch):
    """P1-14: thousands of sends in the window must not all be parsed to build eight rows."""
    from hypo_agent.schema import SendRequest
    director = ctx.nodes.director()
    at = ctx.now() - timedelta(minutes=30)
    with ctx.store.transaction():
        for index in range(3000):
            record_send(ctx, director, GROUP, f"群里第 {index} 条回复", at + timedelta(seconds=index % 1700))
    parsed = []
    original = SendRequest.model_validate_json.__func__

    def counting(cls, *args, **kwargs):
        parsed.append(1)
        return original(cls, *args, **kwargs)

    monkeypatch.setattr(SendRequest, "model_validate_json", classmethod(counting))
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id, events=[],
                        expect="reply", reply_place=WECHAT)
    summary, _ = recent_situation(ctx, director, delivery)
    assert len(summary["recent_replies"]) == 8
    assert len(parsed) <= 128, f"parsed {len(parsed)} sends"


async def test_single_delta_slot_shows_the_oldest_unread_first(ctx):
    director = ctx.nodes.director()
    cfg = ctx.config.current.runtime
    ref = "ref-one-slot"
    at = ctx.now() - timedelta(minutes=30)
    _turn(ctx, director, ref, "开头", at)
    unread = [record_event(ctx, WECHAT, f"未读 {i}", at + timedelta(minutes=1, seconds=i)) for i in range(4)]
    cfg.context_delta_max_messages = 1
    seen = []
    for turn in range(6):
        delivery = _turn(ctx, director, ref, f"第 {turn} 轮", at + timedelta(minutes=5, seconds=turn))
        seen.extend(message.evt_id for message in (delivery.context.recent_messages if delivery.context else ()))
    assert seen[:4] == [event.id for event in unread]


async def test_floor_holds_when_no_unread_row_fits(ctx):
    director = ctx.nodes.director()
    cfg = ctx.config.current.runtime
    ref = "ref-no-room"
    at = ctx.now() - timedelta(minutes=30)
    _turn(ctx, director, ref, "开头", at)
    before = ctx.store.context_watermark(ref, WECHAT).at
    record_event(ctx, WECHAT, "很长的未读" * 200, at + timedelta(minutes=1))
    cfg.context_delta_max_messages = 1
    cfg.context_item_max_chars = 4000
    cfg.context_max_chars = 300
    _turn(ctx, director, ref, "现在", at + timedelta(minutes=2))
    assert ctx.store.context_watermark(ref, WECHAT).at == before


async def test_situation_includes_an_old_send_that_was_just_recovered(ctx):
    """A send inserted long ago but confirmed now is ordered by its real send time, not by insertion."""
    director = ctx.nodes.director()
    now = ctx.now()
    recovered = record_send(ctx, director, GROUP, "早先提交、刚刚核实送达的通知", now - timedelta(minutes=1))
    with ctx.store.transaction():
        for index in range(700):  # many later-inserted sends that went out earlier
            record_send(ctx, director, GROUP, f"较早的回复 {index}", now - timedelta(minutes=100))
    ctx.store.journal.put(ctx.entry("test", "A4", "send", "恢复核实", refs={"snd_id": recovered.id}))
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id, events=[],
                        expect="reply", reply_place=WECHAT)
    summary, _ = recent_situation(ctx, director, delivery)
    assert summary["recent_replies"][0]["text"] == "早先提交、刚刚核实送达的通知"


async def test_situation_reads_active_tasks_in_bounded_pages(ctx, monkeypatch):
    director = ctx.nodes.director()
    with ctx.store.transaction():
        for index in range(1500):
            ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=new_id("bat"), owner_node=director.id,
                                     title=f"任务 {index}", brief="x", status="running",
                                     updated_at=ctx.now() - timedelta(seconds=index)))
    parsed = []
    original = Task.model_validate_json.__func__

    def counting(cls, *args, **kwargs):
        parsed.append(1)
        return original(cls, *args, **kwargs)

    monkeypatch.setattr(Task, "model_validate_json", classmethod(counting))
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=director.id, events=[],
                        expect="reply", reply_place=WECHAT)
    summary, _ = recent_situation(ctx, director, delivery)
    assert [task["title"] for task in summary["active_tasks"]][:2] == ["任务 0", "任务 1"]
    assert len(parsed) <= 128, f"parsed {len(parsed)} tasks"
