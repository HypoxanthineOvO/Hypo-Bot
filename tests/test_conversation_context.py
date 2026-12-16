import asyncio
from datetime import timedelta, timezone
import json
from uuid import uuid4

import pytest

from hypo_agent.console.presentation import Presentation
from hypo_agent.console.queries import trace
from hypo_agent.core.conversation import ask_labels, context_message
from hypo_agent.runtime.context_inject import OPEN_ASKS_WM, make_context
from hypo_agent.schema import (
    AgentError, Ask, AskContext, CapBlock, CapCall, Content, ContextMessage, Delivery,
    DeliveryContext, Event, FileRef, Label, NodeCard, OpenAskSummary, OwnerTarget, PersonTarget,
    Place, PlaceCard, PlaceTarget, RawEvent, Rule, SendBlock, Sender, SendContent,
    SendRequest, Task, ToolInvocation, new_id,
)
from hypo_agent.store.timeline import ECHO_WINDOW, SEND_TIME, matches_query
from hypo_agent.switchboard.state import initial_tags
from hypo_agent.switchboard.tagging import history_message, read_judge_context


WECHAT = "sim_wechat:owner-direct"
CONSOLE = "console:owner"
GROUP = "sim_qq:project-group"
TEACHER = "sim_wechat_owner:teacher-direct"


def manager(ctx, name="教学与助教", node_id="nd_facts_teaching", places=()):
    return ctx.store.nodes.put(NodeCard(id=node_id, name=name, kind="manager", scope=name, places=list(places)))


def raw_message(ctx, place, text, at, *, key=None, self_echo=False, reply_to=None, sender=None):
    channel, place_id = place.split(":", 1)
    return RawEvent(dedup_key=f"{channel}:{key or new_id('evt')}", occurred_at=at,
        seen_from="owner" if channel == "sim_wechat_owner" else "assistant", from_self=self_echo,
        place=Place(id=place_id, kind="group" if place == GROUP else "direct", title=place_id),
        sender=sender or Sender(account="wechat-assistant" if self_echo else
                      "teacher-wx" if place == TEACHER else "owner-wx", display_name="测试发言人"),
        reply_to=reply_to, content=[Content(type="text", text=text)])


async def receive(ctx, place, text, at=None, **kwargs):
    channel = place.split(":", 1)[0]
    raw = raw_message(ctx, place, text, at or ctx.now(), **kwargs)
    return (await ctx.inbox.accept(channel, [raw]))[0]


def record_event(ctx, place, text, at, **kwargs):
    raw = raw_message(ctx, place, text, at, **kwargs)
    return ctx.store.events.put(Event(id=new_id("evt"), kind="message",
        channel_id=place.split(":", 1)[0], bat_id=new_id("bat"), received_at=at,
        **raw.model_dump(exclude={"kind"})))


def record_send(ctx, node, place, text, at, *, topic=None, labels=(), dlv_id=None,
                snd_id=None, target=None, status="sent", receipt=None, module="A4"):
    request = SendRequest(id=snd_id or new_id("snd"), trace_id="test", from_node=node.id if node else "core",
        dlv_id=(dlv_id or new_id("dlv")) if node else None, status=status,
        kind="notify_owner" if topic else "say", target=target or (
            OwnerTarget(owner_tier="important", topic=topic) if topic else PlaceTarget(place=place)),
        content=[SendContent(type="text", text=text)], content_hash=text,
        channel_message_id=receipt or str(uuid4()), labels=list(labels))
    if place:
        ctx.store.set_send_route(request.id, place)
    entry = ctx.entry(request.trace_id, module, "send" if module == "A4" else "gate",
                      "测试记录", refs={"snd_id": request.id}).model_copy(update={"at": at})
    return ctx.store.sends.put(request, entry)


@pytest.mark.parametrize(("topic", "place"), [
    ("42", "tg:-987:42"), (42, "tg:-987:42"), ("0", "tg:-987"), ("-2", "tg:-987"),
    ("3x", "tg:-987"), (1.5, "tg:-987"), (True, "tg:-987"), (None, "tg:-987"),
])
def test_tg_send_topic_is_restored_in_place_timeline(ctx, topic, place):
    base = "tg:-987"
    stamp = ctx.now() - timedelta(seconds=1)
    sent = record_send(ctx, None, base, "话题通知", stamp, topic="ops")
    ctx.store.db.execute("INSERT INTO meta VALUES (?,?)",
        ("outbound_topic:" + sent.id, json.dumps({"place_key": base, "topic": topic})))
    row, = ctx.store.place_timeline_before(place, before_at=ctx.now())
    assert row.snd_id == sent.id and row.place_key == place
    other_place = base if place != base else base + ":42"
    assert ctx.store.place_timeline_before(other_place, before_at=ctx.now()) == []


def delivery_for(node, event=None, *, place=None, status="queued", facts=None, expect="note"):
    return Delivery(id=new_id("dlv"), trace_id=event.bat_id if event else new_id("bat"),
        node_id=node.id, events=[event] if event else [], expect=expect, reply_place=place,
        status=status, facts=facts)


async def run_delivery(ctx, delivery):
    await ctx.runtime.deliver(delivery)
    await asyncio.wait_for(ctx.runtime.workers[delivery.node_id], timeout=4)
    return ctx.store.deliveries.require(delivery.id)


async def invoke(ctx, node, delivery, name, **arguments):
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=new_id("evt"),
                            name=name, arguments=arguments))


def record_ask(ctx, node, code, *, status="open"):
    return ctx.store.asks.put(Ask(id=new_id("ask"), code=code, trace_id="test", from_node=node.id,
        question=f"是否处理 {code}？", context=AskContext(who="测试", where="测试", quote="", guess=""),
        options=["同意", "稍后"], urgency="now", status=status, expires_at=ctx.now() + timedelta(days=1)))


@pytest.mark.asyncio
async def test_context_messages_pages_files_and_preserves_visible_search_and_count(ctx, active_delivery):
    director, delivery = active_delivery
    db = ctx.store.db
    at = (ctx.now() - timedelta(minutes=10)).replace(microsecond=0)
    with ctx.store.transaction():
        for i in range(260):
            record_event(ctx, GROUP, f"普通历史 {i}", at - timedelta(seconds=i + 1))
        oldest = record_event(ctx, GROUP, "跨页文件正文", at - timedelta(minutes=10))
        later = record_event(ctx, GROUP, "最新文件正文", at + timedelta(microseconds=120))
        record_event(ctx, GROUP, "同毫秒稍早", (at + timedelta(microseconds=110)).astimezone(timezone.utc))
        record_event(ctx, TEACHER, "其他场所", at)
        for event, name in ((oldest, 'Straße 旧附件'), (later, 'STRASSE 新附件')):
            ctx.store.files.put(FileRef(id=new_id('fil'), origin=event.id, path='fixture', name=name,
                                       mime='text/plain', size=0))
    baseline = [context_message(ctx.store, director, row, enforce_labels=True).model_dump(mode='json')
                for row in ctx.store.search_timeline(place_key=GROUP, limit=None)]
    assert len(baseline) == 263 and baseline[0]['evt_id'] == later.id

    for query in ('', 'strasse'):
        file_reads = []

        def trace_sql(sql):
            if sql.lstrip().startswith('SELECT data FROM files'):
                file_reads.append(sql)

        db.set_trace_callback(trace_sql)
        try:
            result = await invoke(ctx, director, delivery, 'context.messages', place_key=GROUP, query=query, limit=1)
        finally:
            db.set_trace_callback(None)
        expected = [item for item in baseline if matches_query(query, item['text'], item['speaker'], item.get('topic'))]
        assert result == {'items': expected[:1], 'total_matched': len(expected), 'truncated': True}
        assert len(file_reads) == (2 if query else 1)
        assert all("json_extract(data,'$.origin') IN (SELECT value FROM json_each(" in sql for sql in file_reads)
        assert '附件：STRASSE 新附件（file_id：fil_' in result['items'][0]['text']


@pytest.mark.asyncio
async def test_wechat_reply_sees_manager_notice_and_hands_it_back(ctx, monkeypatch, adapter_mock):
    teaching = manager(ctx, places=[TEACHER])
    director = ctx.nodes.director()
    ctx.config.current.judges.context_fields = ["history"]
    ctx.config.current.routing.quick_ack_threshold = 1
    teacher = await receive(ctx, TEACHER, "请帮忙整理周三习题", ctx.now() - timedelta(minutes=2))
    notice_text = "陈老师想请你整理周三习题。"
    owner_reply = "你能帮我做吗"
    judge_history = []
    judge_many = ctx.judge.judge_many

    async def capture(ids, inputs):
        if inputs["text"] == owner_reply and "history" in inputs:
            judge_history.append(inputs["history"])
        return await judge_many(ids, inputs)

    def script(node, delivery):
        if node["id"] == director.id:
            row, = delivery.context.recent_messages
            assert row.text == notice_text and row.from_node == teaching.id and row.from_node_name == teaching.name
            assert row.snd_id == notice.id and row.source_refs == [teacher.id]
            assert row.evt_id == echo.id
            return [{"type": "tool_call", "data": {"name": "route.handoff", "arguments": {
                "node_id": row.from_node, "reason": f"{owner_reply} {row.snd_id} {teacher.id}"}}}]
        if delivery.origin_dlv_id:
            assert delivery.reply_place == WECHAT and notice.id in delivery.facts["handoff_reason"]
            assert delivery.context.mode == "window"
            assert [row.snd_id for row in delivery.context.recent_messages] == [notice.id]
            return [{"type": "tool_call", "data": {"name": "outbox.send", "arguments": {
                "kind": "say", "target": {"place": WECHAT}, "content": [{"type": "text", "text": "我来整理。"}]}}}]
        return [{"type": "tool_call", "data": {"name": "outbox.send", "arguments": {
            "kind": "notify_owner", "target": {"owner_tier": "important", "topic": "习题"},
            "content": [{"type": "text", "text": notice_text}], "source_refs": [teacher.id]}}}]

    monkeypatch.setattr(ctx.judge, "judge_many", capture)
    monkeypatch.setattr(ctx.runtime.backend, "script", script)
    original = await run_delivery(ctx, delivery_for(teaching, teacher, place=TEACHER))
    notice, = ctx.store.sends.list(dlv_id=original.id)
    assert notice.status == "sent" and ctx.store.get_send_route(notice.id) == WECHAT
    assert ctx.store.get_send_session(notice.id) == ctx.store.nodes.require(teaching.id).session_ref
    echo = await receive(ctx, WECHAT, f"  {notice_text}  ", key="message_0.db:Msg_teacher:100", self_echo=True)
    assert echo.disposition == "ignored" and not echo.dedup_key.endswith(notice.channel_message_id)
    reply = await receive(ctx, WECHAT, owner_reply)
    await ctx.switchboard.process(ctx.store.batches.require(reply.bat_id))
    await asyncio.gather(*ctx.switchboard.tasks.values())
    await ctx.runtime.workers[director.id]
    await ctx.runtime.workers[teaching.id]

    assert len(judge_history) == 1 and f"助手：{notice_text}" in judge_history[0]
    first, forwarded = ctx.store.deliveries.list(trace_id=reply.bat_id)
    assert first.node_id == director.id and forwarded.origin_dlv_id == first.id
    assert first.status == forwarded.status == "finished"
    final, = ctx.store.sends.list(dlv_id=forwarded.id)
    assert final.status == "sent" and ctx.store.get_send_route(final.id) == WECHAT
    assert len(adapter_mock.sent) == 2
    assert [item.snd_id for item in ctx.store.search_timeline(evt_ids=[echo.id])] == [notice.id]
    displayed, = trace(ctx, reply.bat_id).deliveries[0].context.recent_messages
    assert (displayed.evt_id, displayed.snd_id, displayed.source_refs) == (echo.id, notice.id, [teacher.id])


@pytest.mark.asyncio
async def test_delta_skips_session_sends_and_rebuilds_window(ctx, monkeypatch):
    director, teaching = ctx.nodes.director(), manager(ctx)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    start = ctx.now() - timedelta(minutes=10)
    old = record_event(ctx, WECHAT, "第一次之前的原话", start)
    incoming = record_event(ctx, WECHAT, "第一轮", start + timedelta(seconds=1))
    first = await run_delivery(ctx, delivery_for(director, incoming, place=WECHAT))
    ref = ctx.store.nodes.require(director.id).session_ref
    assert first.context.mode == "window"
    assert [row.evt_id for row in first.context.recent_messages] == [old.id]
    reply = record_send(ctx, director, WECHAT, "本会话回复", start + timedelta(seconds=2), dlv_id=first.id)
    record_event(ctx, WECHAT, "本会话回复", start + timedelta(seconds=3), self_echo=True)

    incoming = record_event(ctx, WECHAT, "第二轮", start + timedelta(seconds=4))
    second = await run_delivery(ctx, delivery_for(director, incoming, place=WECHAT))
    assert second.context is None
    assert (await ctx.runtime.deliver(delivery_for_replay(second))).id == second.id

    other = record_send(ctx, teaching, WECHAT, "中途新通知", start + timedelta(seconds=5), topic="课程")
    incoming = record_event(ctx, WECHAT, "第三轮", start + timedelta(seconds=6))
    third = await run_delivery(ctx, delivery_for(director, incoming, place=WECHAT))
    assert third.context.mode == "delta"
    assert [row.snd_id for row in third.context.recent_messages] == [other.id]
    record_event(ctx, WECHAT, "中途新通知", start + timedelta(seconds=7), self_echo=True)
    incoming = record_event(ctx, WECHAT, "第四轮", start + timedelta(seconds=8))
    fourth = await run_delivery(ctx, delivery_for(director, incoming, place=WECHAT))
    assert fourth.context is None

    ctx.runtime.set_mode("missing")
    incoming = record_event(ctx, WECHAT, "新会话", start + timedelta(seconds=9))
    rebuilt = await run_delivery(ctx, delivery_for(director, incoming, place=WECHAT))
    assert ctx.store.nodes.require(director.id).session_ref != ref
    assert rebuilt.context.mode == "window"
    assert {reply.id, other.id} <= {row.snd_id for row in rebuilt.context.recent_messages}


def delivery_for_replay(delivery):
    return delivery.model_copy(update={"status": "queued", "context": None})


@pytest.mark.asyncio
async def test_snapshot_watermark_recovery_and_pending_rebuild(ctx, monkeypatch):
    director = ctx.nodes.director()
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    start = ctx.now()
    record_event(ctx, WECHAT, "旧前文", start - timedelta(seconds=3))
    event = record_event(ctx, WECHAT, "当前消息", start)
    delivery = delivery_for(director, event, place=WECHAT)
    submit = ctx.runtime.submit
    calls = []

    async def uncertain(ref, delivery):
        calls.append(delivery.context)
        await submit(ref, delivery)
        raise ConnectionError("接收后回执丢失")

    monkeypatch.setattr(ctx.runtime, "submit", uncertain)
    interrupted = await run_delivery(ctx, delivery)
    ref = ctx.store.nodes.require(director.id).session_ref
    assert interrupted.status == "submitted" and interrupted.context == calls[0]
    assert ctx.store.context_watermark(ref, WECHAT) is None
    recovered = await run_delivery(ctx, delivery)
    assert recovered.status == "finished" and recovered.context == interrupted.context and len(calls) == 1
    assert event.id in ctx.store.context_watermark(ref, WECHAT).keys

    async def offline(ref, delivery):
        raise ConnectionError("提交前中断")

    monkeypatch.setattr(ctx.runtime, "submit", offline)
    second = delivery_for(director, record_event(ctx, WECHAT, "待重交", start + timedelta(seconds=1)), place=WECHAT)
    pending = await run_delivery(ctx, second)
    assert pending.status == "submitted" and pending.context is None
    ctx.runtime.set_mode("missing")
    monkeypatch.setattr(ctx.runtime, "submit", submit)
    rebuilt = await run_delivery(ctx, second)
    assert rebuilt.status == "finished" and rebuilt.context.mode == "window"
    assert event.id in {row.evt_id for row in rebuilt.context.recent_messages}


@pytest.mark.asyncio
async def test_budget_classifies_omitted_messages_and_preserves_latest(ctx, monkeypatch):
    director = ctx.nodes.director()
    teaching, bills = manager(ctx), manager(ctx, "财务", "nd_facts_bills")
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    cfg = ctx.config.current.runtime
    cfg.context_max_chars, cfg.context_max_messages, cfg.context_item_max_chars = 1800, 4, 130
    start = ctx.now() - timedelta(minutes=20)
    for i in range(36):
        record_send(ctx, teaching if i % 2 else bills, WECHAT, f"{i} " + "正文" * 30,
                    start + timedelta(seconds=i), topic="课程" if i % 2 else "报销")
    latest = record_event(ctx, WECHAT, '最新完整原话 "包含转义字符"\\', start + timedelta(minutes=1))
    anchor = record_event(ctx, WECHAT, "接下来呢", start + timedelta(minutes=2))
    saved = await run_delivery(ctx, delivery_for(director, anchor, place=WECHAT))
    context = saved.context
    assert len(context.model_dump_json(exclude_none=True)) <= cfg.context_max_chars
    assert 1 < len(context.recent_messages) <= cfg.context_max_messages
    assert context.recent_messages[-1].text == latest.content[0].text
    assert context.omitted_count == 37 - len(context.recent_messages)
    assert all(value in context.omitted_summary for value in ("教学与助教", "财务", "报销", "context.notices"))

    for i in range(8):
        record_event(ctx, GROUP, f"{i} " + "很长的群聊" * 100, start + timedelta(seconds=i))
    grouped = await run_delivery(ctx, delivery_for(director,
        record_event(ctx, GROUP, "群内新消息", start + timedelta(minutes=2)), place=GROUP))
    assert grouped.context.omitted_count > 0
    assert "测试发言人" in grouped.context.omitted_summary
    assert all(len(row.text) <= cfg.context_item_max_chars for row in grouped.context.recent_messages)


@pytest.mark.asyncio
async def test_reply_exact_legacy_route_and_echo_dedupe(ctx):
    teaching = manager(ctx)
    at = ctx.now() - timedelta(days=6)
    ask = record_ask(ctx, teaching, 818)
    request = record_send(ctx, teaching, WECHAT, "同一句", at, topic="课程",
        snd_id="snd_custom_notice", receipt="receipt-1", module="E4")
    ctx.gate.meta_put(f"gate:ask_notice:{ask.id}", {"snd_id": request.id})
    newer = record_send(ctx, teaching, WECHAT, "同一句", at + timedelta(seconds=10), receipt="receipt-2")
    exact = await receive(ctx, WECHAT, "同一句", at + timedelta(seconds=11), key="wx:receipt-1", self_echo=True)
    fallback = await receive(ctx, WECHAT, " 同一句 ", at + timedelta(seconds=12),
                            key="Msg_x:49", self_echo=True)
    unmatched = await receive(ctx, WECHAT, "仅收到回显", at + timedelta(seconds=13), self_echo=True)
    ctx.log(request.trace_id, "E4", "gate", "之后的记录", refs={"snd_id": newer.id})
    console = record_send(ctx, teaching, CONSOLE, "无回显的控制台原话", at,
                          topic="备忘", target=PlaceTarget(place=CONSOLE))
    ctx.store.db.execute("DELETE FROM meta WHERE key=?", (f"send_route:{console.id}",))
    rows = ctx.store.search_timeline(place_key=WECHAT)
    assert len(rows) == 3 and rows[0].evt_id == unmatched.id and rows[0].role == "assistant"
    assert next(row for row in rows if row.snd_id == request.id).evt_id == exact.id
    assert next(row for row in rows if row.snd_id == newer.id).evt_id == fallback.id
    assert next(row for row in rows if row.snd_id == newer.id).at == at + timedelta(seconds=10)
    assert ctx.store.search_timeline(place_key=CONSOLE)[0].snd_id == console.id
    for ref in (exact.id, exact.dedup_key, "receipt-1", "sim_wechat:receipt-1"):
        event = record_event(ctx, WECHAT, "答复", ctx.now(), reply_to=ref)
        row = ctx.store.resolve_reply_target(event)
        assert (row.snd_id, row.ask_id, row.ask_code) == (request.id, ask.id, ask.code)
    wrong_place = record_event(ctx, GROUP, "引用了其他场所", ctx.now(), reply_to=exact.id)
    assert ctx.store.resolve_reply_target(wrong_place) is None

    delayed = record_send(ctx, teaching, WECHAT, "原发件", at, receipt="delayed-receipt")
    late_echo = await receive(ctx, WECHAT, "实际回显", ctx.now() - timedelta(minutes=1),
                              key="nested:delayed-receipt", self_echo=True)
    search, = ctx.store.search_timeline(evt_ids=[late_echo.id], before=at + timedelta(minutes=1))
    assert search.snd_id == delayed.id
    assert not ctx.store.search_timeline(evt_ids=[late_echo.id], since=ctx.now() - timedelta(minutes=2))

    record_send(ctx, teaching, WECHAT, "收到", at)
    near_send = record_send(ctx, teaching, WECHAT, "收到", at + timedelta(seconds=100))
    near_echo = await receive(ctx, WECHAT, " 收到 ", at + timedelta(seconds=101), self_echo=True)
    nearest, = ctx.store.search_timeline(evt_ids=[near_echo.id])
    assert nearest.snd_id == near_send.id


@pytest.mark.asyncio
async def test_never_is_redacted_and_owner_context_does_not_cross_places(ctx, monkeypatch):
    director = ctx.nodes.director()
    bills = manager(ctx, "财务", "nd_facts_bills")
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    ctx.config.current.judges.context_fields = ["history"]
    start = ctx.now() - timedelta(minutes=2)
    private = "这月账单的秘密金额为 888889"
    request = record_send(ctx, bills, WECHAT, private, start, topic="账单", labels=[Label(info_class="money")])
    echo = await receive(ctx, WECHAT, private, start + timedelta(seconds=1), self_echo=True)
    ask = record_ask(ctx, bills, 471)
    console = record_send(ctx, bills, CONSOLE, "控制台私密计划", start, topic="计划",
                          labels=[Label(info_class="readonly_private")])
    incoming = await receive(ctx, WECHAT, "你能帮我做吗", reply_to=echo.id)
    batch = ctx.store.batches.require(incoming.bat_id)
    batch.tags = initial_tags(ctx, incoming)
    b2 = read_judge_context(ctx, batch, [incoming], ctx.config.current)
    line, = b2.history
    assert line.text == "[助手曾发出私密通知（主题：账单）]" and line.speaker_name == "助手"

    saved = await run_delivery(ctx, delivery_for(director, incoming, place=WECHAT))
    context = saved.context
    assert context.replied_message.snd_id == request.id and context.replied_message.redacted
    assert private not in context.model_dump_json()
    assert bills.id in context.replied_message.text
    assert [(item.snd_id, item.redacted) for item in context.other_owner_notices] == [(console.id, True)]
    assert [(item.ask_id, item.code) for item in context.open_asks] == [(ask.id, ask.code)]
    assert "money" not in {label.info_class for label in ctx.store.nodes.require(director.id).seen_labels}
    assert not ctx.store.get_delivery_labels(saved.id)

    next_event = record_event(ctx, WECHAT, "收到", ctx.now() + timedelta(seconds=1))
    next_delivery = await run_delivery(ctx, delivery_for(director, next_event, place=WECHAT))
    assert next_delivery.context is None
    local = record_send(ctx, director, GROUP, "同群回复", start + timedelta(seconds=2))
    group_event = record_event(ctx, GROUP, "群聊", ctx.now(), reply_to=echo.id)
    group = await run_delivery(ctx, delivery_for(director, group_event, place=GROUP))
    assert [item.snd_id for item in group.context.recent_messages] == [local.id]
    assert group.context.replied_message is None
    assert group.context.open_asks == group.context.other_owner_notices == []
    note = await run_delivery(ctx, delivery_for(director, place=WECHAT).model_copy(update={"expect": "note"}))
    assert note.context is None


@pytest.mark.asyncio
async def test_read_tools_search_and_enforce_roles(ctx, active_delivery):
    director, director_delivery = active_delivery
    teaching = manager(ctx, places=[GROUP])
    bills = manager(ctx, "财务", "nd_facts_bills")
    chat = ctx.store.nodes.put(NodeCard(id="nd_chat", name="群发言人", kind="chat", scope="群聊", places=[GROUP]))
    old = ctx.now() - timedelta(days=40)
    target = record_event(ctx, GROUP, "GPU 原话 PLAN", old)
    record_event(ctx, GROUP, "旧 GPU plan", old + timedelta(days=1))
    hidden = record_event(ctx, CONSOLE, "GPU 身份资料", old)
    authorized_ref = record_event(ctx, TEACHER, "来源编号授权", old)
    record_event(ctx, TEACHER, "来源同场所的无关消息", old)
    ctx.store.deliveries.put(delivery_for(teaching, place=WECHAT, status="finished"))
    ctx.store.deliveries.put(delivery_for(teaching, place="sim_qq:unsubmitted", status="queued"))
    teaching_delivery = ctx.store.deliveries.put(delivery_for(teaching, place=GROUP, status="submitted",
        facts={"source_refs": [authorized_ref.id]}))
    chat_delivery = ctx.store.deliveries.put(delivery_for(chat, place=GROUP, status="submitted"))
    ask = record_ask(ctx, teaching, 25)
    record_ask(ctx, bills, 26)
    record_ask(ctx, teaching, 27, status="answered")
    different_person = ctx.store.persons.list(is_owner=False)[0]
    for node, title in ((teaching, "课程 GPU Plan"), (bills, "报销核对")):
        ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id="test", owner_node=node.id, title=title,
            brief="尚待确认", status="running", updated_at=ctx.now()))
    own_notice = record_send(ctx, teaching, WECHAT, "Weekly GPU Update", old, topic="课程")
    record_send(ctx, teaching, None, "晚间代办", old, target=OwnerTarget(owner_tier="nightly"), status="deferred")
    record_send(ctx, teaching, None, "本人直接通知", old, target=PersonTarget(person_id=ctx.owner().id), status="dry_run")
    record_send(ctx, teaching, None, "其他人", old, target=PersonTarget(person_id=different_person.id), status="dry_run")
    record_send(ctx, bills, CONSOLE, "私密金额 99887766", old, topic="报销", labels=[Label(info_class="money")])

    def tool(node, delivery, name, **args):
        return invoke(ctx, node, delivery, name, **args)

    result = await tool(chat, chat_delivery, "context.messages", place_key=GROUP, query="gPu PLAN",
                        since=old.isoformat(), limit=1)
    assert result["truncated"] and result["total_matched"] == 2
    result = await tool(teaching, teaching_delivery, "context.messages", place_key=WECHAT, query="update")
    assert result["items"][0]["snd_id"] == own_notice.id
    result = await tool(teaching, teaching_delivery, "context.messages", evt_ids=[target.id, authorized_ref.id])
    assert {item["evt_id"] for item in result["items"]} == {target.id, authorized_ref.id}
    result = await tool(director, director_delivery, "context.messages", evt_ids=[hidden.id])
    assert result["items"][0]["text"] == "GPU 身份资料"

    result = await tool(teaching, teaching_delivery, "context.notices")
    assert result["by_node"] == {teaching.id: 3}
    assert [(item["ask_id"], item["code"]) for item in result["open_asks"]] == [(ask.id, 25)]
    result = await tool(director, director_delivery, "context.notices", query="报销")
    assert result["notices"][0]["redacted"] and len(result["open_asks"]) == 2
    for name, collection in (("context.notices", "notices"), ("context.messages", "items")):
        result = await tool(director, director_delivery, name, query="99887766")
        assert result[collection] == []
    assert not any(label.info_class == "money" for label in ctx.store.nodes.require(director.id).seen_labels)

    result = await tool(teaching, teaching_delivery, "task.list", status="running", query="gpu plan")
    assert len(result["tasks"]) == 1 and result["tasks"][0]["owner_node"] == teaching.id
    result = await tool(director, director_delivery, "task.list", status="running")
    assert len(result["tasks"]) == 2

    for node, delivery, name, args in [
        (chat, chat_delivery, "context.messages", {}),
        (chat, chat_delivery, "context.messages", {"place_key": GROUP, "evt_ids": [hidden.id]}),
        (chat, chat_delivery, "context.messages", {"place_key": CONSOLE}),
        (chat, chat_delivery, "context.notices", {}),
        (chat, chat_delivery, "task.list", {}),
        (teaching, teaching_delivery, "context.messages", {"place_key": CONSOLE}),
        (teaching, teaching_delivery, "context.messages", {"place_key": TEACHER}),
        (teaching, teaching_delivery, "context.messages", {"place_key": "sim_qq:unsubmitted"}),
        (teaching, teaching_delivery, "context.messages", {"evt_ids": [target.id, hidden.id]}),
        (teaching, teaching_delivery, "context.notices", {"from_node": bills.id}),
        (teaching, teaching_delivery, "task.list", {"owner_node": bills.id}),
    ]:
        with pytest.raises(AgentError) as exc:
            await tool(node, delivery, name, **args)
        assert exc.value.error.code == "forbidden"
    summaries = [entry.summary for entry in ctx.store.journal.list(action="tool_call", limit=None)]
    assert any("查看了任务列表" in summary and "返回" in summary for summary in summaries)


@pytest.mark.asyncio
async def test_manager_isolated_on_shared_owner_place_and_open_asks_delta_cache(ctx, monkeypatch):
    director = ctx.nodes.director()
    teaching = manager(ctx, "教学与助教", "nd_facts_teaching")
    life = manager(ctx, "生活与亲友", "nd_facts_life")
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    start = ctx.now() - timedelta(minutes=5)
    life_notice = record_send(ctx, life, WECHAT, "生活私人提醒：晚上记得买菜", start, topic="生活")
    teaching_notice = record_send(ctx, teaching, WECHAT, "教学提醒：陈老师要表格", start + timedelta(seconds=1), topic="教学")
    unrelated_owner = record_event(ctx, WECHAT, "今晚别忘了买菜", start + timedelta(seconds=2))
    ask1 = record_ask(ctx, teaching, 501)

    # Director Turn 1 (window): sees both notices and open ask1.
    turn1_evt = record_event(ctx, WECHAT, "帮我处理一下教学的", start + timedelta(seconds=10))
    turn1 = await run_delivery(ctx, delivery_for(director, turn1_evt, place=WECHAT))
    assert turn1.context.mode == "window"
    assert {row.snd_id for row in turn1.context.recent_messages if row.snd_id} == {life_notice.id, teaching_notice.id}
    assert [(a.ask_id, a.code) for a in turn1.context.open_asks] == [(ask1.id, 501)]

    # Director Turn 2 (delta, unchanged open_asks, no new unseen messages): context is truly empty for KV-cache hit.
    turn2_evt = record_event(ctx, WECHAT, "好的继续", start + timedelta(seconds=20))
    turn2 = await run_delivery(ctx, delivery_for(director, turn2_evt, place=WECHAT))
    assert turn2.context is None

    # Director Turn 3 (delta, new ask opened): open_asks re-injected with both asks.
    ask2 = record_ask(ctx, life, 502)
    turn3_evt = record_event(ctx, WECHAT, "还有啥请示吗", start + timedelta(seconds=30))
    turn3 = await run_delivery(ctx, delivery_for(director, turn3_evt, place=WECHAT))
    assert {a.ask_id for a in turn3.context.open_asks} == {ask1.id, ask2.id}

    # Handoff of owner's WeChat reply to teaching manager: MUST NOT leak life's notice or unrelated owner chat!
    handoff = await run_delivery(ctx, delivery_for(teaching, turn1_evt, place=WECHAT))
    assert [row.snd_id for row in handoff.context.recent_messages] == [teaching_notice.id]
    assert all(row.evt_id != unrelated_owner.id for row in handoff.context.recent_messages)

    # Manager calling context.messages on shared WECHAT place also stays isolated to its own sends/delivered events.
    active = ctx.store.deliveries.put(delivery_for(teaching, place=WECHAT, status="submitted"))
    res = await invoke(ctx, teaching, active, "context.messages", place_key=WECHAT)
    returned_sends = {item.get("snd_id") for item in res["items"] if item.get("snd_id")}
    returned_evts = {item.get("evt_id") for item in res["items"] if item.get("evt_id")}
    assert teaching_notice.id in returned_sends
    assert life_notice.id not in returned_sends
    assert unrelated_owner.id not in returned_evts
    with pytest.raises(AgentError) as exc:
        await invoke(ctx, teaching, active, "context.messages", evt_ids=[unrelated_owner.id])
    assert exc.value.error.code == "forbidden"


def test_console_presentation_redacts_context_place_key_and_omitted_summary(ctx):
    owner_account = ctx.owner().accounts[0].account
    raw_place = f"sim_wechat:{owner_account}"
    ctx.store.places.put(PlaceCard(place_key=raw_place, title="老板微信私聊", kind="direct", audience_level=4))
    delivery = Delivery(
        id=new_id("dlv"), trace_id=new_id("bat"), node_id=ctx.nodes.director().id, events=[], expect="reply",
        reply_place=raw_place,
        context=DeliveryContext(
            mode="window",
            recent_messages=[ContextMessage(role="assistant", speaker="助手", text="提醒", place_key=raw_place)],
            omitted_count=3,
            omitted_summary=f"较早前文共 3 条，主要包括 {owner_account} 3 条。",
        ),
    )
    rendered = Presentation(ctx).model(delivery)
    assert rendered.context.recent_messages[0].place_key == "老板微信私聊"
    assert owner_account not in rendered.context.omitted_summary



@pytest.mark.parametrize("source", ["base", "seen", "send", "send_delivery", "cap", "cap_delivery", "trace"])
def test_ask_labels_follow_each_provenance_source(ctx, source):
    node = manager(ctx)
    private = Label(info_class="readonly_private")
    delivery = ctx.store.deliveries.put(delivery_for(node, place=GROUP, status="finished"))
    ask = record_ask(ctx, node, 602)
    ask.trace_id = delivery.trace_id
    if source in ("base", "seen"):
        setattr(node, f"{source}_labels", [private, private])
        ctx.store.nodes.put(node)
    if source in ("send_delivery", "cap_delivery", "trace"):
        ctx.store.append_delivery_labels(delivery.id, [private, private])
    if source in ("send", "send_delivery"):
        blocked = record_send(ctx, node, GROUP, "申请发送", ctx.now(), status="blocked",
                              dlv_id=delivery.id, labels=[private] if source == "send" else [])
        ask.blocks = SendBlock(snd_id=blocked.id)
    if source in ("cap", "cap_delivery"):
        blocked = ctx.store.cap_calls.put(CapCall(id=new_id("cap"), trace_id=ask.trace_id, from_node=node.id,
            dlv_id=delivery.id, capability_id="fixture", args={}, status="waiting_ask",
            labels=[private] if source == "cap" else []))
        ask.blocks = CapBlock(cap_id=blocked.id)
    unrelated = delivery_for(ctx.nodes.director(), place=GROUP, status="finished")
    unrelated.trace_id = ask.trace_id
    ctx.store.deliveries.put(unrelated)
    ctx.store.append_delivery_labels(unrelated.id, [Label(info_class="unrelated")])
    assert ask_labels(ctx.store, ctx.store.asks.put(ask)) == [private]


@pytest.mark.parametrize("legacy_id", [False, True])
@pytest.mark.asyncio
async def test_core_ask_notice_inherits_owner_and_private_labels(ctx, monkeypatch, legacy_id):
    director, node = ctx.nodes.director(), manager(ctx)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    private = Label(info_class="readonly_private")
    node.base_labels = [private]
    ctx.store.nodes.put(node)
    at = ctx.now() - timedelta(seconds=10)
    ask = record_ask(ctx, node, 603)
    ask.question, ask.options = "隐私问题原文", ["隐私选项原文"]
    ctx.store.asks.put(ask)
    notice = record_send(ctx, None, WECHAT, f"{ask.question} {ask.options[0]}", at,
                         topic=ask.options[0] if legacy_id else "请示",
                         snd_id="snd_legacy_notice" if legacy_id else f"snd_notice_{ask.id}")
    if legacy_id:
        ctx.gate.meta_put(f"gate:ask_notice:{ask.id}", {"snd_id": notice.id})

    owned, = ctx.store.recent_owner_sends(from_node=node.id)
    assert (owned.from_node, owned.from_node_name, owned.speaker, owned.labels) == (
        node.id, node.name, node.name, [private])
    assert ctx.store.recent_owner_sends(from_node="core") == []
    judged = history_message(ctx, owned, ())
    assert judged.sender_is_assistant and judged.text == "[助手曾发出私密通知（主题：请示）]"

    anchor = record_event(ctx, WECHAT, "查看请示", at + timedelta(seconds=1))
    saved = await run_delivery(ctx, delivery_for(director, anchor, place=WECHAT))
    item, = saved.context.recent_messages
    summary, = saved.context.open_asks
    assert item.redacted and item.snd_id == notice.id
    assert f"#{ask.code}" in summary.question and node.id in summary.question and summary.options == []
    assert ask.question not in saved.context.model_dump_json() and ask.options[0] not in saved.context.model_dump_json()
    assert ctx.store.get_delivery_labels(saved.id) == []
    assert ctx.store.nodes.require(director.id).seen_labels == []
    ctx.config.current.runtime.context_max_messages = 0
    omitted, _, _ = make_context(ctx, director, saved, "omitted-ask", [anchor])
    assert "请示" in omitted.omitted_summary and ask.options[0] not in omitted.omitted_summary

    for caller in (director, node):
        active = ctx.store.deliveries.put(delivery_for(caller, place=WECHAT, status="submitted"))
        result = await invoke(ctx, caller, active, "context.notices")
        message, = result["notices"]
        entry, = result["open_asks"]
        if caller.id == director.id:
            assert message["redacted"] and entry["options"] == []
            assert ask.question not in json.dumps(result, ensure_ascii=False)
            assert ctx.store.get_delivery_labels(active.id) == []
            filtered = await invoke(ctx, caller, active, "context.notices", topic=ask.options[0], include_asks=False)
            assert filtered["notices"] == [] and filtered["by_node"] == {}
        else:
            assert result["by_node"] == {node.id: 1} and message["text"] == notice.content[0].text
            assert (entry["question"], entry["options"]) == (ask.question, ask.options)
            assert ctx.store.get_delivery_labels(active.id) == [private]


@pytest.mark.parametrize("surface", ["delivery", "tool"])
@pytest.mark.asyncio
async def test_visible_open_asks_charge_labels_without_notice(ctx, monkeypatch, surface):
    director, node = ctx.nodes.director(), manager(ctx)
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    label = Label(info_class="ask_visible")
    ctx.store.rules.put(Rule(info_class=label.info_class, min_level=3, scope="global"))
    node.seen_labels = [label]
    ctx.store.nodes.put(node)
    ask = record_ask(ctx, node, 604)
    if surface == "delivery":
        event = record_event(ctx, CONSOLE, "查看请示", ctx.now())
        delivery = await run_delivery(ctx, delivery_for(director, event, place=CONSOLE))
        found, = delivery.context.open_asks
        assert found.question == ask.question
    else:
        delivery = ctx.store.deliveries.put(delivery_for(director, place=CONSOLE, status="submitted"))
        result = await invoke(ctx, director, delivery, "context.notices")
        assert result["notices"] == []
        assert result["open_asks"][0]["question"] == ask.question
    assert ctx.store.get_delivery_labels(delivery.id) == [label]
    assert ctx.store.nodes.require(director.id).seen_labels == [label]


@pytest.mark.asyncio
async def test_console_scrubs_referenced_accounts_options_and_audit_place_keys(ctx, active_delivery):
    director, delivery = active_delivery
    group = "sim_qq:group:849201"
    direct = "sim_wechat:untitled-account"
    account, fellow_account = "unknown-contact-823", "unknown-contact-824"
    event = record_event(ctx, group, f"请核对 {account} 和 {fellow_account}", ctx.now(),
                         sender=Sender(account=account, display_name=f"  {account}  "))
    other = event.model_copy(update={"id": new_id("evt"), "dedup_key": "other-823",
        "sender": Sender(account=fellow_account, display_name=fellow_account)})
    ctx.store.events.put(other)
    row = ctx.store.search_timeline(evt_ids=[event.id])[0]
    assert row.speaker == "未登记的人"

    msg = ContextMessage(role="other", speaker=account, text=row.text, evt_id=event.id, place_key=group)
    delivery.context = DeliveryContext(recent_messages=[msg],
        other_owner_notices=[msg.model_copy(update={"place_key": "sim_wechat:trace-only@chatroom"})],
        replied_message=msg.model_copy(update={"place_key": direct}),
        open_asks=[OpenAskSummary(ask_id="ask_example", code=5, from_node="core",
                                  question="请选", options=[account, fellow_account])])
    rendered = Presentation(ctx).model(delivery)
    assert rendered.context.recent_messages[0].place_key == "未登记的群聊"
    assert rendered.context.other_owner_notices[0].place_key == "未登记的群聊"
    assert rendered.context.replied_message.place_key == "未登记的场所"
    assert rendered.context.open_asks[0].options == ["未登记的人", "未登记的人"]
    assert all(value not in rendered.model_dump_json() for value in (account, fellow_account, group, direct))
    ask = record_ask(ctx, director, 605)
    ask.trace_id, ask.options = event.bat_id, [f"核对 {account}"]
    assert Presentation(ctx).model(ask).options == ["核对 未登记的人"]

    await invoke(ctx, director, delivery, "context.messages", place_key=group, evt_ids=[event.id])
    audit, = ctx.store.journal.list(trace_id=delivery.trace_id, action="tool_call")
    shown = Presentation(ctx).model(audit).detail
    assert shown["arguments"]["place_key"] == shown["result"]["items"][0]["place_key"] == "未登记的群聊"
    assert all(value not in json.dumps(shown, ensure_ascii=False) for value in (account, fellow_account, group))


@pytest.mark.asyncio
async def test_configured_owner_place_is_isolated_for_manager_and_chat(ctx, monkeypatch, demo_config):
    gate_file = demo_config / "gate.yaml"
    import yaml
    data = yaml.safe_load(gate_file.read_text())
    data["owner_private_places"] = [GROUP]
    gate_file.write_text(yaml.safe_dump(data))
    assert ctx.config.reload() and ctx.is_owner_place(GROUP)
    assert not ctx.is_owner_place(TEACHER)
    director, node = ctx.nodes.director(), manager(ctx, places=[GROUP])
    chat = ctx.store.nodes.put(NodeCard(id="nd_private_chat", name="发言人", kind="chat", scope="群聊", places=[GROUP]))
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    start = ctx.now() - timedelta(seconds=30)
    own = record_send(ctx, node, GROUP, "部门自己的通知", start)
    chat_send = record_send(ctx, chat, GROUP, "发言人自己的通知", start + timedelta(seconds=1))
    hidden = record_event(ctx, GROUP, "其他消息", start + timedelta(seconds=2))
    delivered = record_event(ctx, GROUP, "派给当前节点的前文", start + timedelta(seconds=3))
    anchor = record_event(ctx, GROUP, "新问题", start + timedelta(seconds=4))
    assert {row.snd_id for row in ctx.store.recent_owner_sends()} == {own.id, chat_send.id}
    assert ctx.gate.owner_target(own)

    for caller, send in ((node, own), (chat, chat_send)):
        previous = delivery_for(caller, delivered, place=GROUP, status="finished")
        ctx.store.deliveries.put(previous)
        saved = await run_delivery(ctx, delivery_for(caller, anchor, place=GROUP))
        assert {item.snd_id for item in saved.context.recent_messages if item.snd_id} == {send.id}
        assert {item.evt_id for item in saved.context.recent_messages if item.evt_id} == {delivered.id}
        active = ctx.store.deliveries.put(delivery_for(caller, delivered, place=GROUP, status="submitted"))
        result = await invoke(ctx, caller, active, "context.messages", place_key=GROUP)
        assert {item["snd_id"] for item in result["items"] if "snd_id" in item} == {send.id}
        expected_events = {delivered.id, anchor.id} if caller.kind == "manager" else {delivered.id}
        assert {item["evt_id"] for item in result["items"] if "evt_id" in item} == expected_events
        with pytest.raises(AgentError, match="可见的消息"):
            await invoke(ctx, caller, active, "context.messages", place_key=GROUP, evt_ids=[hidden.id])

    director_delivery = await run_delivery(ctx, delivery_for(director, anchor, place=GROUP))
    assert hidden.id in {item.evt_id for item in director_delivery.context.recent_messages}


def test_sqlite_timeline_indexes_and_exact_receipt_recovery(ctx, monkeypatch):
    store = ctx.store
    plan = [row[-1] for row in store.db.execute(f"EXPLAIN QUERY PLAN SELECT {SEND_TIME} FROM sends s")]
    assert sum("SEARCH j USING INDEX ix_journal_send" in step for step in plan) == 2, plan
    assert not any("USE TEMP B-TREE" in step for step in plan), plan
    plan = [row[-1] for row in store.db.execute(
        "EXPLAIN QUERY PLAN SELECT data FROM deliveries WHERE json_extract(data,'$.node_id') = ?",
        ("nd_fixture",))]
    assert any("SEARCH deliveries USING INDEX ix_deliveries_node_id" in step for step in plan), plan

    node = manager(ctx)
    at = ctx.now() - timedelta(days=90)
    send = record_send(ctx, node, WECHAT, "旧发送", at, receipt="exact-receipt")
    echo = record_event(ctx, WECHAT, "延迟很久才到达的回显", at + timedelta(days=20),
                        key="exact-receipt", self_echo=True)
    other = record_event(ctx, WECHAT, "同样是历史消息", at + timedelta(seconds=1), key="old-other")
    calls = []
    timeline = store._timeline

    def bounded(places, since=None, before=None):
        calls.append((since, before))
        assert since is not None and before is not None and before - since <= 2 * ECHO_WINDOW
        return timeline(places, since, before)

    monkeypatch.setattr(store, "_timeline", bounded)
    sql = []
    store.db.set_trace_callback(sql.append)
    try:
        reply = record_event(ctx, WECHAT, "回复发送", ctx.now(), reply_to=f"outer:{send.channel_message_id}")
        row = store.resolve_reply_target(reply)
        assert (row.snd_id, row.evt_id, row.at) == (send.id, echo.id, at)
        for ref in (other.id, other.dedup_key, "old-other"):
            reply = record_event(ctx, WECHAT, "回复前文", ctx.now(), reply_to=ref)
            assert store.resolve_reply_target(reply).evt_id == other.id
    finally:
        store.db.set_trace_callback(None)
    assert calls == [(at, at), *((other.occurred_at, other.occurred_at),) * 3]
    sql = [statement for statement in sql if statement.lstrip().startswith("SELECT")]
    for index, query_part in (("ix_events_dedup_key", "'$.dedup_key') IN (SELECT"),
                              ("ix_sends_channel_message_id", "'$.channel_message_id') IN (SELECT")):
        plans = [row[-1] for statement in sql if query_part in statement
                 for row in store.db.execute("EXPLAIN QUERY PLAN " + statement)]
        assert any(index in step and "SEARCH" in step for step in plans), plans
    assert not any("substr(json_extract(data,'$.dedup_key')" in statement for statement in sql)


def test_reply_legacy_receipts_match_both_directions_in_bounded_fallback(ctx, monkeypatch):
    node, store = manager(ctx), ctx.store
    at = ctx.now() - timedelta(minutes=1)
    send = record_send(ctx, node, WECHAT, "带前缀的旧收据", at, receipt="legacy:nested:opaque-reference")
    timeline = store._timeline
    windows = []

    def capture(places, since=None, before=None):
        windows.append((since, before))
        return timeline(places, since, before)

    monkeypatch.setattr(store, "_timeline", capture)
    for ref in ("opaque-reference", "outer:legacy:nested:opaque-reference"):
        reply = record_event(ctx, WECHAT, "回复旧收据", ctx.now(), reply_to=ref)
        assert store.resolve_reply_target(reply).snd_id == send.id
    since, before = windows[0]
    assert before - since == timedelta(days=30)
    assert windows[1] == (at, at)


@pytest.mark.asyncio
async def test_delta_uses_overlap_with_dedup_for_late_whole_second_events(ctx, monkeypatch):
    node = ctx.nodes.director()
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    at = ctx.now().replace(microsecond=0)
    first = record_event(ctx, WECHAT, "上一轮", at + timedelta(microseconds=750000))
    await run_delivery(ctx, delivery_for(node, first, place=WECHAT))
    late = record_event(ctx, WECHAT, "只有整秒时间戳，后入库", at)
    old = record_event(ctx, WECHAT, "回退窗之外", at - timedelta(seconds=6))
    second = record_event(ctx, WECHAT, "下一轮", at + timedelta(seconds=2))
    saved = await run_delivery(ctx, delivery_for(node, second, place=WECHAT))
    assert saved.context.mode == "delta"
    assert [item.evt_id for item in saved.context.recent_messages] == [late.id]
    third = record_event(ctx, WECHAT, "第三轮", at + timedelta(seconds=3))
    assert (await run_delivery(ctx, delivery_for(node, third, place=WECHAT))).context is None
    ref = ctx.store.nodes.require(node.id).session_ref
    assert old.id not in ctx.store.context_watermark(ref, WECHAT).keys


def test_timeline_retains_send_time_and_excludes_unordered_same_second_send(ctx):
    node = manager(ctx)
    at = ctx.now().replace(microsecond=0)
    send = record_send(ctx, node, WECHAT, "发送时间优先", at + timedelta(seconds=1), receipt="skewed")
    echo = record_event(ctx, WECHAT, "较早的回显时钟", at - timedelta(seconds=2), key="skewed", self_echo=True)
    prior = record_event(ctx, WECHAT, "同秒较早入库的消息", at)
    anchor = record_event(ctx, WECHAT, "锚点", at)
    same_second = record_send(ctx, node, WECHAT, "不确定先后的发件", at)
    record_event(ctx, WECHAT, "同秒较晚入库的消息", at)
    rows = ctx.store.place_timeline_before(WECHAT, anchor=anchor)
    assert [row.evt_id for row in rows] == [prior.id]
    assert same_second.id not in {row.snd_id for row in rows}
    matched, = ctx.store.search_timeline(evt_ids=[echo.id])
    assert (matched.snd_id, matched.at) == (send.id, at + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_partial_open_asks_do_not_advance_full_fingerprint(ctx, monkeypatch):
    director, large, small = ctx.nodes.director(), manager(ctx), manager(ctx, "小组", "nd_small")
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    small_label, large_label = Label(info_class="small_ask"), Label(info_class="large_ask")
    for node, label in ((small, small_label), (large, large_label)):
        node.seen_labels = [label]
        ctx.store.nodes.put(node)
    at = ctx.now()
    record_ask(ctx, small, 610)
    ask = record_ask(ctx, large, 609)
    ask.question = "需要补发的第二条请示" * 45
    ctx.store.asks.put(ask)
    cfg = ctx.config.current.runtime
    cfg.context_max_chars = 400
    first = record_event(ctx, CONSOLE, "预算用完前能放一项", at)
    saved = await run_delivery(ctx, delivery_for(director, first, place=CONSOLE))
    ref = ctx.store.nodes.require(director.id).session_ref
    assert [item.code for item in saved.context.open_asks] == [610]
    assert ctx.store.get_delivery_labels(saved.id) == [small_label]
    assert ctx.store.context_watermark(ref, OPEN_ASKS_WM) is None

    cfg.context_max_chars = 2000
    second = record_event(ctx, CONSOLE, "预算增大后继续", at + timedelta(seconds=1))
    saved = await run_delivery(ctx, delivery_for(director, second, place=CONSOLE))
    assert [item.code for item in saved.context.open_asks] == [610, 609]
    assert set(label.info_class for label in ctx.store.get_delivery_labels(saved.id)) == {
        small_label.info_class, large_label.info_class}
    assert ctx.store.context_watermark(ref, OPEN_ASKS_WM) is not None
    third = record_event(ctx, CONSOLE, "两项都已经交付", at + timedelta(seconds=2))
    assert (await run_delivery(ctx, delivery_for(director, third, place=CONSOLE))).context is None


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.asyncio
async def test_chat_history_checks_audience_before_recording_labels(ctx, monkeypatch, registered):
    place = GROUP if registered else "sim_qq:unregistered-audience"
    if registered:
        card = ctx.store.places.require(place)
        card.audience_level = 1
        ctx.store.places.put(card)
    director = ctx.nodes.director()
    chat = ctx.store.nodes.put(NodeCard(id="nd_audience_chat", name="群发言人", kind="chat",
                                      scope="群聊", places=[place]))
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    at = ctx.now() - timedelta(seconds=25)
    public = Label(info_class="public_history")
    high = Label(info_class="high_history")
    ctx.store.rules.put(Rule(info_class=public.info_class, min_level=1 if registered else 0, scope="global"))
    ctx.store.rules.put(Rule(info_class=high.info_class, min_level=2 if registered else 1, scope="global"))
    safe = record_send(ctx, director, place, "公开的消息正文", at, labels=[public])
    private = [record_send(ctx, author, place, f"不得展开的消息正文 {i}", at + timedelta(seconds=i + 1),
                           labels=[label])
               for i, (author, label) in enumerate(((director, high), (director, Label(info_class="unknown_history")),
                                                   (chat, Label(info_class="readonly_private"))))]
    anchor = record_event(ctx, place, "新消息", at + timedelta(seconds=8))
    saved = await run_delivery(ctx, delivery_for(chat, anchor, place=place))
    history = {item.snd_id: item for item in saved.context.recent_messages}
    assert history[safe.id].text == safe.content[0].text and not history[safe.id].redacted
    for send in private:
        assert history[send.id].redacted and "超出本场所的可见等级" in history[send.id].text
    assert ctx.store.get_delivery_labels(saved.id) == [public]
    active = ctx.store.deliveries.put(delivery_for(chat, place=place, status="submitted"))
    hidden = await invoke(ctx, chat, active, "context.messages", place_key=place, query="不得展开的消息正文")
    assert hidden["items"] == [] and hidden["total_matched"] == 0
    result = await invoke(ctx, chat, active, "context.messages", place_key=place)
    assert {item["snd_id"] for item in result["items"] if item.get("redacted")} == {send.id for send in private}
    assert ctx.store.get_delivery_labels(active.id) == [public]
    assert ctx.store.nodes.require(chat.id).seen_labels == [public]


@pytest.mark.asyncio
async def test_manager_history_scope_for_handoff_cancel_and_owner_readonly(ctx, monkeypatch):
    node, director = manager(ctx, places=[GROUP]), ctx.nodes.director()
    monkeypatch.setattr(ctx.runtime.backend, "script", lambda *_: [])
    at = ctx.now()
    forwarded_place, cancelled_place, handled_place = (
        "sim_qq:forwarded-group", "sim_qq:cancelled-group", "sim_qq:handled-group")
    forwarded_event = record_event(ctx, forwarded_place, "已转交的原始消息", at)
    forwarded = ctx.store.deliveries.put(delivery_for(node, forwarded_event, place=forwarded_place, status="submitted"))
    result = await invoke(ctx, node, forwarded, "route.handoff", node_id=director.id, reason="退回主任")
    await ctx.runtime.workers[director.id]
    assert ctx.store.deliveries.require(result["dlv_id"]).origin_dlv_id == forwarded.id

    cancelled_event = record_event(ctx, cancelled_place, "未处理的消息", at)
    ctx.store.deliveries.put(delivery_for(node, cancelled_event, place=cancelled_place, status="cancelled"))
    handled = record_event(ctx, handled_place, "曾正式处理", at)
    ctx.store.deliveries.put(delivery_for(node, handled, place=handled_place, status="finished"))
    readonly = record_event(ctx, TEACHER, "只读渠道已派送", at)
    source = record_event(ctx, TEACHER, "只读渠道来源", at)
    unassigned = record_event(ctx, TEACHER, "只读渠道无关原话", at)
    ctx.store.deliveries.put(delivery_for(node, readonly, place=TEACHER, status="finished",
                                        facts={"source_refs": [source.id]}))
    active = ctx.store.deliveries.put(delivery_for(node, place=GROUP, status="submitted"))

    for place in (forwarded_place, cancelled_place, TEACHER):
        with pytest.raises(AgentError, match="可见的场所"):
            await invoke(ctx, node, active, "context.messages", place_key=place)
    for event in (cancelled_event, unassigned):
        with pytest.raises(AgentError, match="可见的消息"):
            await invoke(ctx, node, active, "context.messages", evt_ids=[event.id])
    refs = [forwarded_event.id, readonly.id, source.id]
    result = await invoke(ctx, node, active, "context.messages", evt_ids=refs)
    assert {item["evt_id"] for item in result["items"]} == set(refs)
    result = await invoke(ctx, node, active, "context.messages", place_key=handled_place)
    assert result["items"][0]["evt_id"] == handled.id

    current = ctx.store.deliveries.put(delivery_for(node, place=TEACHER, status="submitted"))
    result = await invoke(ctx, node, current, "context.messages", place_key=TEACHER)
    assert unassigned.id in {item["evt_id"] for item in result["items"]}
    node.places.append(TEACHER)
    ctx.store.nodes.put(node)
    result = await invoke(ctx, node, active, "context.messages", place_key=TEACHER)
    assert unassigned.id in {item["evt_id"] for item in result["items"]}


async def test_manager_can_verify_updates_in_routed_external_readonly_place(ctx):
    from hypo_agent.switchboard.state import initial_tags
    from hypo_agent.schema import Route

    node = manager(ctx, places=[GROUP])
    origin = record_event(ctx, TEACHER, "老师安排了习题", ctx.now())
    latest = record_event(ctx, TEACHER, "老师更新了习题", ctx.now())
    tags = initial_tags(ctx, origin)
    tags.route = Route(action="direct", node_id=node.id, reason="归属明确且需要处理")
    handled = delivery_for(node, origin, place=TEACHER, status="finished").model_copy(update={"tags": tags})
    ctx.store.deliveries.put(handled)
    active = ctx.store.deliveries.put(delivery_for(node, place=GROUP, status="submitted"))
    result = await invoke(ctx, node, active, "context.messages", place_key=TEACHER)
    assert latest.id in {item["evt_id"] for item in result["items"]}
    ctx.store.deliveries.put(delivery_for(ctx.nodes.director(), status="submitted",
        facts={"handoff_reason": "已移交"}).model_copy(update={"origin_dlv_id": handled.id}))
    with pytest.raises(AgentError, match="可见的场所"):
        await invoke(ctx, node, active, "context.messages", place_key=TEACHER)
    current = ctx.store.deliveries.put(delivery_for(node, place=GROUP, status="submitted",
        facts={"source_refs": [origin.id]}))
    result = await invoke(ctx, node, current, "context.messages", place_key=TEACHER)
    assert latest.id in {item["evt_id"] for item in result["items"]}
    ctx.config.current.gate.owner_private_places = [TEACHER]
    with pytest.raises(AgentError, match="可见的场所"):
        await invoke(ctx, node, current, "context.messages", place_key=TEACHER)


def test_console_preserves_chat_words_and_structural_fields(ctx):
    director = ctx.nodes.director()
    delivery = delivery_for(director, place=CONSOLE)
    delivery.context = DeliveryContext(mode="delta", recent_messages=[
        ContextMessage(role="other", speaker="open", text="ok open chat"),
        ContextMessage(role="assistant", speaker="chat", text="open"),
    ])
    presented = Presentation(ctx).model(delivery).context
    assert presented.mode == "delta"
    assert [(item.role, item.speaker, item.text) for item in presented.recent_messages] == [
        ("other", "open", "ok open chat"), ("assistant", "chat", "open"),
    ]
    ask = record_ask(ctx, director, 611)
    ask.context.guess = "open"
    assert Presentation(ctx).model(ask).context.guess == "等待处理"


def test_omissions_are_computed_after_the_newest_message_is_accepted(ctx, monkeypatch):
    from hypo_agent.runtime import context_inject

    ctx.config.current.runtime.timezone = "UTC"
    director = ctx.nodes.director()
    at = ctx.now() - timedelta(seconds=60)
    for i in range(24):
        record_event(ctx, GROUP, f"旧消息 {i}", at + timedelta(seconds=i))
    latest = record_event(ctx, GROUP, "要优先保留的最新正文", at + timedelta(seconds=25))
    anchor = record_event(ctx, GROUP, "锚点", at + timedelta(seconds=26))
    row, = ctx.store.search_timeline(evt_ids=[latest.id])
    only_latest = DeliveryContext(recent_messages=[context_inject.context_message(ctx.store, director, row)])
    ctx.config.current.runtime.context_max_chars = len(only_latest.model_dump_json())
    summary = context_inject.omitted_summary
    calls = []

    def capture(rows, owner_place, zone):
        calls.append((len(rows), zone.key))
        return summary(rows, owner_place, zone)

    monkeypatch.setattr(context_inject, "omitted_summary", capture)
    context, _, _ = make_context(ctx, director, delivery_for(director, anchor, place=GROUP), "budget", [anchor])
    assert [item.evt_id for item in context.recent_messages] == [latest.id]
    assert calls == [(24, "UTC")]


def test_other_owner_notices_respect_time_floor_after_watermark_key_eviction(ctx):
    director, node = ctx.nodes.director(), manager(ctx)
    at = ctx.now() - timedelta(minutes=5)
    old = record_send(ctx, node, WECHAT, "旧通知", at - timedelta(seconds=5), topic="备忘")
    late = record_send(ctx, node, WECHAT, "回退窗内的新到通知", at - timedelta(seconds=2), topic="备忘")
    seen = record_send(ctx, node, WECHAT, "已读通知", at, topic="备忘")
    ref = "notice-watermark"
    keys = [old.id, *(f"snd_{i}" for i in range(300)), seen.id]
    for replace in (True, False):
        ctx.store.advance_context_watermark(ref, WECHAT, at, keys, replace=replace)
        watermark = ctx.store.context_watermark(ref, WECHAT)
        assert watermark.keys == tuple(keys[-256:])
    anchor = record_event(ctx, CONSOLE, "查看其他场所的通知", ctx.now())
    context, _, _ = make_context(ctx, director, delivery_for(director, anchor, place=CONSOLE), ref, [anchor])
    assert [item.snd_id for item in context.other_owner_notices] == [late.id]


@pytest.mark.parametrize("place,self_echo,name,is_owner,is_assistant", [
    (GROUP, False, "测试同学", False, False),
    (TEACHER, True, "本人", True, False),
    (GROUP, True, "助手", False, True),
])
def test_judge_redacts_private_event_with_its_original_speaker(ctx, place, self_echo, name, is_owner, is_assistant):
    from hypo_agent.schema import FileRef

    at = ctx.now()
    file = ctx.store.files.put(FileRef(id=new_id("fil"), name="仅本人附件", mime="application/pdf", size=12,
        path="private-fixture.pdf", origin="test", labels=[Label(info_class="readonly_private")]))
    sender = Sender(account="private-contact", display_name="测试同学")
    raw = raw_message(ctx, place, "不得展开的原话", at, sender=sender, self_echo=self_echo).model_dump()
    raw["content"] = [Content(type="text", text="不得展开的原话"), Content(type="file", file_id=file.id)]
    event = ctx.store.events.put(Event(**raw, id=new_id("evt"), kind="message", channel_id=place.split(":")[0],
                                       bat_id=new_id("bat"), received_at=at))
    row, = ctx.store.search_timeline(evt_ids=[event.id])
    judged = history_message(ctx, row, (sender.account,))
    assert judged.text == "[含仅本人私密内容的消息]"
    assert (judged.speaker_name, judged.sender_is_owner, judged.sender_is_assistant) == (name, is_owner, is_assistant)
    assert not judged.attachments


@pytest.mark.asyncio
async def test_context_notices_attaches_origin_place_and_followup_status(ctx):
    director = ctx.nodes.director()
    teaching = manager(ctx, places=[TEACHER])
    t0 = ctx.now() - timedelta(minutes=20)
    origin = record_event(ctx, TEACHER, "取件码是啥呀？", t0)
    notice = record_send(ctx, teaching, WECHAT, "老师问取件码。", t0 + timedelta(seconds=10), topic="取件码")
    ctx.store.sends.put(notice.model_copy(update={"source_refs": [origin.id]}))
    # Later owner reply + peer ack in the original place
    record_event(ctx, TEACHER, "刚发你啦", t0 + timedelta(minutes=5), self_echo=True)
    record_event(ctx, TEACHER, "收到谢谢", t0 + timedelta(minutes=6))

    dlv = ctx.store.deliveries.put(delivery_for(director, record_event(ctx, WECHAT, "今天还有啥事", ctx.now()),
                                                place=WECHAT, status="submitted"))
    res = await invoke(ctx, director, dlv, "context.notices", limit=10)
    matched = next(n for n in res["notices"] if n["snd_id"] == notice.id)
    assert matched["origin_place_key"] == TEACHER
    assert "原会话此后有 2 条新消息" in matched["followup"]
    assert "本人已于" in matched["followup"]
    assert "刚发你啦" in matched["followup"] and "收到谢谢" in matched["followup"]

    # Non-director manager must not see followup on owner-private place
    dlv_mgr = ctx.store.deliveries.put(delivery_for(teaching, origin, place=TEACHER, status="submitted"))
    res_mgr = await invoke(ctx, teaching, dlv_mgr, "context.notices", limit=10)
    mgr_notice = next(n for n in res_mgr["notices"] if n["snd_id"] == notice.id)
    assert "followup" not in mgr_notice


@pytest.mark.asyncio
async def test_capability_http_422_surfaces_invalid_request_not_unavailable(ctx):
    import httpx
    from hypo_agent.capability.transports import HttpTransport
    from hypo_agent.schema import Capability, Transport

    def bad_args(_request):
        return httpx.Response(422, json={"error": "invalid_arguments"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(bad_args))
    try:
        transport = HttpTransport(client)
        cap = Capability(
            id="booking.lessons.list", title="查询课程", description="test",
            input_schema={"type": "object"}, output_schema={"type": "object"},
            effect="read", transport=Transport(type="http", endpoint="http://readonly-real"),
        )
        with pytest.raises(AgentError) as exc_info:
            await transport.call(cap, "cap_1", {"date": "bad"})
        assert exc_info.value.error.code == "invalid_request"
        assert "invalid_arguments" in exc_info.value.error.message
    finally:
        await client.aclose()
