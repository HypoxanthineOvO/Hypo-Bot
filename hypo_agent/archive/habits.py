"""计时和晚报读取的判断方式参数；只读全局已确认档案。"""
from pydantic import ValidationError
from hypo_agent.schema import guide_scopes


# 参数名和所属档案是接口；末列仅在没有确认值时兼容原行为/提供未启用项的默认值。
PARAMETERS = {
    "followup.reply_counts_any": ("habits-a-teacher-receipt", True),
    "followup.cross_conversation_merge": ("habits-a-teacher-merge", False),
    "followup.merge_window_minutes": ("habits-a-teacher-merge", 30),
    "followup.max_extra_reminders": ("habits-a-interrupt", 0),
    "followup.cross_platform_merge": ("habits-a-platform", False),
    "deadline.vague_asap_policy": ("habits-a-deadline", "unchanged"),
    "deadline.owner_question": ("habits-a-deadline", "预计要什么时候完成？"),
    "deadline.structured_update_policy": ("habits-a-platform", "unchanged"),
}


def _groups(ctx, guide_id, group):
    try:
        guide = ctx.store.guides.get(guide_id)
    except ValidationError:
        return None
    if guide is not None and "global" in guide_scopes(guide) and guide.parameters is not None:
        return getattr(guide.parameters, group)
    return None


def setting(ctx, name):
    guide_id, fallback = PARAMETERS[name]
    group, field = name.split(".")
    values = _groups(ctx, guide_id, group)
    value = getattr(values, field) if values is not None else None
    return (value, guide_id) if value is not None else (fallback, None)


def value(ctx, name):
    return setting(ctx, name)[0]
