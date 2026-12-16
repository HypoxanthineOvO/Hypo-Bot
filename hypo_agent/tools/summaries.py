from .names import archive_name, card_name, capability_name, target_name
from .wording import human, spaced


def summary(ctx, node, invocation, result, action):
    who = human(getattr(node, "name", None), "会话")
    name, args = invocation.name, invocation.arguments
    result = result if isinstance(result, dict) else {}
    if name == "capability.call":
        text = who + "调用能力：" + capability_name(ctx, args.get("capability_id"))
    elif name == "capability.list":
        text = who + "查看了可用能力列表"
        if args.get("query"):
            text += "：" + human(args["query"], "所选能力")
    elif name == "archive.search":
        text = who + "查了档案：" + human(args.get("query"), "全部可读档案")
    elif name in ("context.messages", "context.notices", "task.list", "issue.list"):
        text = who + action
        collection = {"context.messages": "items", "context.notices": "notices", "task.list": "tasks",
                      "issue.list": "items"}[name]
        if collection in result:
            text += f"，返回 {len(result[collection])} 条"
    elif name in ("issue.create", "issue.update", "issue.close") and "seq" in result:
        text = f"{who}{action} #{result['seq']}"
    elif name in ("archive.read", "archive.write"):
        item = result.get("item")
        id = args.get("id") or result.get("id")
        title = archive_name(ctx, id, item)
        if name == "archive.write":
            data = args.get("data", {})
            title = human(data.get("title") or data.get("name"), title) if isinstance(data, dict) else title
        if name == "archive.write" and args.get("kind") == "guide":
            if title == "档案":
                title = "判断方式"
            text = who + "提议修改判断方式：" + title
            if result.get("status") == "waiting_ask":
                text += "，等你确认"
        else:
            text = who + action + "：" + title
    elif name == "outbox.send":
        text = who + "提交了一条发送申请，" + target_name(ctx, args.get("target"))
    elif name == "commentary.say":
        if result.get("status") == "sent":
            text = who + action
        else:
            text = who + "尝试发送中间播报"
            if result.get("reason"):
                text += "，" + result["reason"]
    elif name == "ask.owner":
        text = who + "向你请示：" + human(args.get("question"), "待确认的事项")
    elif name == "ask.answer":
        id = args.get("ask_id")
        ask = ctx.store.asks.get(id) if isinstance(id, str) else None
        text = who + "记录了你对“" + human(getattr(ask, "question", None), "这项请示") + "”的答复："
        text += human(args.get("choice"), "你的答复")
    elif name in ("task.open", "task.update", "task.close", "worker.spawn", "worker.inject"):
        title = human(args.get("title"), card_name(ctx, "tasks", args.get("tsk_id"), "这项任务"))
        text = who + action + "：" + title
    elif name == "route.handoff":
        target = args.get("node_id")
        destination = card_name(ctx, "nodes", target, "指定节点") if target else "主任"
        text = who + "把这件事转给" + destination
        if args.get("reason"):
            text += "：" + human(args["reason"], "按分工转交")
    elif name in ("people.propose", "node.propose"):
        draft = args.get("draft", {})
        draft = draft if isinstance(draft, dict) else {}
        table = "persons" if name == "people.propose" else "places" if args.get("kind") == "place" else "nodes"
        id = draft.get("id") or draft.get("place_key") or result.get("id")
        title = human(draft.get("name") or draft.get("title"), card_name(ctx, table, id, "指定条目"))
        if name == "people.propose":
            text = who + "提议调整花名册：" + title
        elif args.get("merge_into"):
            text = who + "提议把" + title + "并入" + card_name(ctx, "nodes", args["merge_into"], "指定节点")
        else:
            text = who + ("提议调整场所：" if table == "places" else "提议调整节点：") + title
    else:
        text = who + action
    return spaced(text)
