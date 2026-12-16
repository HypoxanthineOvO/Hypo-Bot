"""独立函数方便合同测试构造脚本，不读取真实底座。"""
import re
import yaml
from hypo_agent.schema import SessionEvent, AgentError, Delivery


def script(self, node, delivery):
    text = " ".join(c.text or "" for e in delivery.events for c in e.content)
    for path in sorted(self.fixtures.glob("*.yaml")):
        data = yaml.safe_load(path.read_text())
        if data.get("node") not in (node["name"], node["kind"], "*"):
            continue
        for case in data.get("cases", []):
            if case.get("expect") and case["expect"] != delivery.expect:
                continue
            if case.get("facts_type") and case["facts_type"] != (delivery.facts or {}).get("type"):
                continue
            if case.get("keywords") and not any(k in text for k in case["keywords"]):
                continue
            return case.get("steps", [])
    return [{"type": "text", "data": {"text": "这次不需要动作。"}}]


def tool_reference(value, results):
    match = re.fullmatch(r"\$tool_(\d+)\.(.+)", value)
    if not match:
        raise AgentError("invalid_request", f"工具结果占位符格式不正确：{value}")
    if match[1] not in results:
        raise AgentError("invalid_request", f"工具结果占位符 {value} 引用了尚未返回的工具步骤 {match[1]}")
    current = results[match[1]]
    for part in match[2].split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise AgentError("invalid_request", f"工具结果占位符 {value} 的路径不存在：{part}")
    return current


def facts_reference(value, facts):
    current = facts or {}
    if value == "$facts":
        return current
    for part in value.removeprefix("$facts.").split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise AgentError("invalid_request", f"派送事实占位符 {value} 的路径不存在：{part}")
    return current


def expand(self, data, delivery, tool_results=None):
    # 只替换明确定义的脚本占位，不执行表达式。
    replacements = {"$reply_place": delivery.reply_place or "console:owner",
                    "$trace_id": delivery.trace_id, "$node_id": delivery.node_id,
                    "$event_ids": [event.id for event in delivery.events]}
    def walk(value):
        if isinstance(value, str):
            if value == "$facts" or value.startswith("$facts."):
                return facts_reference(value, delivery.facts)
            if value.startswith("$tool_"):
                # submit 阶段只保留引用，真正执行前才读取先前返回的工具结果。
                return value if tool_results is None else tool_reference(value, tool_results)
            match = re.fullmatch(r"\$event_(id|text)_(\d+)", value)
            if match:
                index = int(match[2])
                if index >= len(delivery.events):
                    raise AgentError("invalid_request",
                        f"脚本占位符 {value} 越界：本次派送只有 {len(delivery.events)} 个事件")
                event = delivery.events[index]
                return event.id if match[1] == "id" else next(
                    (part.text for part in event.content if part.type == "text" and part.text is not None), "")
            if value.startswith(("$event_id_", "$event_text_")):
                raise AgentError("invalid_request", "事件占位符下标必须是从 0 起的非负整数")
            return replacements.get(value, value)
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value
    return walk(data)


async def events(self, ref, after_seq):
    count = 0
    for value in self.sessions.get(ref, {}).get("events", []):
        if value["seq"] <= after_seq:
            continue
        event = SessionEvent.model_validate(value)
        session = self.sessions[ref]
        payload = session.get("payloads", {}).get(event.dlv_id)
        if payload:
            delivery = Delivery.model_validate(payload)
            results = session.get("tool_results", {}).get(event.dlv_id, {})
            expanded = self.expand(event.data, delivery, results)
            if expanded != event.data:
                event.data = expanded
                value["data"] = expanded
                self.save()
        yield event
        if self.mode == "repeat":
            yield event
        count += 1
        if self.mode == "disconnect" and count == 1 and ref not in self.disconnected:
            self.disconnected.add(ref)
            raise ConnectionError("假会话模拟输出流中断")
