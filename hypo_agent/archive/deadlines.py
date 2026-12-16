"""带来源的截止观察与晚间汇总小节。"""
from pydantic import ValidationError
from hypo_agent.schema import AgentError, ArchiveWriteResult
from hypo_agent.schema.deadline import DeadlineObservation, DeadlineQuestion, DeadlineReport
from hypo_agent.shared.meta import load, save
from hypo_agent.store.labels import event_labels, unique
from . import habits
from .policy import write_floor

PREFIX = "deadline_observation:"
LABELS = "deadline_labels:"


def enabled(ctx):
    return habits.value(ctx, "deadline.vague_asap_policy") == "ask_owner_batch"


def record(ctx, node, delivery, args):
    if node.kind not in ("director", "manager"):
        raise AgentError("forbidden", "仅主任或经理可记录截止观察")
    try:
        report = DeadlineReport.model_validate(args.data)
    except ValidationError:
        raise AgentError("invalid_request", "截止观察的来源、标题或日期格式不正确") from None
    if report.event_id not in args.source_refs or report.event_id not in {e.id for e in delivery.events}:
        raise AgentError("forbidden", "截止观察需要引用本次交付的消息")
    event = ctx.store.events.require(report.event_id)
    if event.kind != "message" or event.disposition != "accepted":
        raise AgentError("invalid_request", "截止观察只接受消息来源")
    if not enabled(ctx):
        raise AgentError("forbidden", "档案未启用待问截止清单")
    if report.for_event_id:
        old_target = load(ctx, PREFIX + report.for_event_id)
        if (not old_target or old_target["kind"] != "vague_asap"
                or (event.seen_from == "assistant" and event.from_self)
                or not ctx.switchboard.identify(event, fast=False)[1]
                or (node.kind != "director" and old_target["recorded_by"] != node.id)):
            raise AgentError("forbidden", "关闭待问项需要本人的时间答复和原待问项")
    floor = write_floor(ctx, node, delivery.id, args.source_refs, kind="deadline")
    key = PREFIX + event.id
    with ctx.store.transaction():
        old = load(ctx, key)
        if old and all(old[name] == val for name, val in report.model_dump(mode="json").items()):
            return ArchiveWriteResult(id=event.id, version=old["version"])
        observation = DeadlineObservation(**report.model_dump(), bat_id=event.bat_id, recorded_by=node.id,
            recorded_at=ctx.now(), version=old["version"] + 1 if old else 1)
        save(ctx, key, observation.model_dump(mode="json"))
        save(ctx, LABELS + event.id, [label.model_dump(mode="json") for label in floor])
        ctx.log(delivery.trace_id, "F4", "archive_write", "已记下待问截止" if report.kind == "vague_asap"
                else "已记下明确截止", evt_id=event.id,
                detail={"kind": "deadline_observation", "version": observation.version})
    return ArchiveWriteResult(id=event.id, version=observation.version)


def pending(ctx):
    if not enabled(ctx):
        return []
    rows = ctx.store.db.execute("""SELECT data.value FROM meta data
        WHERE data.key GLOB 'deadline_observation:*' AND json_extract(data.value,'$.kind') = 'vague_asap'
        AND (data.key NOT IN (SELECT 'deadline_observation:' || json_extract(res.value,'$.for_event_id')
            FROM meta res WHERE res.key GLOB 'deadline_observation:*'
            AND json_extract(res.value,'$.for_event_id') IS NOT NULL))
        ORDER BY json_extract(data.value,'$.recorded_at'), data.key""")
    return [DeadlineQuestion(event_id=item.event_id, bat_id=item.bat_id, title=item.title)
            for (data,) in rows if (item := DeadlineObservation.model_validate_json(data))]


def question(ctx):
    return habits.value(ctx, "deadline.owner_question")


def render(ctx, items):
    return "\n".join([
        "待问截止", *(f"• {item.title}" for item in items),
        question(ctx),
    ]) if items else ""


def observe_digest(ctx, trace_id):
    key = "gate:digest_deadlines:" + trace_id
    with ctx.store.transaction():
        snapshot = load(ctx, key)
        if snapshot is not None:
            return snapshot
        items = pending(ctx)
        # 只有启用时才固化独立快照；空快照也固定，避免重放时混入后来新增的待问项。
        if not items and not enabled(ctx):
            return {}
        snapshot = {"items": [item.model_dump(mode="json") for item in items], "text": render(ctx, items)}
        save(ctx, key, snapshot)
        if items:
            ctx.log(trace_id, "G1", "task", f"晚间汇总待问截止：{len(items)} 项",
                    detail={"kind": "digest_deadline_questions", "count": len(items)})
        return snapshot


def digest_labels(ctx, snapshot):
    from hypo_agent.schema import Label

    inherited = []
    for item in snapshot.get("items", ()):
        event_id = item["event_id"]
        inherited.extend(Label.model_validate(data) for data in load(ctx, LABELS + event_id, ()))
        if event := ctx.store.events.get(event_id):
            inherited.extend(event_labels(ctx.store, event))
    return unique(inherited)
