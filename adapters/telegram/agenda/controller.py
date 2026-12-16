"""Owner-scoped Telegram callback routing, live edits and delivery scheduling."""
import asyncio
from datetime import datetime, timedelta
import logging
import re
import time

from ..client import TelegramError
from .renderer import closed_reminder, render, render_reminder
from .store import TICKET_REFRESH
from .viewmodel import TZ, build_view, day_view, starts_at
from .works_client import WorksConflict, WorksError, WorksUncertain, fingerprint, item_status, locate

log = logging.getLogger(__name__)
QUICK_VIEWS = {"日程": "day", "今日日程": "day", "刷新日程": "day", "最近日程": "week"}
DETAIL_REPLY = re.compile(r"详情\s+([1-9][0-9]?)")


class AgendaController:
    def __init__(self, config, bot, works, store, lock, *, channel_id, chat_id, thread_id,
                 archive=None, clock=None):
        self.config, self.bot, self.works, self.store = config, bot, works, store
        self.lock, self.chat_id, self.thread_id = lock, chat_id, thread_id
        self.scope = f"{channel_id}:{chat_id}:{thread_id}:{config.owner_user_id}"
        self.archive = archive if config.core_archive_enabled else None
        self.clock = clock or (lambda: datetime.now(TZ))
        self._send_after = 0.0

    def in_topic(self, message):
        if not isinstance(message, dict):
            return False
        chat = message.get("chat")
        return (isinstance(chat, dict) and type(chat.get("id")) is int and chat["id"] == self.chat_id
                and type(message.get("message_thread_id")) is int and message["message_thread_id"] == self.thread_id)

    def authorized(self, sender, message):
        return (isinstance(sender, dict) and type(sender.get("id")) is int
                and sender["id"] == self.config.owner_user_id and self.in_topic(message))

    def message_action(self, message):
        if not self.in_topic(message):
            return None
        value = message.get("text")
        if not isinstance(value, str):
            return None
        value = value.strip()
        action = QUICK_VIEWS.get(value)
        reply = message.get("reply_to_message")
        if (not self.config.rich_messages and isinstance(reply, dict)
                and type(reply_id := reply.get("message_id")) is int and (match := DETAIL_REPLY.fullmatch(value))):
            action = (reply_id, int(match[1]) - 1)
        if action is not None and not self.authorized(message.get("from"), message):
            return "denied"
        return action

    async def handle_message(self, action, update_id):
        if action == "denied":
            return
        async with self.lock:
            now = self.clock()
            day = now.date().isoformat()
            try:
                if isinstance(action, tuple):
                    message_id, index = action
                    view = self.store.reply_view(self.scope, message_id, day, index, now.timestamp())
                    if view is None:
                        await self._notice("请回复当天日程卡片，并使用卡片上的事项编号")
                        return
                    state = await self.works.read()
                    await self._edit_card(state, view, day, message_id, track=self._is_live(day, message_id))
                    return
                view = day_view(day) if action == "day" else {"mode": "week", "date": day}
                if not await self._new_card(view, day, f"manual:{update_id}", silent=True):
                    await self._notice("暂时无法发送日程卡，请稍后刷新")
            except WorksError as exc:
                await self._notice(str(exc))

    async def _answer(self, query_id, text=None, *, alert=False):
        try:
            await self.bot.answer_callback_query(query_id, text, show_alert=alert)
        except TelegramError as exc:
            self._telegram_failure(exc)

    async def handle_callback(self, query):
        query_id = query.get("id")
        if not isinstance(query_id, str) or not query_id:
            return
        message = query.get("message")
        if not self.authorized(query.get("from"), message) or type(message.get("message_id")) is not int:
            await self._answer(query_id, "无权操作这个日程话题", alert=True)
            return
        message_id, token = message["message_id"], query.get("data")
        payload = self._ticket(message_id, token)
        if payload is None:
            await self._answer(query_id, "卡片已过期或已处理，请刷新日程")
            return
        pending = None
        if payload["type"] == "mutate":
            pending = ("正在安排 15 分钟后提醒…" if payload["operation"]["action"] == "snooze" else "正在保存…")
        # Answer ahead of the shared lock and HTTP calls. The edit confirms the outcome.
        await self._answer(query_id, pending)
        async with self.lock:
            payload = self._ticket(message_id, token)
            if payload is None or payload["type"] == "noop":
                return
            try:
                if payload["type"] == "view":
                    state = await self.works.read()
                    anchor = payload["anchor"]
                    await self._edit_card(state, payload["view"], anchor, message_id,
                                          track=self._is_live(anchor, message_id))
                else:
                    await self._apply(payload, token, message_id)
            except WorksError as exc:
                await self._notice(str(exc))
            except TelegramError:
                # Editing an existing message is idempotent; the live watcher can try again.
                log.warning("Telegram 日程回调未能更新卡片")

    def _ticket(self, message_id, token):
        now = self.clock()
        payload = self.store.ticket(self.scope, message_id, token, now.timestamp())
        if payload and "anchor" in payload and payload["anchor"] != now.date().isoformat():
            return None
        return payload

    def _is_live(self, anchor, message_id):
        card = self.store.live(self.scope, anchor)
        return card is not None and card.message_id == message_id

    async def _apply(self, payload, token, message_id):
        now = self.clock()
        operation = payload["operation"]
        action = operation["action"]
        ref = payload["ref"]
        op_id = token.removeprefix("ag:")
        if action == "snooze":
            state = await self.works.read()
            _, item = locate(state.data, ref)
            if (state.revision < payload["revision"] or fingerprint(item) != payload["expected"]
                    or item_status(item) != "pending" or (starts := starts_at(item)) is None):
                raise WorksConflict("这条安排已经变化，请刷新日程")
            due = self.clock() + timedelta(minutes=15)
            self.store.add_snooze(self.scope, message_id, f"reminder:snooze:{op_id}", ref,
                                  starts.isoformat(), due.timestamp())
            notice = "将在 15 分钟后再提醒"
        else:
            self.store.use_ticket(token)
            if action == "tomorrow":
                operation = {"action": "move", "date": (now.date() + timedelta(days=1)).isoformat()}
            try:
                state = await self.works.apply(ref=ref, expected=payload["expected"], base_revision=payload["revision"],
                                               operation=operation, op_id=op_id)
            except WorksUncertain as exc:
                if "reminder" in payload:
                    await self._close_reminder(payload["reminder"], message_id, str(exc))
                    return
                raise
            notice = {
                "done": "已标为完成" if operation.get("value") else "已撤销完成",
                "attendance": "已标为本次不去" if operation.get("value") else "已恢复参加",
                "important": "已标为重要" if operation.get("value") else "已取消重要",
                "move": f"已改期到 {operation.get('date')}",
                "tomorrow": f"已改期到 {operation.get('date')}",
                "delete": "已删除这条安排",
            }[action]
        if "reminder" in payload:
            await self._close_reminder(payload["reminder"], message_id, notice)
            await self._sync_live(state)
        else:
            anchor = payload["anchor"]
            await self._edit_card(state, payload["view"], anchor, message_id, notice=notice,
                                  track=self._is_live(anchor, message_id))

    async def _close_reminder(self, summary, message_id, notice):
        self.store.close_reminder(self.scope, message_id, summary, notice)
        await self._edit_reminder(message_id, summary, notice)

    async def _edit_reminder(self, message_id, summary, notice):
        if time.monotonic() < self._send_after:
            return
        try:
            await self._transmit(closed_reminder(summary, notice), message_id=message_id)
        except TelegramError as exc:
            if exc.ambiguous or exc.status in (None, 429):
                return
            if not exc.not_found:
                await self._notice(notice)
        self.store.edit_accepted(self.scope, message_id)

    def _issuer(self, anchor=None):
        entries = []

        def issue(label, payload):
            token = self.store.new_token()
            if anchor is not None:
                payload = {**payload, "anchor": anchor}
            entries.append((token, payload))
            return {"text": label, "callback_data": token}

        return entries, issue

    def _telegram_failure(self, error):
        if error.status == 429:
            self._send_after = max(self._send_after, time.monotonic() + (error.retry_after or 1))

    async def _transmit(self, presentation, *, message_id=None, silent=True):
        rich = self.config.rich_messages
        options = {"reply_markup": presentation.reply_markup}
        if rich:
            options["rich_message"] = presentation.rich_message
        else:
            options.update(text=presentation.html, parse_mode="HTML")
        try:
            if message_id is not None:
                result = await self.bot.edit_message_text(self.chat_id, message_id, **options)
            else:
                options.update(message_thread_id=self.thread_id, disable_notification=silent)
                send = self.bot.send_rich_message if rich else self.bot.send_message
                result = await send(self.chat_id, **options)
        except TelegramError as exc:
            self._telegram_failure(exc)
            if exc.not_modified and message_id is not None:
                return message_id
            raise
        if not isinstance(result, dict) or type(delivered := result.get("message_id")) is not int:
            raise TelegramError("Telegram 未确认日程卡的消息编号", ambiguous=True)
        chat = result.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        thread = result.get("message_thread_id")
        if ((message_id is not None and delivered != message_id)
                or (chat_id is not None and chat_id != self.chat_id)
                or (thread is not None and thread != self.thread_id)):
            raise TelegramError("Telegram 未确认日程卡的话题或内容", ambiguous=True)
        if chat_id is None or thread is None or (rich and not result.get("rich_message")):
            log.warning("agenda_receipt_degraded reason=optional_fields_missing")
        return delivered

    async def _notice(self, text):
        if time.monotonic() < self._send_after:
            return
        try:
            await self.bot.send_message(self.chat_id, text, message_thread_id=self.thread_id, disable_notification=True)
        except TelegramError as exc:
            self._telegram_failure(exc)

    async def _send_delivery(self, slot, presentation, tickets, *, silent, live=None):
        if time.monotonic() < self._send_after:
            return False
        if live is not None and live[0] != self.clock().date().isoformat():
            return False
        if not self.store.reserve(self.scope, slot, self.clock().timestamp()):
            return self.store.delivery_state(self.scope, slot) == "sent"
        try:
            message_id = await self._transmit(presentation, silent=silent)
            self.store.display(self.scope, message_id, self.clock().timestamp(), tickets,
                               live=live, slot=slot, archive=presentation.plain if self.archive else None)
        except TelegramError as exc:
            rate_limited = not exc.ambiguous and exc.status == 429
            retryable = not exc.ambiguous and (
                rate_limited or exc.category in ("ConnectError", "ConnectTimeout", "PoolTimeout", "TLS", "ConnectionRefused"))
            delay = max(self.config.sync_interval_s, exc.retry_after or 0)
            retry_at = self.clock().timestamp() + delay if retryable else None
            failure = self.store.fail_delivery(self.scope, slot, "uncertain" if exc.ambiguous else "failed",
                                               retry_at=retry_at, rate_limited=rate_limited)
            log.warning("agenda_delivery_failed reason=%s http_status=%s state=%s",
                        exc.category, exc.status, failure)
            return False
        except BaseException:
            self.store.fail_delivery(self.scope, slot, "uncertain")
            raise
        return True

    async def _new_card(self, view, anchor, slot, *, silent, state=None):
        delivery = self.store.delivery_state(self.scope, slot)
        if delivery not in (None, "retry"):
            return delivery == "sent"
        state = state if state is not None else await self.works.read()
        now = self.clock()
        model = build_view(state.data, view, now)
        tickets, issue = self._issuer(anchor)
        presentation = render(model, state, issue, now, rich=self.config.rich_messages)
        return await self._send_delivery(slot, presentation, tickets, silent=silent,
                                         live=(anchor, model.view, model.signature()))

    async def _edit_card(self, state, view, anchor, message_id, *, track, notice="", model=None):
        now = self.clock()
        if anchor != now.date().isoformat():
            return
        model = model or build_view(state.data, view, now)
        tickets, issue = self._issuer(anchor)
        presentation = render(model, state, issue, now, rich=self.config.rich_messages, notice=notice)
        try:
            await self._transmit(presentation, message_id=message_id)
        except TelegramError as exc:
            if not exc.not_found:
                raise
            self.store.forget(self.scope, anchor, message_id)
            return
        live = (anchor, model.view, model.signature()) if track else None
        self.store.display(self.scope, message_id, now.timestamp(), tickets, live=live)

    async def _sync_live(self, state):
        now = self.clock()
        day = now.date().isoformat()
        live = self.store.live(self.scope, day)
        if live is None or time.monotonic() < self._send_after:
            return
        model = build_view(state.data, live.view, now)
        if model.signature() == live.signature and now.timestamp() - live.updated < TICKET_REFRESH:
            return
        try:
            await self._edit_card(state, live.view, day, live.message_id, track=True, model=model)
        except TelegramError:
            log.warning("Telegram 日程卡片将在下轮同步")

    async def _reminder(self, state, slot, ref, item, *, snoozed=False):
        delivery = self.store.delivery_state(self.scope, slot)
        if delivery not in (None, "retry"):
            return delivery == "sent"
        tickets, issue = self._issuer()
        presentation = render_reminder(ref, item, state.revision, issue, self.clock(), snoozed=snoozed)
        return await self._send_delivery(slot, presentation, tickets, silent=False)

    async def _scheduled_reminders(self, state, now):
        lead = timedelta(minutes=self.config.reminder_lead_minutes)
        for kind in ("event", "task"):
            for item in state.data[kind + "s"]:
                if item_status(item) != "pending" or (starts := starts_at(item)) is None:
                    continue
                elapsed = (now - (starts - lead)).total_seconds()
                if 0 <= elapsed <= self.config.reminder_catchup_s:
                    ref = f"{kind}:{item['id']}"
                    await self._reminder(state, f"reminder:{ref}:{starts.isoformat()}", ref, item)

    async def _snoozes(self, state, now):
        # The tick's state is freshly read after the snooze was recorded.
        for slot, ref, saved_start, due in self.store.due_snoozes(self.scope, now.timestamp()):
            try:
                _, item = locate(state.data, ref)
            except WorksConflict:
                log.warning("agenda_snooze_dropped reason=item_missing")
                self.store.remove_snooze(self.scope, slot)
                continue
            starts = starts_at(item)
            expired = now.timestamp() - due > self.config.reminder_catchup_s
            if expired or item_status(item) != "pending" or starts is None or starts.isoformat() != saved_start:
                log.warning("agenda_snooze_dropped reason=%s", "catchup_elapsed" if expired else "item_changed")
                self.store.remove_snooze(self.scope, slot)
            elif await self._reminder(state, slot, ref, item, snoozed=True):
                self.store.remove_snooze(self.scope, slot)
            elif (delivery := self.store.delivery_state(self.scope, slot)) in ("failed", "uncertain"):
                log.warning("agenda_snooze_dropped reason=delivery_%s", delivery)
                self.store.remove_snooze(self.scope, slot)

    async def tick(self):
        async with self.lock:
            now = self.clock()
            self.store.prune(self.scope, now.date().isoformat(), now.timestamp())
            for message_id, summary, notice in self.store.pending_edits(self.scope):
                await self._edit_reminder(message_id, summary, notice)
            state = await self.works.read()
            now = self.clock()
            day = now.date().isoformat()
            if now.hour == self.config.daily_hour and now.minute <= self.config.daily_catchup_minutes:
                await self._new_card(day_view(day), day, f"daily:{day}", silent=False, state=state)
            await self._sync_live(state)
            await self._scheduled_reminders(state, now)
            await self._snoozes(state, now)

    async def _flush_archive(self):
        if self.archive is None:
            return
        for slot, text in self.store.archives(self.scope):
            if not await self.archive(f"agenda:{self.scope}:{slot}", text):
                break
            self.store.archive_accepted(self.scope, slot)

    async def run_loop(self):
        while True:
            try:
                await self.tick()
            except Exception as exc:
                log.warning("Telegram 日程同步暂时失败（%s）", type(exc).__name__)
            try:
                await self._flush_archive()
            except Exception as exc:
                log.warning("Telegram 日程归档暂时失败（%s）", type(exc).__name__)
            await asyncio.sleep(self.config.sync_interval_s)
