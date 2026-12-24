from unittest.mock import AsyncMock

import pytest

from hypo_agent.runtime.processing import owner_failure_text
from hypo_agent.runtime.tests.test_contract import settled
from hypo_agent.schema import (
    AskOwnerArgs, Batch, Delivery, Error, Event, NodeCard, OwnerTarget, SendContent, SendRequest, Task, TaskReport,
    ToolInvocation, WorkerSpawnArgs, new_id,
)
from hypo_agent.switchboard.state import empty_tags


def batch(ctx):
    item = Batch(id=new_id("bat"), place_key="internal", event_ids=[],
                 opened_at=ctx.now(), closed_at=ctx.now(), status="routed", stage="B4")
    ctx.store.batches.put(item)
    return item


@pytest.mark.parametrize("second_status,expected", [("queued", "routed"), ("finished", "done"),
                                                    ("failed", "failed")])
def test_batch_waits_for_all_deliveries(ctx, second_status, expected):
    item = batch(ctx)
    node = ctx.nodes.director()
    for status in ("finished", second_status):
        ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=item.id,
            node_id=node.id, events=[], expect="note", status=status))
    ctx.runtime._batch_done(item.id)
    saved = ctx.store.batches.require(item.id)
    assert saved.status == expected
    if expected != "routed":
        assert saved.stage == "D4"
        entries = ctx.store.journal.list(trace_id=item.id)
        ctx.runtime._batch_done(item.id)
        assert len(ctx.store.journal.list(trace_id=item.id)) == len(entries) == 0


@pytest.mark.asyncio
async def test_failure_note_is_included_in_batch_completion(ctx):
    item = batch(ctx)
    node = NodeCard(id="nd_failure_test", name="待处理领域", kind="manager", scope="测试")
    ctx.store.nodes.put(node)
    first = Delivery(id=new_id("dlv"), trace_id=item.id, node_id=node.id,
                     events=[], expect="task", status="submitted")
    ctx.store.deliveries.put(first)
    await ctx.runtime._failed(first, Error(code="timeout", message="测试超时"))
    notes = [note for note in ctx.store.deliveries.list(trace_id=item.id)
             if note.expect == "note" and (note.facts or {}).get("failed_delivery") == first.id]
    assert len(notes) == 1
    assert notes[0].node_id == ctx.nodes.director().id
    assert "不用告诉本人" in notes[0].facts["message"] and "派送" not in notes[0].facts["message"]
    owner_texts = [c.text or "" for s in ctx.store.sends.list(limit=None) if s.kind == "notify_owner" for c in s.content]
    assert not any("派送失败" in text for text in owner_texts)
    if notes[0].status in ("queued", "submitted"):
        assert ctx.store.batches.require(item.id).status == "routed"
    try:
        assert (await settled(ctx, ctx.runtime, notes[0])).status == "finished"
        assert ctx.store.batches.require(item.id).status == "failed"
    finally:
        await ctx.runtime.stop()


@pytest.mark.parametrize("effect", ["answer", "ask_note", "task_open", "task_update", "worker_spawn",
                                    "worker_origin", "unhandled"])
async def test_owner_failure_notice_checks_persisted_effects(ctx, active_delivery, monkeypatch, effect):
    node, delivery = active_delivery
    delivery.tags = empty_tags()
    delivery.tags.from_owner = True
    delivery.events = [Event(id=new_id("evt"), bat_id=delivery.trace_id, kind="message",
        dedup_key="console:owner:1", channel_id="console",
        sender={"account": "console-owner", "display_name": "本人"},
        content=[{"type": "text", "text": "帮我核对资料"}],
        occurred_at=ctx.now(), received_at=ctx.now())]
    ctx.store.deliveries.put(delivery)
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)

    async def invoke(name, arguments):
        return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id,
            tool_call_id=name, name=name, arguments=arguments))

    if effect == "answer":
        delivery.events = [Event(id=new_id("evt"), bat_id=delivery.trace_id, kind="message",
            dedup_key="console:answer", channel_id="console", sender={"account": "console-owner", "display_name": "本人"},
            occurred_at=ctx.now(), received_at=ctx.now())]
        ctx.store.deliveries.put(delivery)
        ask = await ctx.gate.ask("original_ask_trace", "core",
            AskOwnerArgs(question="继续吗？", context={"who": "", "where": "", "quote": "", "guess": ""},
                         options=["同意", "拒绝"], urgency="now"), notify=False)
        result = await invoke("ask.answer", {"ask_id": ask.id, "choice": "同意"})
        assert result["ask"]["status"] == "answered" and ask.trace_id != delivery.trace_id
    elif effect == "ask_note":
        ctx.store.deliveries.put(Delivery(id="dlv_note_ask_handled", trace_id=delivery.trace_id,
            node_id=node.id, events=[], expect="note", status="finished", origin_dlv_id=delivery.id,
            facts={"status": "answered"}))
    elif effect == "task_open":
        result = await invoke("task.open", {"title": "测试任务", "brief": "核对资料"})
        assert result["task"]["executor"] is None
    elif effect == "task_update":
        task = Task(id=new_id("tsk"), trace_id="original_task_trace", owner_node=node.id,
                    title="原任务", brief="核对资料", status="running", updated_at=ctx.now())
        ctx.store.tasks.put(task)
        result = await invoke("task.update", {"tsk_id": task.id, "status": "done"})
        assert result["task"]["trace_id"] != delivery.trace_id and result["task"]["status"] == "done"
    elif effect in ("worker_spawn", "worker_origin"):
        ctx.config.current.executors.machines = []
        args = WorkerSpawnArgs(title="后台任务", brief="核对资料", executor={"kind": "local_session"})
        if effect == "worker_spawn":
            result = await invoke("worker.spawn", args.model_dump(mode="json"))
            assert ctx.store.tasks.require(result["tsk_id"]).status == "running"
        else:
            # The worker metadata can be committed before the tool success is journaled.
            await ctx.worker_manager.spawn(node, delivery, args, new_id("tsk"))
    else:
        ctx.store.deliveries.put(Delivery(id="dlv_note_ask_expired", trace_id=delivery.trace_id,
            node_id=node.id, events=[], expect="note", status="finished", facts={"status": "expired"}))

    if effect in ("answer", "worker_spawn"):
        name = "ask.answer" if effect == "answer" else "worker.spawn"
        assert any(entry.refs.dlv_id == delivery.id and entry.outcome == "ok"
                   and entry.detail.get("tool_name") == name
                   for entry in ctx.store.journal.list(trace_id=delivery.trace_id))

    await ctx.runtime._failed(delivery, Error(code="timeout", message="测试超时"))
    assert ctx.store.deliveries.require(delivery.id).status == "failed"
    if effect == "unhandled":
        expected_text = owner_failure_text(ctx, delivery)
        assert expected_text is not None and "帮我核对资料" in expected_text
        notify.assert_awaited_once_with("info", expected_text, trace_id=delivery.trace_id)
    else:
        notify.assert_not_awaited()


@pytest.mark.parametrize("status", ["sent", "dry_run"])
async def test_failed_reply_does_not_notify_after_owner_send(ctx, active_delivery, monkeypatch, status):
    node, delivery = active_delivery
    assert delivery.expect == "reply"
    delivery.events = [Event(id=new_id("evt"), bat_id=delivery.trace_id, kind="message",
        dedup_key="console:owner:2", channel_id="console",
        sender={"account": "console-owner", "display_name": "本人"},
        content=[{"type": "text", "text": "查一下状态"}],
        occurred_at=ctx.now(), received_at=ctx.now())]
    ctx.store.deliveries.put(delivery)
    ctx.store.sends.put(SendRequest(id=new_id("snd"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, kind="notify_owner", target=OwnerTarget(owner_tier="info"),
        content=[SendContent(type="text", text="已处理")], content_hash="h", status=status))
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)

    await ctx.runtime._failed(delivery, Error(code="timeout", message="测试超时"))

    assert ctx.store.deliveries.require(delivery.id).status == "failed"
    notify.assert_not_awaited()


@pytest.mark.parametrize("already_sent", [False, True])
async def test_failed_worker_report_notifies_owner_only_if_unhandled(ctx, active_delivery, monkeypatch, already_sent):
    node, origin = active_delivery
    ctx.config.current.executors.machines = []
    ctx.config.current.gate.dry_run = True
    args = WorkerSpawnArgs(title="后台任务", brief="核对资料", executor={"kind": "local_session"})
    spawned = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=origin.id,
        tool_call_id="spawn", name="worker.spawn", arguments=args.model_dump(mode="json")))
    task = ctx.store.tasks.require(spawned["tsk_id"])
    task.status = "done"
    ctx.store.tasks.put(task)
    origin.status = "finished"
    ctx.store.deliveries.put(origin)

    async def store_submitted(note):
        note.status = "submitted"
        return ctx.store.deliveries.put(note)

    monkeypatch.setattr(ctx.runtime, "deliver", store_submitted)
    await ctx.worker_manager._deliver_note(task, origin.id, TaskReport(tsk_id=task.id,
        executor_ref="fixture", result="done", summary="资料已核对"), None)
    note = ctx.store.deliveries.require(f"dlv_worker_{task.id}")
    assert note.expect == "note" and note.facts["type"] == "worker_report"
    if already_sent:
        result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=note.id, tool_call_id="report", name="outbox.send",
            arguments={"kind": "notify_owner", "target": {"owner_tier": "info"},
                       "content": [{"type": "text", "text": "资料已核对"}]}))
        assert result["status"] == "dry_run"
    await ctx.runtime._failed(note, Error(code="timeout", message="测试超时"))

    assert ctx.store.deliveries.require(note.id).status == "failed"
    send, = ctx.store.sends.list(trace_id=note.trace_id, kind="notify_owner")
    assert isinstance(send.target, OwnerTarget) and send.status == "dry_run"
    assert [part.text for part in send.content] == [
        "资料已核对" if already_sent else "后台任务「后台任务」的结果我没转告完：资料已核对。需要的话我可以再整理一次。"]


def test_owner_failure_text_names_sender_place_and_message(ctx, active_delivery):
    from hypo_agent.schema import Event, Place, Sender
    _, delivery = active_delivery
    assert owner_failure_text(ctx, delivery) is None
    group_event = Event(id=new_id("evt"), kind="message", dedup_key="sim_qq:g:1", channel_id="sim_qq",
                        place=Place(id="g", kind="group", title="课题组"),
                        sender=Sender(account="wang-qq", display_name="王老师"),
                        content=[{"type": "text", "text": "周五下午两点能来讨论开题吗？"}], bat_id=delivery.trace_id,
                        occurred_at=ctx.now(), received_at=ctx.now())
    delivery.events = [group_event]
    assert owner_failure_text(ctx, delivery) == (
        "王老师在「课题组」的消息我没处理完，可能漏回了：周五下午两点能来讨论开题吗？需要的话你直接回，或者告诉我怎么回。")
    direct_event = Event(id=new_id("evt"), kind="message", dedup_key="sim_wechat:d:1", channel_id="sim_wechat",
                         place=Place(id="peer-wx", kind="direct", title="李同学"),
                         sender=Sender(account="li-wx", display_name="李同学"),
                         content=[{"type": "text", "text": "明早九点实验楼见"}], bat_id=delivery.trace_id,
                         occurred_at=ctx.now(), received_at=ctx.now())
    delivery.events = [direct_event]
    assert owner_failure_text(ctx, delivery) == (
        "李同学私聊你的消息我没处理完，可能漏回了：明早九点实验楼见。需要的话你直接回，或者告诉我怎么回。")


@pytest.mark.parametrize("place_kind,place_title,expected_fragment", [
    ("direct", "李同学", "李同学私聊你的消息我没处理完，可能漏回了：帮我看下邮件。"),
    ("group", "课题组", "李同学在「课题组」的消息我没处理完，可能漏回了：帮我看下邮件。"),
])
async def test_failed_real_incoming_message_notifies_owner(
    ctx, active_delivery, monkeypatch, place_kind, place_title, expected_fragment,
):
    from hypo_agent.schema import Place, Sender
    _, delivery = active_delivery
    delivery.events = [Event(
        id=new_id("evt"), kind="message", dedup_key=f"sim_wechat:{place_kind}:1", channel_id="sim_wechat",
        from_self=False, place=Place(id=f"p_{place_kind}", kind=place_kind, title=place_title),
        sender=Sender(account="li-wx", display_name="李同学"),
        content=[{"type": "text", "text": "帮我看下邮件"}], bat_id=delivery.trace_id,
        occurred_at=ctx.now(), received_at=ctx.now(),
    )]
    ctx.store.deliveries.put(delivery)
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)

    await ctx.runtime._failed(delivery, Error(code="timeout", message="派送超过时限"))

    assert ctx.store.deliveries.require(delivery.id).status == "failed"
    notify.assert_awaited_once()
    assert notify.await_args.args[0] == "info"
    assert expected_fragment in notify.await_args.args[1]
    assert notify.await_args.kwargs == {"trace_id": delivery.trace_id}


async def test_failed_worker_report_from_message_origin_still_reports_task(ctx, active_delivery, monkeypatch):
    from hypo_agent.schema import Place, Sender
    node, origin = active_delivery
    origin.events = [Event(
        id=new_id("evt"), kind="message", dedup_key="sim_wechat:owner:1", channel_id="sim_wechat",
        from_self=False, place=Place(id="owner-dm", kind="direct", title="本人"),
        sender=Sender(account="owner-wx", display_name="本人"),
        content=[{"type": "text", "text": "帮我跑个检查"}], bat_id=origin.trace_id,
        occurred_at=ctx.now(), received_at=ctx.now(),
    )]
    ctx.store.deliveries.put(origin)
    task = Task(id=new_id("tsk"), trace_id=origin.trace_id, owner_node=node.id,
                title="磁盘检查", brief="检查磁盘空间", status="done", updated_at=ctx.now())
    ctx.store.tasks.put(task)
    note = Delivery(
        id=f"dlv_worker_{task.id}", trace_id=origin.trace_id, node_id=node.id,
        events=[], expect="note", status="submitted", origin_dlv_id=origin.id,
        facts={"type": "worker_report", "tsk_id": task.id,
               "task_report": TaskReport(tsk_id=task.id, executor_ref="fixture",
                                         result="done", summary="剩余 42%").model_dump(mode="json")},
    )
    ctx.store.deliveries.put(note)
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)

    await ctx.runtime._failed(note, Error(code="timeout", message="派送超过时限"))

    assert ctx.store.deliveries.require(note.id).status == "failed"
    notify.assert_awaited_once_with(
        "info", "后台任务「磁盘检查」的结果我没转告完：剩余 42%。需要的话我可以再整理一次。",
        trace_id=note.trace_id,
    )


@pytest.mark.parametrize("case", ["comms_agent_ask", "group_onboarding", "ops_security", "empty_internal", "self_echo"])
async def test_failed_internal_delivery_skips_owner_failure_notice(ctx, active_delivery, monkeypatch, case):
    from hypo_agent.schema import Place, Sender
    _, delivery = active_delivery
    if case == "comms_agent_ask":
        delivery.reply_place = "comms:inq_123"
        delivery.events = [Event(
            id=new_id("evt"), kind="system", dedup_key="comms_agent:inq_123",
            bat_id=delivery.trace_id, occurred_at=ctx.now(), received_at=ctx.now(),
            payload={"to": "director", "type": "comms_agent_ask", "expect": "reply", "text": "巡检协查"},
        )]
    elif case == "group_onboarding":
        delivery.expect = "note"
        delivery.reply_place = None
        delivery.events = [Event(
            id=new_id("evt"), kind="system", dedup_key="group_onboarded:evt_1",
            bat_id=delivery.trace_id, occurred_at=ctx.now(), received_at=ctx.now(),
            payload={"to": "director", "type": "group_onboarding", "expect": "note", "summary": "新群请示"},
        )]
    elif case == "ops_security":
        delivery.expect = "note"
        delivery.reply_place = None
        delivery.events = [Event(
            id=new_id("evt"), kind="timer", dedup_key="timer:ops_security:1",
            bat_id=delivery.trace_id, occurred_at=ctx.now(), received_at=ctx.now(),
            payload={"to": "director", "type": "ops_security"},
        )]
    elif case == "self_echo":
        delivery.events = [Event(
            id=new_id("evt"), kind="message", dedup_key="sim_wechat:self:1", channel_id="sim_wechat",
            from_self=True, place=Place(id="peer-wx", kind="direct", title="李同学"),
            sender=Sender(account="assistant-wx", display_name="助理"),
            content=[{"type": "text", "text": "自己发出的回声"}], bat_id=delivery.trace_id,
            occurred_at=ctx.now(), received_at=ctx.now(),
        )]
    else:
        delivery.events = []
        delivery.facts = {}
    ctx.store.deliveries.put(delivery)
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)

    assert owner_failure_text(ctx, delivery) is None
    await ctx.runtime._failed(delivery, Error(code="timeout", message="派送超过时限"))

    assert ctx.store.deliveries.require(delivery.id).status == "failed"
    notify.assert_not_awaited()
    assert not ctx.store.sends.list(trace_id=delivery.trace_id, kind="notify_owner")
    assert any(
        entry.outcome == "skipped" and entry.detail.get("reason") == "no_owner_failure_text"
        for entry in ctx.store.journal.list(trace_id=delivery.trace_id, action="error")
    )
