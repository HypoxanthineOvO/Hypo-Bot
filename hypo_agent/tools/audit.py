"""工具说明与面向人的调用流水账。"""
from hypo_agent.shared.secrets import sanitize_mail_send_args
from .summaries import summary
from .timing import record
from .wording import spaced

ACTIONS = {
    "archive.search": "查了档案", "archive.read": "读了档案",
    "archive.write": "保存了档案", "capability.list": "查看了可用能力",
    "capability.call": "调用了能力", "outbox.send": "提交了一条发送申请",
    "commentary.say": "发了一条中间播报",
    "ask.owner": "向你发起请示", "task.open": "登记了一个任务",
    "task.update": "更新了任务进展", "task.close": "结束了任务",
    "route.handoff": "转交了这件事", "worker.spawn": "登记了一项员工任务",
    "worker.inject": "转达了主人补充",
    "node.propose": "提出了节点或场所调整", "people.propose": "提出了花名册调整",
    "ask.answer": "记录了你的答复",
    "owner.delegation": "处理了临时代接委托",
    "grant.standing": "处理了长期 Vault 授权",
    "context.messages": "查看了聊天记录", "context.notices": "查看了本人通知和请示",
    "task.list": "查看了任务列表",
    "issue.create": "登记了问题单", "issue.update": "更新了问题单",
    "issue.close": "关闭了问题单", "issue.list": "查看了问题单",
}


def description(name):
    return ACTIONS.get(name, "调用工具")


def redact(value, known_accounts=frozenset(), *, account_value=False):
    if isinstance(value, dict):
        hidden = {"token", "authorization", "password", "secret", "api_key", "access_token", "refresh_token"}
        return {key: ("已隐藏" if str(key).lower() in hidden else redact(item, known_accounts,
                      account_value=str(key).lower() in ("account", "accounts"))) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, known_accounts, account_value=account_value) for item in value]
    if account_value and value is not None:
        return value if isinstance(value, str) and value in known_accounts else "未登记的账号"
    return value


def argument_detail(ctx, invocation, accounts):
    if invocation.name.startswith("issue.") or invocation.name in ("worker.inject", "grant.standing", "owner.delegation"):
        return {}
    if invocation.name == "commentary.say":
        stage = invocation.arguments.get("stage", "progress")
        return {"stage": stage} if stage in ("start", "progress", "waiting") else {}
    arguments = redact(invocation.arguments, accounts)
    if invocation.name == "capability.call" and arguments.get("capability_id") == "mail.send":
        arguments = {**arguments, "args": sanitize_mail_send_args(arguments.get("args"))}
    content = arguments.get("content")
    if invocation.name == "outbox.send" and isinstance(content, list):
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "file" or "name" in item:
                continue
            id = item.get("file_id")
            file = ctx.store.files.get(id) if isinstance(id, str) else None
            if file:
                item["name"] = file.name
    return arguments


def audit(ctx, delivery, node_id, invocation, *, result=None, error=None, repeated=False,
          recovery=None, failure=None):
    node = ctx.store.nodes.get(node_id)
    accounts = {account.account for person in ctx.store.persons.list(limit=None) for account in person.accounts}
    text = summary(ctx, node, invocation, result, description(invocation.name))
    if recovery:
        text += "。" + recovery
    elif error:
        text += f"，未执行：{error}"
    if repeated:
        text = "重复的调用，返回上次的结果：" + text
    if invocation.name == "archive.read" and result and (item := result.get("item", {})).get("kind") == "file":
        data = {key: value for key, value in item["data"].items() if key not in {"text", "image"}}
        result = {**result, "item": {**item, "data": data}}
    if invocation.name.startswith("issue.") and result:
        result = {key: result[key] for key in ("id", "status", "total_count") if key in result}
    if invocation.name == "owner.delegation" and result:
        result = {"action": invocation.arguments["action"], "active": result["active"]}
    if invocation.name == "grant.standing" and result:
        result = {"changed": result["changed"]}
    if (invocation.name == "capability.call" and invocation.arguments.get("capability_id") == "mail.send"
            and isinstance(result, dict) and isinstance(result.get("data"), dict)):
        result = {**result, "data": sanitize_mail_send_args(result["data"])}
    return record(ctx, delivery.trace_id, spaced(text),
        module=ctx.runtime.activity_module(node_id, delivery, invocation.name), outcome="blocked" if error else "ok",
        refs={"node_id": node_id, "dlv_id": delivery.id},
        detail={"tool_name": invocation.name, "arguments": argument_detail(ctx, invocation, accounts),
                "result": redact({"error": error} if error else result, accounts), "duplicate": repeated,
                "error": failure, "caller_impl": ctx.runtime.impl, "caller_backend": ctx.runtime.backend_name})
