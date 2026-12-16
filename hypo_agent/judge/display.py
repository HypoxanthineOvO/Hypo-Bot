"""为出口复查提供类别显示名和说明，渲染题干占位符。"""
import re
from hypo_agent.schema import AgentError


_TOKEN = re.compile(r"<([A-Za-z_][A-Za-z0-9_]*)>")
_GENERIC_INFO_DESC = "受限信息的具体内容，例如规章限制向接收方发出的资料或事实。"


def gate_review_inputs(gate, template, text, *, info_class_id=None, display_name=None):
    if display_name is None:
        display_name = gate.info_class_names.get(info_class_id, "受限信息")
    elif info_class_id is None:
        matches = [key for key, name in gate.info_class_names.items() if name == display_name]
        info_class_id = matches[0] if len(matches) == 1 else None
    inputs = {"info_class": display_name, "text": text}
    if "<info_class_desc>" in template:
        description = gate.info_class_descriptions.get(info_class_id, "").strip()
        inputs["info_class_desc"] = description or _GENERIC_INFO_DESC
    return inputs


def prepare_inputs(ctx, ids, inputs, snapshot):
    if not any({"info_class", "info_class_desc"}.intersection(_TOKEN.findall(snapshot.judges.questions[id].text))
               for id in ids if id in snapshot.judges.questions):
        return inputs
    name = inputs.get("info_class")
    names = snapshot.gate.info_class_names
    raw_ids = set(names) | set(snapshot.gate.info_class_descriptions) | {r.info_class for r in ctx.store.rules.list(limit=None)}
    if not isinstance(name, str) or not name.strip() or name in raw_ids or name not in {*names.values(), "受限信息"}:
        raise AgentError("invalid_request", "复查问题必须传入信息类别的显示名")
    return {**inputs, "info_class": name}


def render_question(text, inputs):
    def replace(match):
        value = inputs.get(match.group(1))
        if not isinstance(value, str) or not value.strip():
            raise AgentError("invalid_request", "判断问题缺少显示名占位符参数")
        return value
    rendered = _TOKEN.sub(replace, text)
    if _TOKEN.search(rendered):
        raise AgentError("invalid_request", "判断问题仍有未替换的占位符")
    return rendered
