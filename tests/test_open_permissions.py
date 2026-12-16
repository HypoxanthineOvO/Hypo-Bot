"""测试极简开放权限架构（默认 enforce_label_levels=False, block_owner_readonly_channels=False）。"""
import pytest

from hypo_agent.config.models import GateConfig
from hypo_agent.config.runtime import ExecutorsConfig
from hypo_agent.runtime.worker.policy import requires_owner_approval
from hypo_agent.schema import (
    Delivery,
    Event,
    Label,
    NodeCard,
    PlaceTarget,
    SendContent,
    SendRequest,
    ToolInvocation,
    now,
)


def test_default_gate_and_redline_config_are_simplified():
    gate = GateConfig()
    assert gate.enforce_label_levels is False
    assert gate.block_owner_readonly_channels is False
    assert gate.block_external_secrets is True

    executors = ExecutorsConfig()
    assert requires_owner_approval("delete_data", executors) is True
    assert requires_owner_approval("auth_secret_change", executors) is True
    assert requires_owner_approval("core_code_deploy", executors) is True
    assert requires_owner_approval("office_write", executors) is False
    assert requires_owner_approval("config_change", executors) is False
    assert requires_owner_approval("data_write", executors) is False


@pytest.mark.asyncio
async def test_open_permissions_allow_manager_cross_channel_read_and_no_label_tainting(ctx):
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.gate.block_owner_readonly_channels = False
    ctx.config.current.gate.dry_run = True

    manager = NodeCard(
        id="nd_open_teaching",
        name="教学与助教",
        kind="manager",
        scope="处理课程助教事务",
        base_labels=[Label(info_class="unclassified")],
        seen_labels=[Label(info_class="money"), Label(info_class="unclassified")],
    )
    ctx.store.nodes.put(manager)

    ts = now()
    evt = Event(
        id="evt_teacher_qq_1",
        kind="message",
        channel_id="sim_wechat_owner",
        seen_from="owner",
        from_self=False,
        dedup_key="dedup_teacher_qq_1",
        place={"id": "c2c:teacher_chen", "kind": "direct", "title": "陈娅妮老师"},
        sender={"account": "teacher_chen", "display_name": "陈娅妮老师"},
        occurred_at=ts,
        received_at=ts,
        bat_id="bat_open_1",
        content=[{"type": "text", "text": "麻烦把第二次一对一预约表再核对一下"}],
    )
    ctx.store.events.put(evt)

    dlv = Delivery(
        id="dlv_open_mgr_1",
        trace_id="bat_open_1",
        node_id=manager.id,
        events=[],
        expect="reply",
        reply_place="sim_wechat:owner",
        status="submitted",
    )
    ctx.store.deliveries.put(dlv)

    # 1. 部门经理可以直接读取本人只读渠道上的老师对话，不再吃 403
    res = await ctx.tools.invoke(
        manager.id,
        ToolInvocation(
            dlv_id=dlv.id,
            name="context.messages",
            tool_call_id="tc_open_1",
            arguments={"place_key": "sim_wechat_owner:c2c:teacher_chen", "limit": 5},
        ),
    )
    assert len(res["items"]) == 1
    assert "预约表" in res["items"][0]["text"]
    assert not res["items"][0].get("redacted")

    # 2. 即使节点历史上挂着 unclassified / money，对外正常回复也不再被历史污点拦死
    ext_reply = SendRequest(
        id="snd_open_reply_1",
        trace_id="bat_open_1",
        dlv_id=dlv.id,
        from_node=manager.id,
        kind="say",
        target=PlaceTarget(place="sim_wechat:student_01"),
        content=[SendContent(type="text", text="收到，预约表已经建好，发你链接。")],
        content_hash="h_open_1",
    )
    saved = await ctx.gate.submit(ext_reply)
    assert saved.verdict is not None
    assert saved.verdict.decision == "allow"

    # 3. 大号渠道不再被 Core 硬拦（是否能发由渠道适配器自身决定）
    owner_chan_reply = SendRequest(
        id="snd_open_owner_ch_1",
        trace_id="bat_open_1",
        dlv_id=dlv.id,
        from_node=manager.id,
        kind="say",
        target=PlaceTarget(place="sim_wechat_owner:c2c:teacher_chen"),
        content=[SendContent(type="text", text="收到陈老师，马上核对。")],
        content_hash="h_open_2",
    )
    saved_owner_ch = await ctx.gate.submit(owner_chan_reply)
    assert saved_owner_ch.verdict is not None
    assert saved_owner_ch.verdict.decision == "allow"
