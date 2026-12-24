"""内部事件只说明发生了什么、交到哪里。"""
from .wording import join_summary


def describe_event(ctx, event):
    payload = event.payload or {}
    kind = payload.get("type")
    if kind == "ask_expire":
        ask = ctx.store.asks.get(payload.get("ask_id", ""))
        return f"请示 #{ask.code} 到期" if ask else "请示到期"
    if event.kind == "task_report":
        return {"done": "任务完成回报", "failed": "任务失败回报",
                "question": "执行者提问"}.get(payload.get("result"), "任务回报")
    known = {"digest": "晚间汇总到点", "task_due": "任务到期",
             "director_recap": "定时复盘到点", "idle_window": "闲时窗口可用",
             "group_onboarding": "新群发言请示",
             "comms_agent_ask": "外部 Agent 协查/对话请求",
             "contact.request": "好友或入群申请待本人决定",
             "wechat_friend_request": "微信好友申请待本人决定",
             "capability_unknown": "能力执行结果待核实"}
    return known.get(kind, "定时项到点" if event.kind == "timer" else "系统通知")


def internal_summary(ctx, event, target):
    subject = describe_event(ctx, event)
    if target == "core":
        return f"内部事件：{subject}，交核心程序处理"
    node = ctx.store.nodes.require(target)
    return join_summary("内部事件：", subject, "，交给", node.name)
