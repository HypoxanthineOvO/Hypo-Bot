"""Director pool: stable per-place lanes, owner chat isolation and the concurrency guards."""
import asyncio
import hashlib
from datetime import timedelta

import pytest

from hypo_agent.nodes import LANE_PREFIX, lane_key
from hypo_agent.runtime.processing import failure_note
from hypo_agent.schema import (
    AgentError, Content, Delivery, Event, Place, PlaceCard, Sender, Task, ToolInvocation, new_id,
)

WECHAT = "sim_wechat:owner-direct"
GROUPS = [f"sim_qq:lane-group-{index}" for index in range(12)]


@pytest.fixture
def lanes(ctx):
    ctx.config.current.routing.director_lanes = 3
    # Sends still pass the whole Gate; dry-run only skips the adapter call.
    ctx.config.current.gate.dry_run_channels.append("sim_qq")
    for key in GROUPS:
        ctx.store.places.put(PlaceCard(place_key=key, title=key, kind="group", speak_policy="authorized",
                                       audience_level=4))
    return ctx.nodes.lanes()


def group_event(ctx, place, text, at=None):
    channel, room = place.split(":", 1)
    at = at or ctx.now()
    return ctx.store.events.put(Event(
        id=new_id("evt"), kind="message", dedup_key=f"{channel}:{new_id('evt')}", channel_id=channel,
        place=Place(id=room, kind="group", title=room), sender=Sender(account="peer", display_name="同学"),
        seen_from="assistant", from_self=False, content=[Content(type="text", text=text)],
        bat_id=new_id("bat"), occurred_at=at, received_at=at))


def test_single_director_config_is_unchanged(ctx):
    primary = ctx.nodes.director()
    assert ctx.config.current.routing.director_lanes == 0
    assert ctx.nodes.lanes() == []
    assert ctx.nodes.director_for(GROUPS[0]).id == primary.id
    assert ctx.nodes.director_for(WECHAT).id == primary.id
    assert not [node for node in ctx.store.nodes.list(limit=None) if node.id.startswith(LANE_PREFIX)]


def test_lanes_are_stable_spread_and_never_take_owner_chat(ctx, lanes):
    primary = ctx.nodes.director()
    assert [lane.id for lane in lanes] == [f"{LANE_PREFIX}{index}" for index in (1, 2, 3)]
    assert all(lane.kind == "director" and lane.parent_id == primary.id for lane in lanes)
    assert ctx.nodes.director().id == primary.id  # lanes never replace the primary director
    picks = {key: ctx.nodes.director_for(key).id for key in GROUPS}
    assert picks == {key: ctx.nodes.director_for(key).id for key in GROUPS}  # stable
    expected = {key: lanes[int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") % 3].id
                for key in GROUPS}
    assert picks == expected
    assert len(set(picks.values())) == 3  # groups are spread across lanes
    for owner_place in (WECHAT, "console:owner", None):
        assert ctx.nodes.director_for(owner_place).id == primary.id

    ctx.config.current.routing.director_lanes = 2
    ctx.config.version += 1
    assert [lane.id for lane in ctx.nodes.lanes()] == [f"{LANE_PREFIX}1", f"{LANE_PREFIX}2"]
    assert ctx.store.nodes.require(f"{LANE_PREFIX}3").state == "dormant"


def test_paired_owner_view_of_a_group_maps_to_the_assistant_lane(ctx, lanes, monkeypatch):
    import hypo_agent.shared.paired_places as paired
    monkeypatch.setattr(paired, "paired_assistant_place",
                        lambda _ctx, key: GROUPS[0] if key == "sim_qq_owner:mirror" else None)
    assert lane_key(ctx, "sim_qq_owner:mirror") == GROUPS[0]
    assert ctx.nodes.director_for("sim_qq_owner:mirror").id == ctx.nodes.director_for(GROUPS[0]).id


async def test_switchboard_routes_group_mention_to_its_lane_and_owner_dm_to_primary(ctx, lanes, monkeypatch):
    from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump

    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    batch = await pump(ctx, await accept(ctx, text="助手在吗，帮看一下", place="lane-group-5", mention=True))
    group_delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert group_delivery.node_id == ctx.nodes.director_for("sim_qq:lane-group-5").id
    assert group_delivery.node_id.startswith(LANE_PREFIX)

    ctx.judge.set_available(True)
    owner = await pump(ctx, await accept(ctx, text="帮我查一下明天的日程", channel="sim_wechat",
                                         place="owner-direct", kind="direct", account="owner-wx"))
    owner_delivery, = ctx.store.deliveries.list(trace_id=owner.id)
    assert owner_delivery.node_id == ctx.nodes.director().id


async def test_owner_chat_is_not_blocked_by_a_busy_group_lane(ctx, lanes, monkeypatch):
    """A long group turn on a lane must not delay the owner's turn on the primary director."""
    primary = ctx.nodes.director()
    lane = ctx.nodes.director_for(GROUPS[0])
    release = asyncio.Event()
    started = []
    original = ctx.runtime._execute

    async def execute(delivery):
        started.append(delivery.node_id)
        if delivery.node_id == lane.id:
            await release.wait()
        return await original(delivery)

    monkeypatch.setattr(ctx.runtime, "_execute", execute)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    group = group_event(ctx, GROUPS[0], "群里的长任务")
    await ctx.runtime.deliver(Delivery(id=new_id("dlv"), trace_id=group.bat_id, node_id=lane.id,
                                       events=[group], expect="note", reply_place=GROUPS[0]))
    owner = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=primary.id, events=[], expect="note")
    await ctx.runtime.deliver(owner)
    await asyncio.wait_for(ctx.runtime.workers[primary.id], timeout=3)
    assert ctx.store.deliveries.require(owner.id).status == "finished"
    assert ctx.runtime.workers[lane.id].done() is False
    release.set()
    await asyncio.wait_for(ctx.runtime.workers[lane.id], timeout=3)


async def test_cross_delivery_duplicate_send_to_same_group_is_blocked(ctx, lanes):
    ctx.config.current.gate.enforce_label_levels = False  # production gate.yaml setting
    lane = ctx.nodes.director_for(GROUPS[1])
    primary = ctx.nodes.director()
    text = "服务器已经恢复了，大家可以重新提交作业，如果还有问题在群里说一声。"
    deliveries = []
    for node in (lane, primary):
        delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
            events=[], expect="note", reply_place=GROUPS[1], status="submitted"))
        deliveries.append((node, delivery))

    def call(node, delivery, body, call_id):
        return ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=call_id, name="outbox.send",
            arguments={"target": {"place": GROUPS[1]}, "content": [{"type": "text", "text": body}]}))

    first = await call(*deliveries[0], text, "a")
    assert first["status"] in ("sent", "dry_run")
    with pytest.raises(AgentError) as rejected:
        await call(*deliveries[1], text.replace("，", "， "), "b")  # same text, different spacing
    assert rejected.value.error.code == "duplicate" and first["snd_id"] in rejected.value.error.message
    # Different content and a different group still go out.
    assert (await call(*deliveries[1], "另外下周一组会照常。", "c"))["status"] in ("sent", "dry_run")
    other = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
        events=[], expect="note", reply_place=GROUPS[2], status="submitted"))
    result = await ctx.tools.invoke(lane.id, ToolInvocation(dlv_id=other.id, tool_call_id="d", name="outbox.send",
        arguments={"target": {"place": GROUPS[2]}, "content": [{"type": "text", "text": text}]}))
    assert result["status"] in ("sent", "dry_run")


async def test_duplicate_window_expires(ctx, lanes, monkeypatch):
    ctx.config.current.gate.enforce_label_levels = False  # production gate.yaml setting
    lane = ctx.nodes.director_for(GROUPS[3])
    text = "今天的实验数据我整理好了，放在共享盘的第三周目录里。"
    first = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
        events=[], expect="note", reply_place=GROUPS[3], status="submitted"))
    await ctx.tools.invoke(lane.id, ToolInvocation(dlv_id=first.id, tool_call_id="a", name="outbox.send",
        arguments={"target": {"place": GROUPS[3]}, "content": [{"type": "text", "text": text}]}))
    later = ctx.now() + timedelta(minutes=10)
    monkeypatch.setattr(ctx, "now", lambda: later)
    second = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
        events=[], expect="note", reply_place=GROUPS[3], status="submitted"))
    result = await ctx.tools.invoke(lane.id, ToolInvocation(dlv_id=second.id, tool_call_id="b", name="outbox.send",
        arguments={"target": {"place": GROUPS[3]}, "content": [{"type": "text", "text": text}]}))
    assert result["status"] in ("sent", "dry_run")


async def test_worker_cooldown_is_shared_by_every_director_line(ctx, lanes):
    for key in GROUPS[:3]:  # open groups: results may be shared between them
        ctx.store.places.put(ctx.store.places.require(key).model_copy(update={"audience_level": 0}))
    from unittest.mock import AsyncMock
    from hypo_agent.config.runtime import ExecutorsConfig, Machine, ModelProfile, WorkerBudget
    from hypo_agent.runtime.worker.manager import WorkerManager
    from hypo_agent.runtime.worker.models import WorkerRunResult
    from hypo_agent.schema import Executor, WorkerSpawnArgs

    ctx.config.current.executors = ExecutorsConfig(
        machines=[Machine(machine="local-ops", scope="public_service", transport="local", workspace="/tmp",
                          drivers=["codex"])],
        model_profiles={"codex_sol": ModelProfile(driver="codex", model="gpt-6.2-sol", reasoning_effort="high")},
        budget=WorkerBudget(max_steps=10, timeout_s=30, max_concurrent=2, cooldown_s=600))
    manager = WorkerManager(ctx)
    manager.codex.run = AsyncMock(return_value=WorkerRunResult(status="done", summary="查完了",
                                                                report_markdown="done", driver="codex"))
    args = WorkerSpawnArgs(title="排查实验室服务器", brief="看 gpu3 的日志",
                           executor=Executor(kind="codex", machine="local-ops"))
    notes = []

    async def deliver(note):
        notes.append(note)
        return note

    ctx.runtime.deliver = deliver
    spawned, requests = [], []
    for index, lane in enumerate(lanes[:2]):
        delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
            events=[], expect="note", reply_place=GROUPS[index], status="submitted"))
        requests.append(delivery)
        spawned.append(await manager.spawn(lane, delivery, args, f"tsk_lane_cool_{index}"))
    assert spawned[0].tsk_id == spawned[1].tsk_id == "tsk_lane_cool_0"
    assert ctx.store.tasks.get("tsk_lane_cool_1") is None
    await manager.wait_task(spawned[0].tsk_id)
    assert manager.codex.run.await_count == 1
    # Both requesting lanes get the result back in their own conversation.
    assert sorted((note.node_id, note.reply_place) for note in notes) == sorted(
        (delivery.node_id, delivery.reply_place) for delivery in requests)

    # A third lane asking after completion gets the finished result immediately.
    late = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lanes[2].id,
        events=[], expect="note", reply_place=GROUPS[2], status="submitted"))
    assert (await manager.spawn(lanes[2], late, args, "tsk_lane_cool_2")).tsk_id == "tsk_lane_cool_0"
    assert notes[-1].node_id == lanes[2].id and notes[-1].facts["task_report"]["summary"] == "查完了"


async def test_owner_task_result_is_not_shared_with_a_group_lane(ctx, lanes):
    from unittest.mock import AsyncMock
    from hypo_agent.config.runtime import ExecutorsConfig, Machine, ModelProfile, WorkerBudget
    from hypo_agent.runtime.worker.manager import WorkerManager
    from hypo_agent.runtime.worker.models import WorkerRunResult
    from hypo_agent.schema import Executor, WorkerSpawnArgs

    ctx.config.current.executors = ExecutorsConfig(
        machines=[Machine(machine="local-ops", scope="public_service", transport="local", workspace="/tmp",
                          drivers=["codex"])],
        model_profiles={"codex_sol": ModelProfile(driver="codex", model="gpt-6.2-sol", reasoning_effort="high")},
        budget=WorkerBudget(max_steps=10, timeout_s=30, max_concurrent=2, cooldown_s=600))
    manager = WorkerManager(ctx)
    manager.codex.run = AsyncMock(return_value=WorkerRunResult(status="done", summary="私事结果",
                                                                report_markdown="done", driver="codex"))
    args = WorkerSpawnArgs(title="查我的体检报告", brief="看结果", executor=Executor(kind="codex", machine="local-ops"))
    primary = ctx.nodes.director()
    owner = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=primary.id,
        events=[], expect="note", reply_place=WECHAT, status="submitted"))
    first = await manager.spawn(primary, owner, args, "tsk_private_0")
    group = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lanes[0].id,
        events=[], expect="note", reply_place=GROUPS[0], status="submitted"))
    second = await manager.spawn(lanes[0], group, args, "tsk_private_1")
    assert first.tsk_id != second.tsk_id


async def test_owner_can_follow_up_on_a_lane_task_from_the_primary_director(ctx, lanes):
    from hypo_agent.nodes import same_line
    primary = ctx.nodes.director()
    task = ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=new_id("bat"), owner_node=lanes[0].id,
                                    title="群里的排查", brief="x", status="running", updated_at=ctx.now()))
    assert same_line(ctx.store, primary.id, task.owner_node)
    manager_node = ctx.store.nodes.list(kind="manager", limit=1)[0]
    assert not same_line(ctx.store, manager_node.id, task.owner_node)
    assert not same_line(ctx.store, lanes[1].id, task.owner_node)  # another lane
    assert not same_line(ctx.store, lanes[0].id, primary.id)  # a lane cannot touch the owner's line


async def test_group_lane_cannot_close_the_primary_directors_task(ctx, lanes):
    private = ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=new_id("bat"), owner_node=ctx.nodes.director().id,
                                       title="预约牙医", brief="私事", status="running", updated_at=ctx.now()))
    lane = lanes[0]
    delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
        events=[], expect="note", reply_place=GROUPS[0], status="submitted"))
    with pytest.raises(AgentError) as rejected:
        await ctx.tools.invoke(lane.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="close", name="task.close",
            arguments={"tsk_id": private.id, "result": "done", "last_note": "已处理"}))
    assert rejected.value.error.code == "forbidden"
    assert ctx.store.tasks.require(private.id).status == "running"


async def test_private_and_restricted_tasks_are_never_reused_across_places(ctx, lanes):
    from unittest.mock import AsyncMock
    from hypo_agent.config.runtime import ExecutorsConfig, Machine, ModelProfile, WorkerBudget
    from hypo_agent.runtime.worker.manager import WorkerManager
    from hypo_agent.runtime.worker.models import WorkerRunResult
    from hypo_agent.schema import Executor, WorkerSpawnArgs

    ctx.config.current.executors = ExecutorsConfig(
        machines=[Machine(machine="local-ops", scope="public_service", transport="local", workspace="/tmp",
                          drivers=["codex"])],
        model_profiles={"codex_sol": ModelProfile(driver="codex", model="gpt-6.2-sol", reasoning_effort="high")},
        budget=WorkerBudget(max_steps=10, timeout_s=30, max_concurrent=2, cooldown_s=600))
    manager = WorkerManager(ctx)
    manager.codex.run = AsyncMock(return_value=WorkerRunResult(status="done", summary="结果",
                                                                report_markdown="done", driver="codex"))
    args = WorkerSpawnArgs(title="查一下合同进度", brief="看邮件", executor=Executor(kind="codex", machine="local-ops"))
    ctx.store.places.put(PlaceCard(place_key="sim_qq:peer-direct", title="同学私聊", kind="direct"))
    ctx.store.places.put(ctx.store.places.require(GROUPS[9]).model_copy(update={"audience_level": 0}))
    places = ["sim_qq:peer-direct", GROUPS[8], GROUPS[9]]  # third-party DM, restricted group, open group
    ids = []
    for index, place in enumerate(places):
        node = ctx.nodes.director_for(place)
        delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
            events=[], expect="note", reply_place=place, status="submitted"))
        ids.append((await manager.spawn(node, delivery, args, f"tsk_aud_{index}")).tsk_id)
    assert ids == ["tsk_aud_0", "tsk_aud_1", "tsk_aud_2"]


def test_lanes_share_director_tools_but_keep_own_seen_labels(ctx, lanes):
    from hypo_agent.nodes.tool_notes import TOOLS_BY_KIND
    from hypo_agent.schema import Label
    primary = ctx.nodes.director()
    lane = lanes[0]
    assert ctx.nodes.bootstrap(lane).tools == list(TOOLS_BY_KIND["director"])
    primary.seen_labels = [Label(info_class="readonly_private")]
    ctx.store.nodes.put(primary)
    assert ctx.store.nodes.require(lane.id).seen_labels == []
    assert ctx.worker_manager._can_claim_worker_ask(
        type("Ask", (), {"from_node": primary.id})(), lane.id)


async def test_lane_failure_note_goes_to_primary_and_worker_report_returns_to_lane(ctx, lanes):
    primary = ctx.nodes.director()
    lane = ctx.nodes.director_for(GROUPS[4])
    event = group_event(ctx, GROUPS[4], "帮忙跑一下评测")
    failed = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=lane.id, events=[event],
                      expect="reply", reply_place=GROUPS[4], status="failed")
    note = failure_note(ctx, failed)
    assert note is not None and note.node_id == primary.id
    assert failure_note(ctx, failed.model_copy(update={"node_id": primary.id})) is None

    ctx.store.deliveries.put(failed.model_copy(update={"status": "finished"}))
    task = ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=event.bat_id, owner_node=lane.id, title="跑评测",
                                    brief="跑评测", status="done", updated_at=ctx.now()))
    delivered = []

    async def deliver(delivery):
        delivered.append(delivery)
        return delivery

    ctx.runtime.deliver = deliver
    from hypo_agent.schema import TaskReport
    await ctx.worker_manager._deliver_note(task, failed.id, TaskReport(
        tsk_id=task.id, executor_ref="x", result="done", summary="评测完成"), None)
    assert delivered[0].node_id == lane.id and delivered[0].reply_place == GROUPS[4]


async def test_concurrent_identical_sends_from_two_lanes_post_only_once(ctx, lanes, adapter_mock, monkeypatch):
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.gate.dry_run_channels.remove("sim_qq")
    original_verdict = ctx.gate.verdict

    async def slow_verdict(*args, **kwargs):
        await asyncio.sleep(0.05)  # the Gate review yields, as a judge call would
        return await original_verdict(*args, **kwargs)

    monkeypatch.setattr(ctx.gate, "verdict", slow_verdict)
    text = "实验室服务器已经恢复，大家可以重新提交作业，有问题在群里说一声就行。"
    calls = []
    for index, node in enumerate((lanes[0], ctx.nodes.director())):
        delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
            events=[], expect="note", reply_place=GROUPS[5], status="submitted"))
        calls.append(ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=f"c{index}",
            name="outbox.send", arguments={"target": {"place": GROUPS[5]},
                                           "content": [{"type": "text", "text": text}]})))
    results = await asyncio.gather(*calls, return_exceptions=True)
    ok = [item for item in results if isinstance(item, dict)]
    rejected = [item for item in results if isinstance(item, AgentError)]
    assert len(ok) == 1 and len(rejected) == 1 and rejected[0].error.code == "duplicate"
    posted = [payload for (_, _, path, _), (payload, _) in adapter_mock.sent.items() if path == "/sim_qq"]
    assert len(posted) == 1


def _send(ctx, node, place, text, *, dlv_id=None):
    from hypo_agent.schema import PlaceTarget, SendContent, SendRequest
    return SendRequest(id=new_id("snd"), trace_id=new_id("bat"), from_node=node.id, dlv_id=dlv_id or new_id("dlv"),
                       kind="say", target=PlaceTarget(place=place), content=[SendContent(type="text", text=text)],
                       content_hash=text)


def _record(ctx, request, route):
    request = request.model_copy(update={"status": "sent", "channel_message_id": new_id("evt")})
    ctx.store.set_send_route(request.id, route)
    return ctx.store.sends.put(request, ctx.entry(request.trace_id, "A4", "send", "测试",
                                                  refs={"snd_id": request.id}))


def test_telegram_topic_duplicate_is_found_by_full_topic_address(ctx, lanes):
    from hypo_agent.tools.send_duplicates import reject_cross_delivery_send
    lane, primary = lanes[0], ctx.nodes.director()
    text = "今晚八点线上组会改到腾讯会议，会议号稍后私发给各位，请准时参加。"
    _record(ctx, _send(ctx, lane, "tg:-100123:99", text), "tg:-100123:99")
    with pytest.raises(AgentError) as rejected:
        reject_cross_delivery_send(ctx, _send(ctx, primary, "tg:-100123:99", text))
    assert rejected.value.error.code == "duplicate"
    reject_cross_delivery_send(ctx, _send(ctx, primary, "tg:-100123:42", text))  # another topic is fine


def test_numeric_correction_is_not_a_duplicate(ctx, lanes):
    from hypo_agent.tools.send_duplicates import reject_cross_delivery_send
    lane, primary = lanes[0], ctx.nodes.director()
    original = "明天下午三点的组会地点定在信息楼 201 室，请大家带上上周的实验记录和对比曲线。"
    _record(ctx, _send(ctx, lane, GROUPS[6], original), GROUPS[6])
    reject_cross_delivery_send(ctx, _send(ctx, primary, GROUPS[6], original.replace("201", "305")))
    reject_cross_delivery_send(ctx, _send(ctx, primary, GROUPS[6], original.replace("三点", "四点").replace("201", "201")))
    with pytest.raises(AgentError):
        reject_cross_delivery_send(ctx, _send(ctx, primary, GROUPS[6], original))


async def test_lane_can_read_the_primary_directors_long_guide(ctx, lanes):
    from hypo_agent.archive.guidance import INLINE_GUIDE_CHARS, POLICY_PREFIX
    from hypo_agent.runtime.context_inject import with_delivery_facts
    from hypo_agent.schema import Guide
    primary, lane = ctx.nodes.director(), lanes[0]
    body = "群里有人问实验进度时先查最近一次执行会话，再说明阶段与时间。" * (INLINE_GUIDE_CHARS // 20)
    ctx.store.guides.put(Guide(id="director-long", title="主任群聊答复规范", applies_to=primary.id, body=body,
                               confirmed_at=ctx.now(), version=1))
    assert f"{POLICY_PREFIX}director-long" in ctx.nodes.bootstrap(lane).instructions
    event = group_event(ctx, GROUPS[7], "实验进度怎么样了")
    delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=lane.id,
        events=[event], expect="reply", reply_place=GROUPS[7], status="submitted", attempts=1))
    with_delivery_facts(ctx, lane, delivery, publish=True)
    result = await ctx.tools.invoke(lane.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="read",
        name="archive.read", arguments={"id": f"{POLICY_PREFIX}director-long"}))
    assert result["item"]["data"]["body"] == body


async def test_cross_pending_is_cleared_when_the_send_fails_before_the_gate(ctx, lanes, monkeypatch):
    import sys
    dispatch_module = sys.modules["hypo_agent.tools.dispatch"]
    lane = lanes[0]
    delivery = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
        events=[], expect="note", reply_place=GROUPS[0], status="submitted"))

    def boom(*_args, **_kwargs):
        raise RuntimeError("quota store unavailable")

    monkeypatch.setattr(dispatch_module, "_reserve_peer_images", boom)
    with pytest.raises(AgentError):
        await ctx.tools.invoke(lane.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="x", name="outbox.send",
            arguments={"target": {"place": GROUPS[0]}, "content": [{"type": "text", "text": "服务器恢复了"}]}))
    assert ctx.tools.cross_pending == {}

    async def denied(_request):
        raise AgentError("forbidden", "额度不足")

    monkeypatch.undo()
    monkeypatch.setattr(ctx.gate, "submit", denied)
    with pytest.raises(AgentError):
        await ctx.tools.invoke(lane.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="y", name="outbox.send",
            arguments={"target": {"place": GROUPS[0]}, "content": [{"type": "text", "text": "第二条通知"}]}))
    assert ctx.tools.cross_pending == {}


def test_telegram_integer_and_string_topics_compare_equal(ctx, lanes):
    import json as _json
    from hypo_agent.tools.send_duplicates import reject_cross_delivery_send, topic_key
    assert topic_key(99) == topic_key("99") == topic_key("099") == "99"
    lane, primary = lanes[0], ctx.nodes.director()
    text = "今晚八点线上组会改到腾讯会议，会议号稍后私发给各位。"
    old = _record(ctx, _send(ctx, lane, "tg:-100555", text), "tg:-100555")
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)",
                         ("outbound_topic:" + old.id, _json.dumps({"place_key": "tg:-100555", "topic": 99})))
    with pytest.raises(AgentError):
        reject_cross_delivery_send(ctx, _send(ctx, primary, "tg:-100555:99", text))


def test_text_correction_is_not_a_duplicate(ctx, lanes):
    from hypo_agent.tools.send_duplicates import reject_cross_delivery_send
    lane, primary = lanes[0], ctx.nodes.director()
    original = "明天下午三点的组会改在北楼 201 会议室，请大家带上上周的实验记录和对比曲线。"
    _record(ctx, _send(ctx, lane, GROUPS[10], original), GROUPS[10])
    reject_cross_delivery_send(ctx, _send(ctx, primary, GROUPS[10], original.replace("北楼", "南楼")))
    with pytest.raises(AgentError):  # spacing and punctuation differences are still the same message
        reject_cross_delivery_send(ctx, _send(ctx, primary, GROUPS[10], original.replace("，", " ").replace("。", "")))


@pytest.mark.parametrize("queued", [False, True])
async def test_primary_close_stops_lane_worker_and_discards_late_result(ctx, lanes, active_delivery, monkeypatch, queued):
    from unittest.mock import AsyncMock

    from hypo_agent.config.runtime import Machine
    from hypo_agent.runtime.worker.models import WorkerRunResult
    from hypo_agent.schema import Executor, WorkerSpawnArgs

    manager = ctx.worker_manager
    ctx.config.current.executors.machines = [Machine(machine="test-device", drivers=["codex"])]
    ctx.config.current.executors.budget.max_concurrent = 1
    lane = lanes[0]
    origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
        events=[], expect="note", reply_place=GROUPS[0], status="submitted"))
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def driver(**kwargs):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()  # A driver can still return buffered output after cancellation.
        return WorkerRunResult(status="done", summary="迟到结果", report_markdown="不应写入", session_ref="late")

    monkeypatch.setattr(manager.codex, "run", driver)
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    if queued:
        await manager._semaphore().acquire()
    spawn = await manager.spawn(lane, origin, WorkerSpawnArgs(title="核对", brief="核对",
        executor=Executor(kind="codex")), new_id("tsk"))
    run = manager.active[spawn.tsk_id]
    if queued:
        await asyncio.sleep(0)
    else:
        await asyncio.wait_for(started.wait(), 2)
    primary, delivery = active_delivery
    await ctx.tools.invoke(primary.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="close", name="task.close",
        arguments={"tsk_id": spawn.tsk_id, "result": "failed", "last_note": "主任已关闭", "outputs": ["保留"]}))
    if queued:
        manager._semaphore().release()
    release.set()
    await asyncio.gather(run, return_exceptions=True)
    task = ctx.store.tasks.require(spawn.tsk_id)
    assert (task.status, task.last_note, task.outputs, task.executor.ref) == ("failed", "主任已关闭", ["保留"], None)
    if queued:
        assert not started.is_set()
    else:
        assert cancelled.is_set()
        assert any(entry.detail.get("phase") == "late_result"
                   for entry in ctx.store.journal.list(trace_id=origin.trace_id))
    assert not (ctx.store.path / "reports").exists()
    ctx.runtime.deliver.assert_not_awaited()


@pytest.fixture
async def parallel_workers(ctx, monkeypatch):
    from hypo_agent.runtime.worker import WorkerRunResult

    ctx.config.current.executors.budget.max_concurrent = 2
    started = {title: asyncio.Event() for title in ("查甲", "查乙")}
    release = {title: asyncio.Event() for title in started}
    cancelled = []

    async def run(*, prompt, **kwargs):
        title = next(title for title in started if title in prompt)
        started[title].set()
        try:
            await release[title].wait()
        except asyncio.CancelledError:
            cancelled.append(title)
            return WorkerRunResult(status="done", summary="迟到结果", driver="pi_worker")
        return WorkerRunResult(status="done", summary=title + "完成", driver="pi_worker")

    monkeypatch.setattr(ctx.worker_manager.pi, "run", run)
    yield started, release, cancelled
    await ctx.worker_manager.stop()


def _owner_turn(ctx, *, status="queued"):
    from hypo_agent.runtime.tests.activity_support import owner_tags
    from hypo_agent.schema import Batch

    batch = ctx.store.batches.put(Batch(id=new_id("bat"), place_key=WECHAT, event_ids=[],
        opened_at=ctx.now(), status="routed", tags=owner_tags(True)))
    return Delivery(id=new_id("dlv"), trace_id=batch.id, node_id=ctx.nodes.director().id,
                    events=[], tags=batch.tags, expect="reply", reply_place=WECHAT, status=status)


async def test_dispatch_and_commentary_release_turn_while_both_workers_and_channel_busy(
        ctx, parallel_workers, monkeypatch):
    import httpx
    from hypo_agent.switchboard.state import load

    started, release, _ = parallel_workers
    received, receipt = asyncio.Event(), asyncio.Event()
    turn = _owner_turn(ctx)

    async def adapter(req):
        if req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        received.set()
        await receipt.wait()
        return httpx.Response(200, json={"channel_message_id": new_id("evt")})

    def script(node, delivery):
        if delivery.id != turn.id:
            return []
        def tool(name, **args):
            return {"type": "tool_call", "data": {"name": name, "arguments": args}}
        return [*(tool("worker.spawn", title=title, brief=title, executor={"kind": "pi_worker"})
                  for title in started),
                tool("commentary.say", text="正在核对资料"),
                tool("outbox.send", target={"place": WECHAT}, content=[{"type": "text", "text": "两项都派出去了。"}])]

    monkeypatch.setattr(ctx.runtime.backend, "script", script)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    await ctx.runtime.deliver(turn)
    try:
        async with asyncio.timeout(2):
            await asyncio.gather(received.wait(), *(event.wait() for event in started.values()))
            await asyncio.shield(ctx.runtime.workers[turn.node_id])
        assert ctx.store.deliveries.require(turn.id).status == "finished"
        assert len(ctx.store.tasks.list(trace_id=turn.trace_id, status="running")) == 2
        sends = ctx.store.sends.list(trace_id=turn.trace_id)
        assert len(sends) == 2 and all(send.status in ("approved", "sending") for send in sends)
        assert load(ctx, "commentary_state:" + turn.trace_id)["sent_count"] == 1
    finally:
        receipt.set()
        await ctx.gate.drain_background()
        await ctx.runtime.workers[turn.node_id]
    assert all(ctx.store.sends.require(send.id).status == "sent" for send in sends)


@pytest.mark.parametrize("fail_summary", [False, True])
async def test_primary_merges_ready_worker_notes_and_settles_each_trace(
        ctx, parallel_workers, monkeypatch, fail_summary):
    from hypo_agent.runtime.tests.test_worker_inject import spawn

    started, release, _ = parallel_workers
    busy, ready = asyncio.Event(), asyncio.Event()
    busy_turn = _owner_turn(ctx)
    busy_turn.expect = "note"
    original = ctx.runtime.backend.submit
    turns = []

    async def submit(ref, delivery):
        if delivery.id == busy_turn.id:
            busy.set()
            await ready.wait()
        else:
            turns.append(delivery)
            if fail_summary and len(turns) == 1:
                raise AgentError("internal", "模拟汇总失败")
        await original(ref, delivery)

    monkeypatch.setattr(ctx.runtime.backend, "submit", submit)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    await ctx.runtime.deliver(busy_turn)
    await asyncio.wait_for(busy.wait(), 2)
    tasks = {}
    try:
        for title in started:
            origin = ctx.store.deliveries.put(_owner_turn(ctx, status="submitted"))
            task_id = await spawn(ctx, origin, title)
            tasks[task_id] = origin.trace_id
            ctx.store.deliveries.put(origin.model_copy(update={"status": "finished"}))
        for title, task_id in zip(started, tasks):
            await asyncio.wait_for(started[title].wait(), 2)
            release[title].set()
            assert (await ctx.worker_manager.wait_task(task_id, timeout=2)).status == "done"
            assert ctx.store.deliveries.require("dlv_worker_" + task_id).status == "queued"
    finally:
        ready.set()
        await asyncio.wait_for(ctx.runtime.workers[busy_turn.node_id], 3)
    assert len(turns) == (2 if fail_summary else 1)
    if fail_summary:
        assert turns[1].facts["tsk_id"] == list(tasks)[1] and "worker_reports" not in turns[1].facts
    reports = turns[0].facts["worker_reports"]
    assert [(row["tsk_id"], row["trace_id"]) for row in reports] == list(tasks.items())
    assert [row["summary"] for row in reports] == ["查甲完成", "查乙完成"]
    for task_id, trace in tasks.items():
        note = ctx.store.deliveries.require("dlv_worker_" + task_id)
        failed = fail_summary and task_id == reports[0]["tsk_id"]
        assert note.status == ("failed" if failed else "finished") and note.trace_id == trace
        assert ctx.store.batches.require(trace).status == ("failed" if failed else "done")


async def test_owner_closes_one_running_worker_without_stopping_other(ctx, parallel_workers, monkeypatch):
    from hypo_agent.runtime.tests.test_worker_inject import call, spawn

    started, release, cancelled = parallel_workers
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    origin = ctx.store.deliveries.put(_owner_turn(ctx, status="submitted"))
    a, b = [await spawn(ctx, origin, title) for title in started]
    ctx.store.deliveries.put(origin.model_copy(update={"status": "finished"}))
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started.values())), 2)
    command = ctx.store.deliveries.put(_owner_turn(ctx, status="submitted"))
    await call(ctx, command, "task.close", "stop", tsk_id=a, result="failed", last_note="主人叫停")
    ctx.store.deliveries.put(command.model_copy(update={"status": "finished"}))
    stopped = await ctx.worker_manager.wait_task(a, timeout=2)
    assert cancelled == ["查甲"]
    assert (stopped.status, stopped.last_note) == ("failed", "主人叫停")
    assert ctx.store.tasks.require(b).status == "running"
    release["查乙"].set()
    assert (await ctx.worker_manager.wait_task(b, timeout=2)).status == "done"
    await asyncio.wait_for(ctx.runtime.workers[origin.node_id], 2)
    assert not ctx.store.deliveries.get("dlv_worker_" + a)
    assert ctx.store.deliveries.require("dlv_worker_" + b).status == "finished"


@pytest.mark.parametrize("result,requested", [("done", False), ("done", True), ("failed", False), ("question", False)])
async def test_lane_only_escalates_decisions_failures_and_requested_reports(ctx, lanes, monkeypatch, result, requested):
    from unittest.mock import AsyncMock
    from hypo_agent.runtime.situation import recent_situation
    from hypo_agent.schema import TaskReport

    lane = lanes[0]
    origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=lane.id,
        events=[], expect="reply", reply_place=GROUPS[0], status="finished"))
    task = ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=origin.trace_id, owner_node=lane.id, title="整理群文档",
        brief="回报主人：核对文档" if requested else "核对文档", status="waiting_owner" if result == "question" else result,
        last_note="归档结果", updated_at=ctx.now()))
    ctx.worker_manager._meta_put("worker:meta:" + task.id, {"origin_dlv_id": origin.id})
    deliver = AsyncMock()
    monkeypatch.setattr(ctx.runtime, "deliver", deliver)
    await ctx.worker_manager._deliver_note(task, origin.id, TaskReport(
        tsk_id=task.id, executor_ref="fixture", result=result, summary=task.last_note), None)
    deliver.assert_awaited_once()
    note = deliver.await_args.args[0]
    if requested or result != "done":
        assert note.node_id == ctx.nodes.director().id
        assert note.facts["report_to_owner"] and ctx.is_owner_place(note.facts["owner_private_place"])
    else:
        assert note.node_id == lane.id
        summary, _ = recent_situation(ctx, ctx.nodes.director(), _owner_turn(ctx))
        row, = summary["completed_tasks"]
        assert row["tsk_id"] == task.id and row["note"] == task.last_note
        group, _ = recent_situation(ctx, lane, origin)
        assert "completed_tasks" not in (group or {})


async def test_primary_never_merges_reports_from_different_conversations(ctx, lanes, monkeypatch):
    from hypo_agent.schema import TaskReport

    primary = ctx.nodes.director()
    turns = []
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda _, delivery: turns.append(delivery) or [])
    for place in (WECHAT, GROUPS[1]):
        origin = ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=primary.id,
            events=[], expect="reply", reply_place=place, status="finished"))
        task = ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=origin.trace_id, owner_node=primary.id,
            title="分会话核对", brief=place, status="done", updated_at=ctx.now()))
        await ctx.worker_manager._deliver_note(task, origin.id, TaskReport(
            tsk_id=task.id, executor_ref="fixture", result="done", summary=place), None)
    await asyncio.wait_for(ctx.runtime.workers[primary.id], 3)
    assert [turn.reply_place for turn in turns] == [WECHAT, GROUPS[1]]
    assert all("worker_reports" not in turn.facts for turn in turns)
