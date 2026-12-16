import json
from unittest.mock import AsyncMock

import pytest

from hypo_agent.schema import *
from hypo_agent.gate.capabilities import _is_all_owner_delivery, within_allow


@pytest.mark.parametrize("args,allow,expected", [
    ({"account": "main"}, {"account": ["main", "backup"]}, True),
    ({"account": "other"}, {"account": ["main"]}, False),
    ({"amount": 1}, {"amount": True}, False),
    ({"amount": 1}, {"amount": [True]}, False),
    ({"account": "main"}, {"account": ["main"], "optional": [True, False]}, True),
    ({"project": {"name": "GPU"}}, {"project": {"name": "GPU"}}, True),
    ({"project": {"name": "GPU", "publish": True}}, {"project": {"name": "GPU"}}, False),
    ({"account": "main", "amount": 1000}, {"account": ["main"]}, False),
    ({"account": "main"}, None, False), ({}, {}, False)])
def test_allow_is_per_parameter_and_unlisted_parameters_do_not_bypass(args, allow, expected):
    assert within_allow(args, allow) is expected


def capability(effect="read", gate=None, allow=None):
    data = dict(id="demo.action", title="发布文章", description="演示", input_schema={}, output_schema={},
                effect=effect, allow=allow, transport=Transport(type="fixture"))
    if gate:
        data["gate"] = gate
    return Capability(**data)


def cap_call(ctx, args=None):
    return CapCall(id=new_id("cap"), trace_id="system", dlv_id=new_id("dlv"),
        from_node=ctx.nodes.director().id, capability_id="demo.action", args=args or {}, status="received")


@pytest.mark.asyncio
@pytest.mark.parametrize("effect,gate,allow,args,status", [
    ("read", None, None, {}, "running"),
    ("write", "free", None, {}, "running"),
    ("act", "ask", {"service": ["demo"]}, {"service": "demo"}, "running"),
    ("act", "ask", {"service": ["demo"]}, {"service": "prod"}, "waiting_ask"),
    ("read", "ask", None, {}, "waiting_ask"),
    ("write", "ask", None, {"title": "示例"}, "waiting_ask")])
async def test_capability_gate_before_execution(sent, effect, gate, allow, args, status):
    call = cap_call(sent, args)
    result = await sent.gate.check_capability(call, capability(effect, gate, allow))
    assert result.status == status
    if status == "waiting_ask":
        ask = sent.store.asks.list()[0]
        assert ask.blocks.cap_id == call.id
        assert ask.context.guess == ""
    assert (await sent.gate.check_capability(call, capability(effect, gate, allow))).status == status
    assert len(sent.store.asks.list()) == (status == "waiting_ask")


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_capability_answer_resumes_persisted_original_parameters(sent, approved):
    original = {"service": "demo", "count": 1}
    call = cap_call(sent, original.copy())
    await sent.gate.check_capability(call, capability("act", "ask"))
    ask = sent.store.asks.list()[0]
    call.args["service"] = "changed-after-asking"
    sent.capability.resume = AsyncMock(return_value=sent.store.cap_calls.require(call.id))
    sent.runtime.deliver = AsyncMock(side_effect=lambda d: d)
    await sent.gate.answer(ask.id, "同意" if approved else "拒绝", None, "console")
    sent.capability.resume.assert_awaited_once_with(call.id, approved)
    assert sent.store.cap_calls.require(call.id).args == original


@pytest.mark.asyncio
@pytest.mark.parametrize("effect", ["write", "act"])
@pytest.mark.parametrize("selector", ["global", "channel", "place"])
async def test_capability_dry_run_is_ok_without_approval_or_execution(sent, effect, selector):
    call = cap_call(sent, {"service": "demo"})
    delivery = Delivery(id=call.dlv_id, trace_id="system", node_id=call.from_node,
        events=[], expect="reply", reply_place="sim_qq:project-group")
    sent.store.deliveries.put(delivery)
    cfg = sent.config.current.gate
    if selector == "global":
        cfg.dry_run = True
    elif selector == "channel":
        cfg.dry_run_channels = ["sim_qq"]
    else:
        cfg.dry_run_places = ["sim_qq:project-group"]
    result = await sent.gate.check_capability(call, capability(effect, "ask"))
    assert result.status == "ok" and result.result == {"dry_run": True}
    assert not sent.store.asks.list()


@pytest.mark.asyncio
async def test_read_still_runs_in_dry_run(sent):
    sent.config.current.gate.dry_run = True
    assert (await sent.gate.check_capability(cap_call(sent), capability())).status == "running"


@pytest.mark.asyncio
async def test_parameter_display_shows_account_but_hides_tokens_and_hashes(sent):
    call = cap_call(sent, {"account": "demo-main", "token": "never-show-this",
        "content_hash": "f" * 64, "title": "发布一篇文章"})
    await sent.gate.check_capability(call, capability("act", "ask"))
    text = sent.store.asks.list()[0].context.quote
    assert "demo-main" in text and "发布一篇文章" in text
    assert "never-show-this" not in text and "f" * 64 not in text
    assert sent.store.cap_calls.require(call.id).args == call.args


@pytest.mark.asyncio
async def test_parameter_display_uses_value_names_before_raw_account(sent):
    cap = capability("act", "ask")
    cap.value_names = {"account": {"demo-main": "B 站主号"}}
    call = cap_call(sent, {"account": "demo-main", "title": "文章标题"})
    await sent.gate.check_capability(call, cap)
    text = sent.store.asks.list()[0].context.quote
    assert "B 站主号" in text and "demo-main" not in text
    assert sent.store.cap_calls.require(call.id).args["account"] == "demo-main"


async def test_capability_notice_includes_readable_fields_and_delivery_origin(sent):
    cap = capability("act", "ask").model_copy(update={"title": "更新培训安排"})
    arguments = {"date": "2026-11-23", "id": "ai_2ad6f6e2b56a288e97f24c0ab2c7d0ba", "important": True,
        "notes": "看培训大纲\n准备讨论", "project": "cryo", "title": "整理培训资料",
        "human_acceptance_required": True, "time": "09:30", "end": "10:30",
        "extra": {"notify": False, "items": ["附件", "日程"], "accessToken": "hide-me", "hash": "e" * 64,
                  "device": "wxid_robot000000000"}}
    call = cap_call(sent, arguments).model_copy(update={"capability_id": cap.id})
    place = PlaceCard(place_key="console:meetings", title="实验室群", kind="group")
    sent.store.places.put(place)
    sent.store.deliveries.put(Delivery(id=call.dlv_id, trace_id=call.trace_id, node_id=call.from_node, events=[],
        expect="reply", reply_place=place.place_key, person=DeliveryPerson(person_id="ps_demo", name="小陈", level=2)))
    await sent.gate.check_capability(call, cap)
    ask, = sent.store.asks.list()
    text = sent.store.sends.require("snd_notice_" + ask.id).content[0].text
    assert text.splitlines() == [f"[#{ask.code}] 要更新培训安排吗？",
        "• 标题：整理培训资料", "• 日期：2026-11-23", "• 项目：cryo", "• 重要：是", "• 时间：09:30",
        "• 结束时间：10:30", "• 备注：看培训大纲", "  准备讨论",
        "• 条目编号：ai_2ad6f6e2b56a288e97f24c0ab2c7d0ba", "• 需要人工验收：是",
        "• extra：notify：否；items：附件、日程；accessToken：（已隐藏，执行时使用原值）；"
        "hash：（已隐藏，执行时使用原值）；device：已登记的对象",
        "来源：小陈在「实验室群」的请求", f"回「{ask.code} 同意/拒绝」就行"]
    assert sent.store.cap_calls.require(call.id).args == arguments


@pytest.mark.parametrize("args,label", [
    ({"id": "original-item", "time": "10:00"}, "• 条目编号：original-item"),
    ({"op_id": "change-134"}, "• 操作编号：change-134"),
])
async def test_capability_notice_keeps_the_target_identifier(sent, args, label):
    cap = capability("act", "ask")
    call = cap_call(sent, args).model_copy(update={"capability_id": cap.id})
    await sent.gate.check_capability(call, cap)
    ask, = sent.store.asks.list()
    text = sent.gate.ask_text(ask)
    assert label in text.splitlines()


async def test_saved_capability_ask_with_legacy_json_renders_as_bullets(sent):
    call = cap_call(sent, {"title": "培训"})
    await sent.gate.check_capability(call, capability("act", "ask"))
    ask, = sent.store.asks.list()
    ask.question = "是否同意这次调用“发布文章”？"
    ask.context = AskContext(who="主任", where="能力调用", guess="旧说明",
                             quote='{"title":"培训","confirm":false}')
    assert sent.gate.ask_text(ask).splitlines() == [f"[#{ask.code}] 同意发布文章吗？", "• 标题：培训",
        "• confirm：否", f"回「{ask.code} 同意/拒绝」就行"]
    ask.context.quote = "草稿（evt_demo）   交给 qq:abcdef0123456789"
    assert sent.gate.ask_text(ask).splitlines() == [f"[#{ask.code}] 同意发布文章吗？", "草稿 交给 对应账号",
        "请在控制台核对操作详情后答复。", f"回「{ask.code} 同意/拒绝」就行"]
    ask.context = AskContext(who="", where="", quote="• 标题：培训",
                             guess="这项操作来自小陈。请你确认，同意后我会按上述内容执行。")
    assert sent.gate.ask_text(ask).splitlines() == [f"[#{ask.code}] 同意发布文章吗？", "• 标题：培训",
        "来源：小陈", f"回「{ask.code} 同意/拒绝」就行"]


@pytest.mark.asyncio
async def test_capability_expiry_resumes_as_denied(sent):
    sent.runtime.deliver = AsyncMock(side_effect=lambda d: d)
    call = cap_call(sent)
    await sent.gate.check_capability(call, capability("act", "ask"))
    ask = sent.store.asks.list()[0]
    sent.capability.resume = AsyncMock(return_value=call.model_copy(update={"status": "denied"}))
    sent.clock_offset_s += sent.config.current.gate.ask_ttl_s + 1
    event = Event(id=new_id("evt"), kind="system", dedup_key="expire:" + ask.id,
        occurred_at=sent.now(), received_at=sent.now(), content=[], mentions_assistant=False,
        bat_id="system", payload={"ask_id": ask.id})
    assert (await sent.core_handlers["ask_expire"](event)).status == "expired"
    sent.capability.resume.assert_awaited_once_with(call.id, False)


@pytest.mark.asyncio
async def test_capability_dry_run_rechecked_after_owner_approval(sent):
    cap = capability("act", "ask")
    call = cap_call(sent, {"service": "demo"})
    await sent.gate.check_capability(call, cap)
    ask = sent.store.asks.list()[0]
    sent.config.current.gate.dry_run = True
    sent.capability.list = lambda query="": [cap]
    async def resume(cap_id, approved):
        stored = sent.store.cap_calls.require(cap_id)
        assert approved and stored.status == "ok" and stored.result == {"dry_run": True}
        return stored
    sent.capability.resume = AsyncMock(side_effect=resume)
    sent.runtime.deliver = AsyncMock(side_effect=lambda d: d)
    await sent.gate.answer(ask.id, "同意", None, "console")
    sent.capability.resume.assert_awaited_once_with(call.id, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["channel", "place"])
async def test_capability_dry_run_follows_origin_delivery_when_reply_place_missing(sent, selector):
    origin = Delivery(id=new_id("dlv"), trace_id="system", node_id=sent.nodes.director().id,
        events=[], expect="reply", reply_place="sim_qq:project-group")
    sent.store.deliveries.put(origin)
    forwarded = Delivery(id=new_id("dlv"), trace_id="system", node_id=sent.nodes.director().id,
        events=[], expect="note", origin_dlv_id=origin.id, reply_place=None)
    sent.store.deliveries.put(forwarded)
    cfg = sent.config.current.gate
    if selector == "channel":
        cfg.dry_run_channels = ["sim_qq"]
    else:
        cfg.dry_run_places = ["sim_qq:project-group"]
    call = CapCall(id=new_id("cap"), trace_id="system", dlv_id=forwarded.id,
        from_node=forwarded.node_id, capability_id="demo.action", args={"service": "demo"}, status="received")
    result = await sent.gate.check_capability(call, capability("act", "ask"))
    assert result.status == "ok" and result.result == {"dry_run": True}
    assert not sent.store.asks.list()


@pytest.mark.parametrize("origin", ["explicit", "worker_meta", "worker_report", "trace", "stranger", "cross_trace",
                                    "ambiguous", "wrong_task"])
async def test_worker_callback_reuses_only_verified_origin(sent, active_delivery, origin):
    node, root = active_delivery
    sender = "unknown-account" if origin == "stranger" else "console-owner"
    channel = "sim_qq" if origin == "stranger" else "console"
    root.events = [Event(id=new_id("evt"), kind="message", dedup_key="console:worker-callback",
                         bat_id=root.trace_id, occurred_at=sent.now(), received_at=sent.now(), channel_id=channel,
                         sender=Sender(account=sender, display_name="测试"))]
    sent.store.deliveries.put(root)
    task = Task(id=new_id("tsk"), trace_id=root.trace_id, owner_node=node.id, title="检查后回告",
                brief="检查设备", status="done", updated_at=sent.now())
    sent.store.tasks.put(task)
    trace_id = new_id("bat") if origin == "cross_trace" else root.trace_id
    callback = Delivery(id=f"dlv_worker_{task.id}", trace_id=trace_id, node_id=node.id, expect="note", events=[],
                        facts={"tsk_id": new_id("tsk") if origin == "wrong_task" else task.id})
    if origin in ("explicit", "stranger", "cross_trace"):
        callback.origin_dlv_id = root.id
    if origin == "worker_meta":
        sent.store.db.execute("INSERT INTO meta VALUES (?, ?)",
                              (f"worker:meta:{task.id}", json.dumps({"origin_dlv_id": root.id})))
        sent.store.deliveries.put(root.model_copy(update={"id": new_id("dlv")}))
    if origin == "worker_report":
        callback.facts = {"task_report": {"tsk_id": task.id}}
    if origin == "ambiguous":
        sent.store.deliveries.put(root.model_copy(update={"id": new_id("dlv")}))
    sent.store.deliveries.put(callback)

    allowed = origin in ("explicit", "worker_meta", "worker_report", "trace")
    assert _is_all_owner_delivery(sent, callback) is allowed
