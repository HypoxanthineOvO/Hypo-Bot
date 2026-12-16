from datetime import timedelta

from hypo_agent.nodes import same_line
from hypo_agent.shared.provenance import _is_all_owner_delivery
from hypo_agent.schema import *
from hypo_agent.schema.base import READONLY_PRIVATE
from .permissions import remember
from .wording import human, spaced


def apply_schedule(task, args, status, now):
    if isinstance(args, TaskUpdateArgs):
        if args.clear_due:
            task.due = None
        if args.clear_repeat:
            task.repeat_every_s = task.repeat_until = None
    if args.due is not None:
        task.due = args.due
    if args.repeat_every_s is not None:
        task.repeat_every_s = args.repeat_every_s
    if args.repeat_until is not None:
        task.repeat_until = args.repeat_until
    if (args.repeat_every_s is not None and task.due is None and status not in ("done", "failed", "timed_out")
            and not (isinstance(args, TaskUpdateArgs) and args.clear_due)):
        task.due = now + timedelta(seconds=task.repeat_every_s)
    if task.repeat_until and task.due and task.due > task.repeat_until:
        raise AgentError("invalid_request", "周期任务的结束时间早于首次触发时间")


async def management(ctx, node, delivery, name, args, task_id, delivery_id):
    if name == "worker.inject":
        if ctx.worker_manager is None:
            raise AgentError("unavailable", "后台员工管理器未启用")
        return await ctx.worker_manager.inject(node, delivery, args)
    if name == "worker.spawn":
        if ctx.worker_manager is not None:
            return await ctx.worker_manager.spawn(node, delivery, args, task_id)
    if name in ("task.open", "worker.spawn"):
        task = ctx.store.tasks.get(task_id)
        if task is None:
            task = Task(id=task_id, trace_id=delivery.trace_id,
                owner_node=node.id, title=args.title, brief=args.brief, executor=args.executor,
                due=args.due, status="running", updated_at=ctx.now())
            if name == "task.open":
                apply_schedule(task, args, task.status, task.updated_at)
        ctx.store.tasks.put(task, ctx.entry(delivery.trace_id, "G2", "task", spaced("已登记任务：" + human(task.title, "这项任务")),
            refs={"tsk_id": task.id, "node_id": node.id}))
        return WorkerSpawnResult(tsk_id=task.id) if name == "worker.spawn" else TaskResult(task=task)
    if name in ("task.update", "task.close"):
        task = ctx.store.tasks.require(args.tsk_id)
        if not same_line(ctx.store, node.id, task.owner_node):
            raise AgentError("forbidden", "不能修改其他节点的任务")
        status = args.result if name == "task.close" else args.status
        # WorkerManager persists the same object and ignores updates to closed tasks.
        if name == "task.update" and not (task.executor and task.status in ("done", "failed", "timed_out")):
            apply_schedule(task, args, status, ctx.now())
        if task.executor:
            if ctx.worker_manager is None:
                raise AgentError("unavailable", "后台员工管理器未启用")
            return TaskResult(task=ctx.worker_manager.update_task(
                task, status, args.last_note, args.outputs, delivery.trace_id))
        task.status = status
        task.last_note, task.outputs, task.updated_at = args.last_note, args.outputs, ctx.now()
        ctx.store.tasks.put(task, ctx.entry(delivery.trace_id, "G2", "task", spaced("任务状态已更新：" + human(task.title, "这项任务")),
            refs={"tsk_id": task.id}))
        return TaskResult(task=task)
    if name == "route.handoff":
        target = args.node_id or ctx.nodes.director_for(delivery.reply_place).id
        target_node = ctx.store.nodes.require(target)
        enforce = ctx.config.current.gate.enforce_label_levels
        labels = []
        private = []
        if enforce:
            # reason 可以复述已读档案；用当轮和最新会话标签判断并标记转交。
            current = ctx.store.nodes.require(node.id)
            labels = [*current.base_labels, *current.seen_labels, *ctx.store.get_delivery_labels(delivery.id)]
            private = [label for label in labels if label.info_class == READONLY_PRIVATE]
            if private and target_node.kind == "chat":
                raise AgentError("forbidden", "含仅本人信息的会话不能转交发言人")
        forwarded = Delivery(id=delivery_id, trace_id=delivery.trace_id, node_id=target,
            events=delivery.events, tags=delivery.tags, person=delivery.person,
            expect=delivery.expect, facts={**(delivery.facts or {}), "handoff_reason": args.reason},
            reply_place=delivery.reply_place, origin_snd_id=delivery.origin_snd_id,
            origin_dlv_id=delivery.id)
        if enforce and labels:
            ctx.store.append_delivery_labels(forwarded.id, labels)
        if enforce and private:
            remember(ctx, target_node, forwarded, private)
        await ctx.runtime.deliver(forwarded)
        return HandoffResult(dlv_id=forwarded.id, node_id=target)
    if name == "ask.answer":
        if delivery.expect == "note" or not _is_all_owner_delivery(ctx, delivery, allow_group_owner_messages=True):
            raise AgentError("forbidden", "只有本人的答复能改变请示")
        ask = await ctx.gate.answer_id(args.ask_id, args.choice, args.note, "chat")
        return AskAnswerResult(ask=ask)
    if name == "people.propose":
        from .proposals import people
        return await people(ctx, node, delivery, args)
    if name == "node.propose":
        from .proposals import node_or_place
        return await node_or_place(ctx, node, delivery, args)
    raise AgentError("not_found", "工具尚未实现")
