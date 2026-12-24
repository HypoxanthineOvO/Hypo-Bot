"""值班只产生内部事件，业务处理由收件方负责。"""
import asyncio
import logging
import os
import re
from datetime import datetime, timedelta
from functools import partial
from hypo_agent.timezones import get_timezone

from croniter import croniter
from hypo_agent import followup, knowledge
from hypo_agent.config.runtime import Schedule
from hypo_agent.gate.night_mode import is_night_voice_quiet
from hypo_agent.proactive import SCHEDULE_TYPES
from hypo_agent.proactive.cli import core_sender, run_job
from hypo_agent.proactive.family_care import run_family_care
from hypo_agent.proactive.llm import failure_detail
from hypo_agent.proactive.smarthome_wake import SmartWake
from hypo_agent.proactive.state import State
from hypo_agent.proactive.x_radar import drain_x_radar_queue
from hypo_agent.schema import ScheduleState
from hypo_agent.store.journal_archive import archive_old_journal_async

from .availability import refresh_availability

JOURNAL_ARCHIVE_LAST_DATE = "journal_archive:last_date"
logger = logging.getLogger(__name__)


def _record_archive(store, day=None, entry=None):
    with store.transaction():
        if day is not None:
            store.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (JOURNAL_ARCHIVE_LAST_DATE, day))
        if entry is not None:
            store.journal.put(entry)


class Duty:
    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = asyncio.Lock()
        self.proactive_jobs = {}
        self.smart_wake = SmartWake(ctx)
        ctx.submit_reminder = partial(followup.submit_reminder, ctx)

    def schedule_items(self):
        snapshot = self.ctx.config.current
        items = list(snapshot.schedule.items)
        existing_ids = {item.id for item in items}
        configured_types = {item.payload.get("type") for item in items}
        config = snapshot.proactive
        builtins = [
            ("proactive_pulse", config.pulse.enabled, config.pulse.cron, "core", {"type": "proactive_pulse"}),
            ("proactive_checkpoint", config.pulse.enabled and bool(config.pulse.checkpoint_cron),
             config.pulse.checkpoint_cron, "core", {"type": "proactive_checkpoint"}),
            ("idle_scheduler", config.idle_scheduler.enabled, config.idle_scheduler.cron,
             "core", {"type": "idle_scheduler"}),
            ("family_care", config.family_care.enabled, config.family_care.cron,
             "core", {"type": "family_care"}),
            ("session_unload", True, "0 4 * * *", "core", {"type": "session_unload"}),
        ]
        if config.pulse.enabled:
            if config.pulse.recap_mode == "director_agent":
                payload = {"type": "director_recap", "expect": "task"}
                if config.pulse.recap_prompt:
                    payload["prompt"] = config.pulse.recap_prompt
                builtins.append((
                    "director_recap", True, config.pulse.recap_cron,
                    config.pulse.recap_target_node or "director",
                    payload,
                ))
            else:
                builtins.append(("proactive_recap", True, config.pulse.recap_cron, "core", {"type": "proactive_recap"}))
        builtins.append(("x_radar", config.x_radar.enabled, config.x_radar.cron, "core", {"type": "x_radar"}))
        builtins.append(("mp_radar", config.mp_radar.enabled, config.mp_radar.cron, "core", {"type": "mp_radar"}))
        for name, enabled, cron, to_target, payload in builtins:
            if enabled and cron and name not in configured_types:
                key = "builtin:" + name
                while key in existing_ids:
                    key = "builtin:" + key
                items.append(Schedule(id=key, cron=cron, to=to_target, payload=payload))
        return items

    def start_slot(self, slot, name):
        config = self.ctx.config.current.proactive
        specs = []
        if name.startswith("proactive_"):
            mode_model = getattr(config.pulse, name.removeprefix("proactive_") + "_model", None)
            specs = [mode_model or config.pulse.model]
        elif name == "x_radar":
            specs = [config.x_radar.model, config.x_radar.share_model]
        elif name == "family_care":
            specs = [config.family_care.model]
        elif name == "idle_scheduler" and not config.idle_scheduler.director_owned:
            idle = config.idle_scheduler
            specs = [pool.model_spec for pool in idle.pool_policies.values() if pool.enabled]
            specs.extend([idle.dynamic_propose.matcher_model, idle.active_audit.model])
        names = {provider.api_key_env for spec in specs if spec
                 and (provider := config.llm_providers.get(spec.partition("/")[0])) and provider.api_key_env}
        if name == "x_radar" and config.x_radar.decisions_prefilter:
            names.add(config.x_radar.decisions_api_key_env)
        key = "duty:slot:" + slot
        health = self.ctx.gate.meta_get(key) or dict(consecutive_failures=0, last_output_at=None, last_error=None)
        health.update(started_at=self.ctx.now().isoformat(), finished_at=None,
                      environment={name: bool(os.environ.get(name)) for name in sorted(names) if name})
        self.ctx.gate.meta_put(key, health)
        return health

    def finish_slot(self, slot, health, trace, result, error=None):
        at = self.ctx.now().isoformat()
        if error is None:
            codes = result.get("failures") or []
            if result.get("browser_error"):
                error = result["browser_error"]
            elif codes:
                code = codes[0]
                error = dict(stage=slot, code=code if isinstance(code, str) and
                             re.fullmatch(r"[a-z][a-z_]{0,79}", code) else "partial_failure")
            elif result.get("x_auth_blocked"):
                error = dict(stage="x_radar.collect", code="auth_failed")
                if result.get("auth_block_reason") in ("login_required", "account_access", "cloudflare_challenge"):
                    error["reason"] = result["auth_block_reason"]
            elif result.get("failed") or result.get("status") == "failed":
                error = dict(stage=slot, code="job_failed")
        if not self.ctx.config.current.gate.dry_run and any(result.get(key) for key in (
                "director_woken", "materials", "op_ids", "asked", "sent", "executed", "proposed", "audits", "dynamic_proposed")):
            health["last_output_at"] = at
        if result.get("awaiting_human_acceptance"):
            health["awaiting_human_acceptance"] = result["awaiting_human_acceptance"]
        else:
            health.pop("awaiting_human_acceptance", None)
        health.update(finished_at=at, consecutive_failures=health["consecutive_failures"] + 1 if error else 0)
        if error:
            health["last_error"] = error
        self.ctx.gate.meta_put("duty:slot:" + slot, health)
        if error:
            self.ctx.log(trace, "G1", "error", "主动任务执行失败", outcome="failed", detail={"slot": slot, **error})

    def idle_director_busy(self, config, now):
        ctx = self.ctx
        last = ctx.gate.meta_get("duty:last_idle_wake")
        if last and now - datetime.fromisoformat(last) < timedelta(minutes=config.director_cooldown_minutes):
            return True
        director = ctx.nodes.director().id
        # Reports and follow-up work retain the trace of the triggering timer.
        tasks = ctx.store.tasks.list(owner_node=director, limit=None,
                                     status_in=("running", "waiting_other", "waiting_owner"))
        deliveries = ctx.store.deliveries.list(node_id=director, status_in=("queued", "submitted"), limit=None)
        traces = {task.trace_id for task in tasks if task.executor} | {item.trace_id for item in deliveries}
        batches = ctx.store.batches.get_many(traces)
        events = ctx.store.events.get_many(event_id for batch in batches.values() if batch.place_key == "internal"
                                           for event_id in batch.event_ids)
        return any((event.payload or {}).get("type") == "idle_window" for event in events.values())

    async def run_proactive(self, event, snapshot):
        name = event.payload["type"]
        now = self.ctx.now()
        owned = name == "idle_scheduler" and snapshot.proactive.idle_scheduler.director_owned
        if owned and self.idle_director_busy(snapshot.proactive.idle_scheduler, now):
            return {"status": "yielded"}
        result = await run_job(name, snapshot, self.ctx.config.directory,
            dry_run=snapshot.gate.dry_run, core_path=self.ctx.store.db_path,
            sender=None if owned or name == "mp_radar" else core_sender(self.ctx),
            at=now, clock=self.ctx.now)
        if owned and "idle_window" in result and not snapshot.gate.dry_run:
            window = result["idle_window"]
            window["quiet_hours"] = window["quiet_hours"] or is_night_voice_quiet(self.ctx, now)
            wake, fresh = await self.emit("idle_window:" + event.bat_id, window)
            if fresh:
                self.ctx.gate.meta_put("duty:last_idle_wake", wake.received_at.isoformat())
                result["director_woken"] = True
        return result

    async def dispatch_proactive(self, event):
        name = event.payload["type"]
        running = self.proactive_jobs.get(name)
        if running and not running.done():
            self.ctx.log(event.bat_id, "G1", "accept", "主动任务仍在运行", outcome="skipped",
                         detail={"type": name})
            return

        async def execute():
            slot = event.payload.get("schedule_id") or name
            health = self.start_slot(slot, name)
            try:
                snapshot = self.ctx.config.current
                result = await self.run_proactive(event, snapshot)
            except asyncio.CancelledError:
                self.finish_slot(slot, health, event.bat_id, {}, dict(stage=name, code="cancelled"))
                raise
            except Exception as exc:
                self.finish_slot(slot, health, event.bat_id, {}, failure_detail(exc, name))
            else:
                self.finish_slot(slot, health, event.bat_id, result)

        self.proactive_jobs[name] = asyncio.create_task(execute(), name=name)

    async def dispatch_session_unload(self, event):
        rotate = getattr(self.ctx.runtime, "rotate_idle_sessions", None)
        if not callable(rotate):
            self.ctx.log(event.bat_id, "G1", "accept", "当前运行时未提供空闲会话卸载", outcome="skipped")
            return
        planned_at = event.occurred_at
        if event.dedup_key.startswith("sched:"):
            # 定时去重键末尾是带时区的 ISO 时间，跨日补发仍归原计划日期。
            _, *timestamp = event.dedup_key.rsplit(":", 4)
            try:
                planned_at = datetime.fromisoformat(":".join(timestamp))
            except ValueError:
                pass
        await rotate(now=planned_at)
        self.ctx.log(event.bat_id, "G1", "accept", "空闲会话卸载完成")

    async def stop(self):
        jobs = list(self.proactive_jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self.proactive_jobs.clear()

    async def run_once(self):
        async with self.lock:
            now = self.ctx.now().astimezone(self.ctx.timezone())
            if self.ctx.config.current.routing.stand_in.enabled:
                job = self.proactive_jobs.get("owner_availability")
                if not job or job.done():
                    self.proactive_jobs["owner_availability"] = asyncio.create_task(refresh_availability(self.ctx, now))
            await self.schedules(now)
            await self.expirations(now)
            await self.follow_ups()
            await self.knowledge()
            await self.maintain_pi_sessions(now)
            await self.maintain_journal_archive(now)
            await self.x_radar_drip(now)
            self.family_care_due(now)
            await self.ctx.gate.flush_pending_voice_nudges()
            await self.sync_smart_home(now)
            await self.deferred_deliveries(now)

    async def maintain_journal_archive(self, now):
        if (now.hour, now.minute) < (4, 30):
            return
        try:
            await self._archive_journal(now, "system", daily=True)
        except Exception:
            # _archive_journal records the failure before the next duty tick retries.
            pass

    async def dispatch_journal_archive(self, event):
        async with self.lock:
            await self._archive_journal(self.ctx.now().astimezone(self.ctx.timezone()), event.bat_id)

    async def _archive_journal(self, now, trace_id, *, daily=False):
        store = self.ctx.store
        today = now.date().isoformat()
        try:
            if daily and store.db.execute(
                "SELECT value FROM meta WHERE key=?", (JOURNAL_ARCHIVE_LAST_DATE,),
            ).fetchone() == (today,):
                return
            result = await archive_old_journal_async(store, now=now)
            entry = None
            if result["archived"]:
                entry = self.ctx.entry(trace_id, "G1", "archive_write", "已归档历史流水账",
                                       detail={"type": "journal_archive", **result})
            if daily or entry is not None:
                await store.run_write(_record_archive, today if daily else None, entry)
        except Exception as exc:
            try:
                entry = self.ctx.entry(trace_id, "G1", "error", "归档历史流水账失败", outcome="failed",
                                       detail={"type": "journal_archive", "error": type(exc).__name__})
                await store.run_write(_record_archive, entry=entry)
            except Exception:
                logger.exception("journal_archive error could not be recorded")
            raise

    async def deferred_deliveries(self, now):
        from .deferred import flush_deferred_deliveries

        try:
            await flush_deferred_deliveries(self.ctx, now)
        except Exception as exc:
            self.ctx.log("system", "G1", "error", "检查延迟消息失败，下一轮再查", outcome="failed",
                         detail={"type": type(exc).__name__})

    async def sync_smart_home(self, now):
        try:
            await self.smart_wake.run(now)
        except Exception as exc:
            self.ctx.log("system", "G1", "error", "更新家居提醒失败，下一轮再试", outcome="failed",
                         detail={"type": type(exc).__name__})

    def family_care_due(self, now):
        snapshot = self.ctx.config.current
        cfg = snapshot.proactive.family_care
        job = self.proactive_jobs.get("family_care")
        if not cfg.enabled or snapshot.gate.dry_run or (job and not job.done()):
            return
        slot = "family_care_delivery"
        try:
            plan = State(cfg.state_db_path).family_care_plan(cfg.target_place)
            if not plan or datetime.fromisoformat(plan["deliver_at"]) > now:
                return
        except Exception as exc:
            self.finish_slot(slot, self.start_slot(slot, slot), "system", {}, failure_detail(exc, slot))
            return

        async def deliver():
            health = self.start_slot(slot, slot)
            try:
                result = await run_family_care(cfg, snapshot.proactive.llm_providers, sender=core_sender(self.ctx),
                    core_path=self.ctx.store.db_path, at=self.ctx.now(), delivery_only=True, clock=self.ctx.now)
            except Exception as exc:
                self.finish_slot(slot, health, "system", {}, failure_detail(exc, slot))
            else:
                self.finish_slot(slot, health, "system", result)

        self.proactive_jobs["family_care"] = asyncio.create_task(deliver(), name=slot)

    async def x_radar_drip(self, now):
        try:
            snapshot = self.ctx.config.current
            cfg = snapshot.proactive.x_radar
            if not cfg.enabled or not cfg.drip_delivery:
                return
            if not State(cfg.state_db_path).has_actionable_radar_shares(now):
                return
            health = self.start_slot("x_radar_drip", "x_radar_drip")
            result = await drain_x_radar_queue(
                cfg, dry_run=snapshot.gate.dry_run, sender=core_sender(self.ctx), at=now,
            )
            self.finish_slot("x_radar_drip", health, "system", result)
        except Exception as exc:
            health = self.ctx.gate.meta_get("duty:slot:x_radar_drip") or self.start_slot("x_radar_drip", "x_radar_drip")
            self.finish_slot("x_radar_drip", health, "system", {}, failure_detail(exc, "x_radar_drip"))

    async def maintain_pi_sessions(self, now):
        try:
            cfg = self.ctx.config.current.runtime
            if not hasattr(self.ctx.runtime.backend, "status_detail"):
                return
            result = await self.ctx.runtime.rotate_idle_sessions(
                now=now, nightly=now.astimezone(self.ctx.timezone()).hour == cfg.pi_acp_nightly_rebuild_hour,
                context_limit=cfg.pi_acp_rebuild_ratio,
            )
            if result["failed"]:
                self.ctx.log("system", "G1", "error", "Pi 节点会话巡检失败，下一轮再试", outcome="failed",
                             detail={"node_ids": result["failed"]})
        except Exception as exc:
            self.ctx.log("system", "G1", "error", "Pi 节点会话巡检失败，下一轮再试", outcome="failed",
                         detail={"type": type(exc).__name__})

    async def knowledge(self):
        try:
            await knowledge.run(self.ctx)
        except Exception as exc:
            self.ctx.log("system", "F4", "error", "群知识整理失败，下一轮再试", outcome="failed",
                         detail={"type": type(exc).__name__})

    async def follow_ups(self):
        try:
            await followup.run(self.ctx)
        except Exception as exc:
            self.ctx.log("system", "G1", "error", "没回就催计时检查失败，下一轮再查", outcome="failed",
                         detail={"type": type(exc).__name__})

    async def schedules(self, now):
        items = self.schedule_items()
        active = {item.id for item in items}
        with self.ctx.store.transaction():
            for state in self.ctx.store.schedule_state.list(limit=-1):
                if state.id not in active:
                    self.ctx.store.db.execute(
                        "DELETE FROM schedule_state WHERE id=?", (state.id,))
        for schedule in items:
            tz = schedule.tz or self.ctx.config.current.runtime.timezone
            local_now = now.astimezone(get_timezone(tz))
            state = self.ctx.store.schedule_state.get(schedule.id)
            changed = state and state.cron is not None and (
                state.cron != schedule.cron or state.tz != tz)
            if state is None or changed:
                # 初次登记不补过去的历史；刚好落在计划时刻则当次触发。
                base = local_now - timedelta(microseconds=1)
                state = ScheduleState(id=schedule.id,
                    next_at=croniter(schedule.cron, base).get_next(datetime),
                    cron=schedule.cron, tz=tz)
            state.cron, state.tz = schedule.cron, tz
            if state.next_at > now:
                self.ctx.store.schedule_state.put(state)
                continue
            # 先保存待触发时刻；写信箱失败或进程中断后仍能补发。
            self.ctx.store.schedule_state.put(state)
            planned = croniter(schedule.cron,
                local_now + timedelta(microseconds=1)).get_prev(datetime)
            planned = planned.astimezone(self.ctx.timezone())
            key = f"sched:{schedule.id}:{planned.isoformat()}"
            payload = {**schedule.payload, "to": schedule.to,
                       "type": schedule.payload.get("type", "schedule")}
            if payload["type"] in SCHEDULE_TYPES:
                payload["schedule_id"] = schedule.id
            if payload["type"] == "director_recap" and "prompt" not in payload:
                from hypo_agent.nodes.prompts import load_prompts, prompts_dir

                payload["prompt"] = load_prompts(prompts_dir(self.ctx.config))["recap"]
            started_at = self.ctx.now() - timedelta(microseconds=1)
            event, fresh = await self.emit(key, payload)
            state.last_at = planned
            state.next_at = croniter(schedule.cron, local_now).get_next(datetime)
            with self.ctx.store.transaction():
                summary = {
                    "digest": "晚间汇总的时间到了",
                    "session_unload": "空闲会话卸载的时间到了",
                }.get(payload["type"], "定时任务的时间到了")
                entry = self.trigger_entry(event, summary, started_at,
                    detail={"schedule_id": schedule.id, "planned_at": planned.isoformat()}) if fresh else None
                self.ctx.store.schedule_state.put(state, entry)

    async def emit(self, key, payload):
        existing = self.ctx.store.events.list(dedup_key=key)
        if existing:
            return existing[0], False
        event = await self.ctx.inbox.internal("timer", key, payload)
        return event, True

    async def expirations(self, now):
        if self.ctx.config.current.gate.ask_expire_enabled:
            for ask in self.ctx.store.asks.list(status="open", limit=-1):
                if ask.expires_at.astimezone(self.ctx.timezone()) <= now:
                    await self.expire_event(f"ask_expire:{ask.id}",
                        {"to": "core", "type": "ask_expire", "ask_id": ask.id},
                        f"请示 #{ask.code} 到期了，没有等到答复", {"ask_id": ask.id})
        for task in self.ctx.store.tasks.list(limit=-1):
            if task.status in {"done", "failed", "timed_out"} or task.due is None:
                continue
            due = task.due.astimezone(self.ctx.timezone())
            if due <= now:
                next_due = None
                if task.repeat_every_s:
                    step = timedelta(seconds=task.repeat_every_s)
                    next_due = due + ((now - due) // step + 1) * step
                    if task.repeat_until and next_due > task.repeat_until.astimezone(self.ctx.timezone()):
                        next_due = None
                await self.expire_event(f"task_due:{task.id}:{due.isoformat()}",
                    {"to": task.owner_node, "type": "task_due", "tsk_id": task.id,
                     "title": task.title, "brief": task.brief,
                     "next_due": next_due.isoformat() if next_due else None},
                    f"任务到期：{task.title}", {"tsk_id": task.id})
                if task.repeat_every_s:
                    # 派送期间可能已结案或改期，保留并发写入的进展和周期设置。
                    latest = self.ctx.store.tasks.get(task.id)
                    if (latest is None or latest.status in {"done", "failed", "timed_out"}
                            or latest.due != task.due or latest.repeat_every_s != task.repeat_every_s
                            or latest.repeat_until != task.repeat_until):
                        continue
                    latest.due = next_due
                    if next_due is None:
                        latest.repeat_every_s = latest.repeat_until = None
                    latest.updated_at = now
                    self.ctx.store.tasks.put(latest)

    async def expire_event(self, key, payload, summary, refs):
        started_at = self.ctx.now() - timedelta(microseconds=1)
        event, fresh = await self.emit(key, payload)
        if fresh:
            entry = self.trigger_entry(event, summary, started_at, refs=refs)
            self.ctx.store.journal.put(entry)

    def trigger_entry(self, event, summary, started_at, **kwargs):
        # 批次号由信箱返回，但因果起点在调用之前；固定时钟下也提前一微秒。
        entry = self.ctx.entry(event.bat_id, "G1", "accept", summary,
                               evt_id=event.id, **kwargs)
        entry.at = started_at
        return entry


def build(ctx):
    duty = Duty(ctx)
    for name in SCHEDULE_TYPES:
        ctx.core_handlers[name] = duty.dispatch_proactive
    ctx.core_handlers["session_unload"] = duty.dispatch_session_unload
    ctx.core_handlers["journal_archive"] = duty.dispatch_journal_archive
    return duty
