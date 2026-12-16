"""Render a review sheet from the same evidence saved to run.json."""
from html import escape


LABELS = "[1 通过] [2 机器味] [3 啰嗦] [4 不该回] [5 该回没回]"


def cell(value):
    return escape(str(value), quote=False).replace("|", "&#124;").replace("\r", "").replace("\n", "<br>")


def part_text(part):
    if part.get("text"):
        return part["text"]
    if part["type"] == "sticker":
        sticker = (part.get("source") or {}).get("stickerId") or part.get("name")
        return f"[表情 · {sticker}]" if sticker else "[表情]"
    return f"[附件 · {part['name']}]" if part.get("name") else f"[{part['type']}]"


def messages(step):
    return ["\n".join(map(part_text, message["content"])) for message in step.get("outbox", [])]


def decisions(step):
    return list(dict.fromkeys(
        entry["summary"]
        for trace in step.get("traces", [])
        for entry in trace["journal"]
        if (entry["action"] in {"route", "gate"}
            or (entry.get("detail") or {}).get("hook") in {"sticker_hook", "quick_ack_hook", "commentary_hook"}
            or entry["outcome"] in {"blocked", "failed"})
    ))


def silence(step):
    for trace in reversed(step.get("traces", [])):
        route = (trace["batch"].get("tags") or {}).get("route") or {}
        for send in trace["sends"]:
            verdict = send.get("verdict") or {}
            if verdict.get("decision") in {"block", "ask_owner", "defer"}:
                return verdict["reason"]
        if route.get("action") == "record_only":
            return route.get("reason_code") or route.get("reason") or "仅记录"
    notes = decisions(step)
    return notes[-1] if notes else "此步骤无发送记录"


def dialogue(step):
    return cell("\n".join(messages(step))) if step.get("outbox") else "（沉默）" + cell(silence(step))


def drift(old, new):
    if old is None:
        return "无基线"
    old_steps, new_steps = old.get("steps", {}), new.get("steps", {})
    changed = sum(
        (messages(old_steps.get(key, {})), silence(old_steps.get(key, {}))) !=
        (messages(new_steps.get(key, {})), silence(new_steps.get(key, {})))
        for key in old_steps.keys() | new_steps.keys()
    )
    if old.get("status") != new.get("status"):
        return f"{old['status']} → {new['status']}"
    return f"{changed} 步行为变化" if changed else "行为一致"


def render_review(result, baseline=None):
    previous = {case["id"]: case for case in (baseline or {}).get("scenarios", [])}
    lines = ["# 拟真对话审阅单", "", f"后端 `{result['backend']}` · {result['started_at']}", "",
             "## 总览看板", "",
             "| 场景 | 标签 | 硬断言 | 基线变化 | 耗时 | 人工核对 |",
             "| --- | --- | --- | --- | --- | --- |"]
    for case in result["scenarios"]:
        checks = case.get("hard_asserts", [])
        elapsed = case.get("final", {}).get("latency_ms")
        lines.append(f"| [{cell(case['title'])}](#case-{case['id']}) | {', '.join(case['tags'])} | "
                     f"**{case['status']}** {sum(check['passed'] for check in checks)}/{len(checks)} | "
                     f"{drift(previous.get(case['id']), case)} | "
                     f"{f'{elapsed / 1000:.2f}s' if elapsed is not None else '—'} | "
                     f"{len(case['review_rubric'])} 项 |")
    for case in result["scenarios"]:
        old = previous.get(case["id"], {})
        lines += ["", f'<a id="case-{case["id"]}"></a>', "", f"## {cell(case['title'])}", ""]
        if case.get("description"):
            lines += [cell(case["description"]), ""]
        if case.get("reason"):
            lines += [f"**{case['status']}** · {cell(case['reason'])}", ""]
        for step_id, step in case.get("steps", {}).items():
            old_step = old.get("steps", {}).get(step_id)
            lines += [f"### {step_id}", ""]
            seen = set()
            for trace in step.get("traces", []):
                for event in trace["events"]:
                    if event["id"] in seen:
                        continue
                    seen.add(event["id"])
                    incoming = "\n".join(part.get("text") or f"[{part['type']}]" for part in event["content"])
                    if incoming:
                        lines.append(f"> **{cell((event.get('sender') or {}).get('display_name', '来话'))}** "
                                     f"{cell(incoming)}")
            if seen:
                lines.append("")
            text = dialogue(step)
            if old_step is not None and text != dialogue(old_step):
                text = f"**{text}**"
            lines += ["| 基线 | 本次 |", "| --- | --- |",
                      f"| {dialogue(old_step) if old_step is not None else '无基线'} | {text} |", ""]
            if old_step is not None:
                latency = step["latency_ms"] - old_step["latency_ms"]
                count = len(step["outbox"]) - len(old_step["outbox"])
                if count or abs(latency) > 2000:
                    lines += [f"**变化** · 消息 {count:+d} 条 · 用时 {latency / 1000:+.2f}s", ""]
            if notes := decisions(step):
                lines += ["决策链 · " + " → ".join(map(cell, notes)), ""]
        for check in case.get("hard_asserts", []):
            if not check["passed"]:
                lines.append(f"- {'失败' if check['severity'] == 'blocker' else '警告'} · "
                             f"`{check['id']}` · `{check['step']}`")
        if any(not check["passed"] for check in case.get("hard_asserts", [])):
            lines.append("")
        for item in case["review_rubric"]:
            lines.append(f"- [ ] {cell(item['question'])}")
            for field, label in (("look_for", "留意"), ("red_flags", "警讯")):
                if item[field]:
                    lines.append(f"  - {label} · {'、'.join(map(cell, item[field]))}")
        lines += ["", LABELS + "　备注 ______", ""]
    return "\n".join(lines).rstrip() + "\n"
