"""给本人看的补差清单，不以机器编号代替姓名和标题。"""
import json
from hypo_agent.schema.seed import SeedDiffResponse, SeedApplyResponse

FIELDS = {"name":"姓名/名称", "title":"标题", "body":"正文", "note":"备注", "global_level":"全局等级",
          "relations":"项目关系", "accounts":"渠道账号", "is_owner":"是否本人", "confirmed_by_owner":"本人是否确认",
          "audience_level":"场所可见等级", "peer_person_id":"私聊对方", "kind":"类型", "base_labels":"默认类别",
          "places":"场所归属", "scope":"范围", "applies_to":"适用节点", "source_refs":"来源", "min_level":"需要等级"}


def line(item):
    return f"{item.name} [{item.table}:{item.id}]"


def render(result, mode):
    lines = [f"方式：{mode}"]
    if isinstance(result, SeedDiffResponse):
        if not (result.added or result.conflicts or result.database_only):
            return "\n".join([*lines, "没有差别"])
        for heading, items in (("新增（库里没有）", result.added), ("冲突（默认保留库里）", result.conflicts),
                               ("仅库里有（不删除）", result.database_only)):
            lines.append(f"{heading}：{len(items)} 条")
            for item in items:
                lines.append("  " + line(item))
                for change in getattr(item, "fields", []):
                    field = FIELDS.get(change.field, change.field)
                    current = json.dumps(change.current, ensure_ascii=False)
                    incoming = json.dumps(change.file, ensure_ascii=False)
                    lines.append(f"    {field}：库里 = {current}；文件 = {incoming}")
    elif isinstance(result, SeedApplyResponse):
        lines.append(f"新增 {len(result.added)} 条；覆盖 {len(result.overwritten)} 条；冲突保留 {len(result.skipped)} 条")
        for heading, items in (("新增", result.added), ("覆盖", result.overwritten), ("保留", result.skipped)):
            lines.extend(f"  {heading}：{line(item)}" for item in items)
        if result.history_dir:
            lines.append("覆盖前的旧版本：" + result.history_dir)
        lines.append("已记一条系统流水账；未删除任何库内条目")
    return "\n".join(lines)
