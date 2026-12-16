import asyncio
import hashlib
import re
from weakref import WeakValueDictionary

from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.runtime.commentary_hook import cancel_delayed_ack
from hypo_agent.schema import CommentarySayResult, PlaceTarget, SendContent, SendRequest, effective_speak_policy
from .state import load, save


_GROUP_HOLDING = re.compile(
    r"(?:(?:我|先|我先|马上|这就)?(?:帮你|给你)?(?:去)?查(?:一)?下|在查了|正在查|正在排查|快弄好了)"
    r"(?:[，,、 ]*(?:稍等(?:一下|一会儿)?|马上回你))?[。！!]?"
)
_SHORT_PROGRESS = re.compile(
    r"已(?:经)?(?:拿到|完成|核对|确认|定位|查到)"
    r"|(?:正在|接下来|我先|我去|先帮你|帮你)(?:核对|确认|复核|排查|查|整理)"
)
_INTERNAL_PROGRESS = re.compile(
    r"沙[箱盒]|提权|主机(?:名)?|只读限制|凭据|密钥|工具(?:调用|返回)|命令(?:行|输出)|终端输出"
    r"|\b(?:vault|sandbox|sudo|stdout|stderr|shell|bash|zsh|hostname|systemctl|ssh)\b"
    r"|\b(?:git status|git diff|curl|rg|ls|df|ps|cat|pip|pytest)\s"
    r"|(?:^|[\s`])/(?:home|tmp|var|etc|usr|proc)/"
    r"|\b[a-z][\w-]*\.(?:internal|local|lan)\b|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b(?:capability|archive|context|worker|task|outbox|ask|route)\.[a-z_]+\b|```",
    re.IGNORECASE,
)


def _submitted(send):
    # 工具的 sent 表示已提交。渠道是否送达以同一 snd_id 的发送记录为准。
    if send and (send.status in ("approved", "sending", "sent", "dry_run")
                 or (send.status == "unknown" and send.attempts)):
        return CommentarySayResult(status="sent", snd_id=send.id, reason="中间进展已提交，送达情况见发送记录")
    return None


def internal_progress(text: str, ctx=None) -> bool:
    if _INTERNAL_PROGRESS.search(text):
        return True
    if ctx is None:
        return False
    return any(
        name and re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", text, re.IGNORECASE)
        for machine in ctx.config.current.executors.machines
        for name in (machine.machine, machine.ssh_host)
    )


def is_group_holding(text: str) -> bool:
    return bool(_GROUP_HOLDING.fullmatch(text.strip()))


def record_owner_outbound(ctx, trace_id: str) -> None:
    key = f"commentary_state:{trace_id}"
    state = load(ctx, key, {
        "sent_count": 0, "last_sent_at": None, "worker_sent_count": 0, "seq": 0,
        "started": False, "owner_replied": False,
    })
    state["last_sent_at"] = ctx.now().timestamp()
    state["owner_replied"] = True
    save(ctx, key, state)


def owner_private_place(ctx, *, source_place: str | None = None) -> str | None:
    config = ctx.config.current
    notify = config.notify
    candidates = [f"{route.channel_id}:{route.place_id}" for route in (notify.important, notify.info, *notify.fallbacks)
                  if route.channel_id and route.place_id]
    candidates.extend(config.gate.owner_private_places)
    try:
        owner = ctx.owner()
    except StopIteration:
        owner = None
    if owner is not None:
        candidates.extend(place.place_key for place in ctx.store.places.list(
            kind="direct", peer_person_id=owner.id, limit=None))

    private_places = []
    for place_key in dict.fromkeys(candidates):
        try:
            place = ctx.store.places.get(place_key)
            if ctx.is_owner_place(place_key) and (not place or place.kind == "direct"):
                private_places.append(place_key)
        except (StopIteration, AttributeError):
            # A configured direct place may require an owner record to verify its peer.
            if owner is not None:
                raise
    if source_place and ":" in source_place:
        channel_prefix = source_place.split(":", 1)[0]
        same_channel = next((place for place in private_places if place.startswith(f"{channel_prefix}:")), None)
        if same_channel:
            return same_channel
    return next((place for place in private_places if not place.startswith("console:")),
                private_places[0] if private_places else "console:owner")


def _is_owner_group_origin(ctx, *, trace_id, delivery=None, place_key=None) -> bool:
    place = ctx.store.places.get(place_key) if place_key else None
    if not place or place.kind != "group":
        return False

    visited = set()
    while delivery and delivery.id not in visited:
        if delivery.tags and delivery.tags.from_owner:
            return True
        visited.add(delivery.id)
        delivery = ctx.store.deliveries.get(delivery.origin_dlv_id) if delivery.origin_dlv_id else None
    batch = ctx.store.batches.get(trace_id)
    return bool(batch and batch.tags and batch.tags.from_owner)


def _owner_group_place(ctx, trace_id, delivery, batch):
    candidates = [batch.place_key] if batch else []
    visited = set()
    origin = delivery
    while origin and origin.id not in visited:
        visited.add(origin.id)
        if origin.reply_place:
            candidates.append(origin.reply_place)
        origin = ctx.store.deliveries.get(origin.origin_dlv_id) if origin.origin_dlv_id else None
    return next((place for place in candidates
                 if _is_owner_group_origin(ctx, trace_id=trace_id, delivery=delivery, place_key=place)), None)


def resolve_commentary_place(ctx, *, trace_id, target_place=None, delivery=None) -> str | None:
    batch = ctx.store.batches.get(trace_id)
    group = _owner_group_place(ctx, trace_id, delivery, batch)
    if group:
        return owner_private_place(ctx, source_place=group)
    return target_place or (delivery.reply_place if delivery else None) or (batch.place_key if batch else None)


def can_emit_commentary(ctx, place_key: str, *, delivery=None) -> tuple[bool, bool]:
    place = ctx.store.places.get(place_key)
    if place and place.kind == "group":
        return effective_speak_policy(place) == "authorized" or ctx.is_owner_place(place_key), True
    if ctx.is_owner_place(place_key):
        return True, False
    if (
        delivery is not None
        and delivery.expect == "reply"
        and delivery.reply_place
        and (place is None or effective_speak_policy(place) != "silent")
        and ctx.inbox.same_conversation(delivery.reply_place, place_key)
    ):
        return True, True
    return False, False


async def emit_commentary(ctx, *, trace_id, place_key, text, stage="progress", source="node",
                          has_worker=False, dlv_id=None, dedup_seed=None) -> CommentarySayResult:
    def skip(status, reason, snd_id=None):
        ctx.log(trace_id, "B4", "lookup", reason, outcome="skipped",
                detail={"hook": "commentary_hook", "stage": stage, "source": source, "status": status})
        return CommentarySayResult(status=status, reason=reason, snd_id=snd_id)

    cfg = ctx.config.current.routing
    if not cfg.commentary_enabled:
        return skip("skipped", "中间播报已关闭")
    if not text.strip():
        return skip("skipped", "播报内容为空")
    delivery = ctx.store.deliveries.get(dlv_id) if dlv_id else None
    allowed, is_external = can_emit_commentary(ctx, place_key, delivery=delivery)
    if not allowed:
        return skip("skipped", "当前场所不允许中间播报")
    if is_external and not (is_group_holding(text) or (
            len(text.strip()) <= 80 and "\n" not in text.strip() and _SHORT_PROGRESS.search(text))):
        return skip("skipped", "对外只发简短的进展提示")

    locks = getattr(ctx, "_commentary_locks", None)
    if locks is None:
        ctx._commentary_locks = locks = WeakValueDictionary()
    # Serialize valve decisions per trace without holding a database transaction during I/O.
    lock = locks.setdefault(trace_id, asyncio.Lock())
    async with lock:
        state_key = f"commentary_state:{trace_id}"
        state = load(ctx, state_key, {
            "sent_count": 0, "last_sent_at": None, "worker_sent_count": 0, "seq": 0,
            "started": False, "owner_replied": False,
        })
        snd_id = (f"snd_ack_cmt_{hashlib.sha256(dedup_seed.encode()).hexdigest()[:24]}" if dedup_seed
                  else f"snd_ack_cmt_{trace_id}_{state['seq'] + 1}")
        attempt_key = f"fixed_send:{snd_id}"
        if load(ctx, attempt_key):
            if previous := _submitted(ctx.store.sends.get(snd_id)):
                return previous
            return skip("skipped", "这条中间播报已尝试发送", snd_id=snd_id)

        batch = ctx.store.batches.get(trace_id)
        private_group = not is_external and _owner_group_place(ctx, trace_id, delivery, batch) is not None
        now_ts = ctx.now().timestamp()
        if is_external:
            if state.get("group_sent"):
                return skip("suppressed", "本轮已发过等候提示")
        elif private_group:
            if state["sent_count"] >= 2 or state.get("owner_replied"):
                return skip("suppressed", "本轮私聊播报已结束")
            if state["sent_count"] == 0:
                stage = "start"
            else:
                if stage == "start":
                    return skip("suppressed", "本轮已发送开场进展，无需重复播报")
                started_at = state["last_sent_at"]
                if started_at is None or now_ts - started_at < 90:
                    return skip("suppressed", "任务还在处理，暂不重复播报")
        if internal_progress(text, ctx):
            return skip("skipped", "内部操作无需播报")
        text = redact_secrets(text).strip()

        if not is_external and stage == "start" and (
            state.get("started")
            or state.get("sent_count", 0) > 0
            or state.get("owner_replied")
        ):
            return skip("suppressed", "本轮已发送开场进展，无需重复播报")

        worker = source == "worker" or has_worker or any(task.executor for task in ctx.store.tasks.list(
            trace_id=trace_id, status_in=("running", "waiting_owner", "waiting_other"), limit=None))
        if source == "worker" and state.get("worker_sent_count", 0) >= cfg.commentary_max_worker_updates:
            return skip("suppressed", "本轮后台播报已达上限，等待最终结果")
        cap = max(cfg.commentary_max_per_delivery, cfg.commentary_max_worker_updates) if worker else cfg.commentary_max_per_delivery
        if not is_external and state["sent_count"] >= cap:
            return skip("suppressed", "本轮中间播报已达上限，等待最终结果")
        min_gap = cfg.commentary_worker_min_interval_s if source == "worker" else cfg.commentary_min_interval_s
        if not is_external and state["last_sent_at"] is not None and now_ts - state["last_sent_at"] < min_gap:
            return skip("suppressed", "距离上一条中间播报间隔过短，已节流")

        cancel_delayed_ack(ctx, trace_id, mark_replied=True)
        node = ctx.store.nodes.get(delivery.node_id) if delivery else None
        request = SendRequest(id=snd_id, trace_id=trace_id, dlv_id=dlv_id, from_node="core", kind="say",
            target=PlaceTarget(place=place_key), content=[SendContent(type="text", text=text)],
            content_hash=hashlib.sha256(text.encode()).hexdigest(), source_refs=batch.event_ids if batch else [],
            extra_labels=[*node.base_labels, *node.seen_labels] if node and is_external else [])
        with ctx.store.transaction():
            state["seq"] += 1
            save(ctx, state_key, state)
            save(ctx, attempt_key, True)
        try:
            result = await ctx.gate.submit(request)
        except Exception as exc:
            if source == "worker":
                raise  # 由执行器把失败阶段和异常记入对应任务。
            ctx.log(trace_id, "B4", "send", "中间播报未能发出", outcome="failed", refs={"snd_id": snd_id},
                    detail={"stage": stage, "source": source, "error": type(exc).__name__,
                            "message": redact_secrets(str(exc))[:300]})
            return skip("skipped", "中间播报未能发出", snd_id=snd_id)
        submitted = _submitted(ctx.store.sends.get(result.id))
        if not submitted:
            ctx.log(trace_id, "B4", "send", "中间播报未能发出", outcome="failed", refs={"snd_id": snd_id},
                    detail={"stage": stage, "source": source, "status": result.status})
            return skip("skipped", "中间播报未能发出", snd_id=snd_id)
        if result.id != snd_id:
            return skip("suppressed", "相同的中间播报已发送", snd_id=result.id)

        # A direct owner send may have recorded a newer timestamp during Gate I/O.
        state = load(ctx, state_key)
        if is_external:
            state["group_sent"] = True
        else:
            state["sent_count"] += 1
            if stage == "start":
                state["started"] = True
            if state["last_sent_at"] is None or state["last_sent_at"] < now_ts:
                state["last_sent_at"] = now_ts
            if source == "worker":
                state["worker_sent_count"] = state.get("worker_sent_count", 0) + 1
        save(ctx, state_key, state)
        return submitted
