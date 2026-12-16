"""挂单生命周期。状态变更先落盘，发送、回流与消单在事务外完成。"""
import asyncio
import re
from datetime import timedelta

from ulid import ULID

from hypo_agent.schema import AgentError, OwnerTarget, PlaceTarget, SendContent, SendRequest
from hypo_agent.store.timeline import event_place, text_parts

from . import VERBATIM_SEND_PREFIX
from .destinations import TELEGRAM, is_agent_target, matches_quote, notice_for, owner_event, resolve
from .models import (CLOSED, CommsDirectSendResponse, CommsListResponse,
                     Inquiry, NoticeHandle)
from .store import CommsStore, safe
from .transports import content_hash, edit_telegram, post_webhook, webhook_client

INQUIRY_REF = re.compile(r"^\[?(inq_[0-9A-HJKMNP-TV-Z]{26})\]?[\s:：，,]+(.+)", re.DOTALL)
PENDING_SEND = {"received", "approved", "sending", "unknown", "waiting_ask", "deferred"}


class CommsService:
    def __init__(self, ctx, *, dsh_reply_fn=None, notice_cleaner_fn=None, webhook_client=None,
                 wait_claim_grace_s=120):
        self.ctx = ctx
        self.store = CommsStore(ctx.store)
        self.dsh_reply_fn = dsh_reply_fn
        self.notice_cleaner_fn = notice_cleaner_fn
        self.webhook_client = webhook_client
        self.wait_claim_grace_s = wait_claim_grace_s
        self.waiters = {}
        self.tasks = {}
        self.maintenance = None

    async def start(self):
        self.maintenance = asyncio.create_task(self._maintain())

    async def stop(self):
        tasks = list(self.tasks.values())
        if self.maintenance:
            tasks.append(self.maintenance)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _maintain(self):
        while True:
            try:
                await self.expire_overdue()
                for inquiry_id in self.store.work():
                    self._resume(inquiry_id)
            except Exception as exc:
                self._log("system", "maintenance", "通信总机维护失败",
                          outcome="failed", detail={"error_type": type(exc).__name__})
            await asyncio.sleep(5)

    def _start(self, inquiry_id, kind, run):
        key = (inquiry_id, kind)
        task = self.tasks.get(key)
        if task is None:
            task = self.tasks[key] = asyncio.create_task(run(inquiry_id))

            def finished(result):
                self.tasks.pop(key, None)
                if not result.cancelled() and (exc := result.exception()):
                    self._log(inquiry_id, kind, "通信总机后台操作失败", outcome="failed",
                              detail={"error_type": type(exc).__name__})

            task.add_done_callback(finished)
        return task

    def _work(self, inquiry_id, **changes):
        key = "comms_work:" + inquiry_id
        work = self.store.read(key) or {}
        for field, value in changes.items():
            if value is None:
                work.pop(field, None)
            else:
                work[field] = value
        if changes:
            if work:
                self.store.write(key, work)
            else:
                self.store.delete(key)
        return work

    def _resume(self, inquiry_id):
        work = self._work(inquiry_id)
        if "dispatch" in work:
            self._start(inquiry_id, "dispatch", self._dispatch)
        if "agent_dispatch" in work:
            self._start(inquiry_id, "agent_dispatch", self._dispatch_agent)
        if "cleanup" in work:
            self._start(inquiry_id, "cleanup", self._cleanup)
        if "return" in work:
            self._start(inquiry_id, "return", self.deliver_answer)

    def _log(self, trace, action, summary, *, detail=None, **kwargs):
        journal_action = "error" if kwargs.get("outcome") == "failed" else (
            "send" if action in ("send", "dispatch", "fallback") else "ask")
        self.ctx.log(trace, "comms", journal_action, summary,
                     detail=safe({"operation": action, **(detail or {})}), **kwargs)

    def _save(self, inquiry):
        inquiry.updated_at = self.ctx.now()
        self.store.put(inquiry)

    def get(self, inquiry_id):
        result = self.store.get(inquiry_id)
        if result is None:
            raise AgentError("not_found", "通信挂单不存在")
        return result

    def list_inquiries(self, *, status=None, session_id=None, place_key=None, limit=50, offset=0):
        items, total = self.store.list(status=status, session_id=session_id, place_key=place_key,
                                       limit=limit, offset=offset)
        return CommsListResponse(inquiries=items, total=total, limit=limit, offset=offset)

    @staticmethod
    def _message(inquiry):
        if inquiry.verbatim:
            return inquiry.text
        parts = [inquiry.text.strip()]
        if inquiry.context:
            parts.append(inquiry.context.strip())
        if inquiry.options:
            parts.append("\n".join(f"{index}. {choice}" for index, choice in enumerate(inquiry.options, 1)))
        if inquiry.expected_answer:
            parts.append(f"请回复{inquiry.expected_answer.strip()}。")
        if inquiry.mode != "notify":
            parts.append("直接回复序号或引用这条消息即可。" if inquiry.options else "直接回复这条消息即可。")
        return "\n\n".join(parts)

    async def ask_or_send(self, req) -> Inquiry:
        idem = self.store.idem_key(req.idempotency_key) if req.idempotency_key else None
        duplicate = False
        with self.store.transaction():
            inquiry_id = self.store.read(idem) if idem else None
            if inquiry_id is not None:
                duplicate = True
            else:
                inquiry_id = f"inq_{ULID()}"
                at = self.ctx.now()
                inquiry_data = safe(req.model_dump())
                if req.return_to.webhook_url and inquiry_data["return_to"]["webhook_url"] != req.return_to.webhook_url:
                    raise AgentError("invalid_request", "Webhook 地址不可包含凭据")
                if len(set(inquiry_data["options"])) != len(req.options):
                    raise AgentError("invalid_request", "选项清理后无法区分，请修改选项")
                if is_agent_target(req.to):
                    thread_id = (req.thread_id or inquiry_id).strip() or inquiry_id
                    place_key = f"comms:agent:{thread_id}"
                    prior, _ = self.store.list(place_key=place_key, limit=20)
                    history = [
                        safe({
                            "inquiry_id": item.id,
                            "question": item.text[:600],
                            "answer": (item.answer_text or item.answer_choice or "")[:1200],
                            "at": item.created_at.isoformat(),
                        })
                        for item in reversed(prior)
                        if item.status == "answered" or (item.mode == "notify" and item.status == "sent")
                    ][-6:]
                    inquiry_data["to"] = "agent"
                    inquiry_data["thread_id"] = thread_id
                    inquiry = Inquiry(**inquiry_data, id=inquiry_id, resolved_place_key=place_key,
                        resolved_channel="comms", created_at=at, updated_at=at,
                        status="sent" if req.mode == "notify" else "waiting_reply")
                    self.store.put(inquiry)
                    if idem:
                        self.store.write(idem, inquiry_id)
                    self._work(inquiry_id, agent_dispatch={"history": history})
                    self._log(inquiry_id, "ask", "已登记外部 Agent 对话请求", detail={
                        "caller": self._caller(inquiry), "to": "agent",
                        "thread_id": thread_id, "mode": inquiry.mode,
                    })
                else:
                    routes, owner = resolve(self.ctx, req.to)
                    if owner:
                        inquiry_data["to"] = "owner"
                    primary = routes[0]
                    inquiry = Inquiry(**inquiry_data, id=inquiry_id, resolved_place_key=primary,
                        resolved_channel=primary.split(":", 1)[0], created_at=at, updated_at=at,
                        status="sent" if req.mode == "notify" else "waiting_reply")
                    self.store.put(inquiry)
                    if idem:
                        self.store.write(idem, inquiry_id)
                    # 通知使用 Gate 的主路由与故障转移，问答则同时投递到多个端。
                    dispatch_routes = [None] if owner and req.mode == "notify" else routes
                    prefix = VERBATIM_SEND_PREFIX if inquiry.verbatim else "snd_comms_"
                    self._work(inquiry_id, dispatch={
                        "routes": [{"place": place, "snd_id": f"{prefix}{inquiry_id}_{index}"}
                                   for index, place in enumerate(dispatch_routes)],
                        "text": self._message(inquiry),
                    })
                    self._log(inquiry_id, "ask", "已登记通信请求", detail={
                        "caller": self._caller(inquiry), "to": inquiry.to,
                        "place_key": primary, "mode": inquiry.mode,
                    })

        work = self._work(inquiry_id)
        if "dispatch" in work:
            await asyncio.shield(self._start(inquiry_id, "dispatch", self._dispatch))
        if "agent_dispatch" in work:
            await asyncio.shield(self._start(inquiry_id, "agent_dispatch", self._dispatch_agent))
        inquiry = self.get(inquiry_id)
        if not duplicate and inquiry.status == "cancelled" and inquiry.delivery_error == "send_failed":
            raise AgentError("unavailable", "没有渠道确认发出消息，请查看通信流水账")
        inquiry._duplicate = duplicate
        return inquiry

    async def _dispatch_agent(self, inquiry_id):
        work = self._work(inquiry_id).get("agent_dispatch")
        if not work:
            return
        inquiry = self.get(inquiry_id)
        payload = {
            "to": "director",
            "type": "comms_agent_ask",
            "expect": "note" if inquiry.mode == "notify" else "reply",
            "reply_place": f"comms:{inquiry.id}" if inquiry.mode != "notify" else None,
            "inquiry_id": inquiry.id,
            "thread_id": inquiry.thread_id,
            "caller": inquiry.caller.model_dump(mode="json"),
            "mode": inquiry.mode,
            "text": inquiry.text,
            "intent": inquiry.intent,
            "context": inquiry.context,
            "expected_answer": inquiry.expected_answer,
            "options": inquiry.options,
            "history": work.get("history", []),
        }
        await self.ctx.inbox.internal("system", f"comms_agent:{inquiry.id}", payload)
        with self.store.transaction():
            self._work(inquiry_id, agent_dispatch=None)

    @staticmethod
    def _caller(inquiry):
        return f"{inquiry.caller.harness}:{inquiry.caller.session_id or ''}"

    def _send_request(self, inquiry_id, snd_id, place, text, *, owner=False):
        return SendRequest(id=snd_id, trace_id=inquiry_id, from_node="core",
            kind="notify_owner" if owner else "say",
            target=OwnerTarget(owner_tier="important") if place is None else PlaceTarget(place=place),
            content=[SendContent(type="text", text=text)], content_hash=content_hash(text))

    async def _dispatch_one(self, inquiry_id, route, text):
        inquiry = self.get(inquiry_id)
        snd_id = route["snd_id"]
        place = route["place"]
        result = self.ctx.store.sends.get(snd_id)
        # Core 自己恢复不确定的发送。取消后只补记已存在的发送回执。
        if (result is None or result.status == "received") and inquiry.status in ("sent", "waiting_reply"):
            try:
                result = await self.ctx.gate.submit(self._send_request(
                    inquiry_id, snd_id, place, text, owner=inquiry.to == "owner"))
            except Exception as exc:
                result = self.ctx.store.sends.get(snd_id)
                self._log(inquiry_id, "send", "通信消息发送失败", refs={"snd_id": snd_id},
                          outcome="failed", detail={"error_type": type(exc).__name__})

        if result is None:
            return "failed"
        if result.status != "sent":
            return result.status
        actual = self.ctx.store.get_send_route(snd_id) or place or inquiry.resolved_place_key
        with self.store.transaction():
            inquiry = self.get(inquiry_id)
            if not any(notice.snd_id == snd_id for notice in inquiry.notices):
                inquiry.notices.append(notice_for(actual, snd_id, result.channel_message_id))
                self._save(inquiry)
        return "sent"

    async def _dispatch(self, inquiry_id):
        work = self._work(inquiry_id).get("dispatch")
        if not work:
            return
        routes = work["routes"]
        outcomes = await asyncio.gather(*(
            self._dispatch_one(inquiry_id, route, work["text"]) for route in routes))
        with self.store.transaction():
            inquiry = self.get(inquiry_id)
            if inquiry.notices:
                ordered = {route["snd_id"]: index for index, route in enumerate(routes)}
                inquiry.notices.sort(key=lambda notice: ordered[notice.snd_id])
                primary = inquiry.notices[0]
                inquiry.resolved_place_key = primary.place_key
                inquiry.resolved_channel = primary.channel_id
                self._save(inquiry)
            if any(status in PENDING_SEND for status in outcomes):
                return
            self._work(inquiry_id, dispatch=None)
            if not inquiry.notices and "dry_run" not in outcomes and inquiry.status in ("sent", "waiting_reply"):
                inquiry.status = "cancelled"
                inquiry.delivery_error = "send_failed"
                self._save(inquiry)
            self._log(inquiry_id, "dispatch", "已记录通信投递结果", detail={
                "caller": self._caller(inquiry), "outcomes": list(outcomes),
            })
        if inquiry.status in CLOSED:
            self._wake(inquiry_id)
            self._resume(inquiry_id)

    def _wake(self, inquiry_id):
        if entry := self.waiters.get(inquiry_id):
            entry[0].set()

    async def wait_reply(self, inquiry_id, timeout_s=30, *, claim=True):
        inquiry = self.get(inquiry_id)
        if inquiry.status in CLOSED:
            return self.claim_reply(inquiry_id) if claim else inquiry

        event, count = self.waiters.get(inquiry_id, (asyncio.Event(), 0))
        self.waiters[inquiry_id] = (event, count + 1)
        try:
            try:
                await asyncio.wait_for(event.wait(), timeout_s)
            except TimeoutError:
                pass
            return self.claim_reply(inquiry_id) if claim else self.get(inquiry_id)
        finally:
            _, count = self.waiters[inquiry_id]
            if count == 1:
                self.waiters.pop(inquiry_id)
            else:
                self.waiters[inquiry_id] = (event, count - 1)

    def claim_reply(self, inquiry_id):
        with self.store.transaction():
            inquiry = self.get(inquiry_id)
            if (inquiry.status == "answered" and inquiry.return_to.kind == "wait"
                    and not inquiry.delivered_to_caller and not inquiry.delivery_error
                    and (self.ctx.now() - inquiry.answered_at).total_seconds() <= self.wait_claim_grace_s):
                inquiry.delivered_to_caller = True
                self._save(inquiry)
                self._work(inquiry_id, **{"return": None})
            return inquiry

    def update(self, inquiry_id, req):
        with self.store.transaction():
            inquiry = self.get(inquiry_id)
            if inquiry.status != "waiting_reply":
                raise AgentError("duplicate", "挂单已结案，无法补充")
            changes = safe(req.model_dump(exclude_unset=True))
            if "text" in changes and not (changes["text"] or "").strip():
                raise AgentError("invalid_request", "问题正文不能为空")
            inquiry = Inquiry.model_validate({**inquiry.model_dump(), **changes})
            self._save(inquiry)
            self._log(inquiry_id, "update", "已补充通信挂单", detail={"fields": sorted(changes)})
        return inquiry

    def _close(self, inquiry, status, *, source=None, fallback=False):
        inquiry.status = status
        self._save(inquiry)
        if inquiry.to == "owner":
            self._work(inquiry.id, cleanup={"source": safe(source.model_dump(mode="json")) if source else None})
        if fallback:
            self._work(inquiry.id, **{"return": True})

    async def cancel(self, inquiry_id, reason=None):
        with self.store.transaction():
            inquiry = self.get(inquiry_id)
            if inquiry.status == "waiting_reply":
                self._close(inquiry, "cancelled")
                self._log(inquiry_id, "cancel", "已取消通信挂单", detail={"reason": reason})
            elif inquiry.status != "cancelled":
                raise AgentError("duplicate", "挂单已结案，无法取消")
        self.after_settle(inquiry_id)
        return inquiry

    def _settle(self, inquiry, *, answer_text, answer_choice, via, source_handle):
        if answer_choice is None and answer_text:
            answer_choice = self._choice(inquiry, answer_text)
        if inquiry.status == "answered":
            if inquiry.to == "agent" and (inquiry.answer_text, inquiry.answer_choice) != (
                    safe(answer_text), safe(answer_choice)):
                raise AgentError("duplicate", "挂单已收到其他答复")
            return False
        if inquiry.status != "waiting_reply":
            raise AgentError("duplicate", "挂单已结案，无法登记答复")
        if not (answer_text or "").strip() and not (answer_choice or "").strip():
            raise AgentError("invalid_request", "须填写答复或选项")
        if answer_choice and answer_choice not in inquiry.options:
            raise AgentError("invalid_request", "答复选项不在挂单的选项中")
        inquiry.answer_text = safe(answer_text)
        inquiry.answer_choice = safe(answer_choice)
        inquiry.answer_via = safe(via)
        inquiry.answered_at = self.ctx.now()
        self._close(inquiry, "answered", source=source_handle, fallback=inquiry.return_to.kind != "none")
        self._log(inquiry.id, "answer", "已登记通信答复", detail={"via": via})
        return True

    def after_settle(self, inquiry_id):
        self._wake(inquiry_id)
        self._resume(inquiry_id)

    async def settle_answer(self, inquiry_id, *, answer_text, answer_choice=None, via, source_handle=None):
        with self.store.transaction():
            inquiry = self.get(inquiry_id)
            accepted = self._settle(inquiry, answer_text=answer_text, answer_choice=answer_choice,
                                    via=via, source_handle=source_handle)
        if accepted:
            self.after_settle(inquiry_id)
        return inquiry

    def record_director_answer(self, inquiry_id, request, *, phase):
        """挂单与本地回执一起提交。重放只补回执，不重复回流。"""
        text = "\n".join(p.text for p in request.content if p.type == "text" and p.text).strip()
        accepted = False
        with self.store.transaction():
            try:
                inquiry = self.get(inquiry_id)
                if inquiry.to != "agent":
                    raise AgentError("forbidden", "这张挂单不接受主任答复")
                accepted = self._settle(inquiry, answer_text=text, answer_choice=None,
                                        via="director", source_handle=None)
            except AgentError as exc:
                if exc.error.code not in ("duplicate", "not_found", "forbidden", "invalid_request"):
                    raise
                error = exc.error
            else:
                error = None
            receipt = request.model_copy(update={
                "status": "failed" if error else "sent", "last_error": error,
                "channel_message_id": None if error else request.id,
            })
            self.ctx.store.set_send_route(request.id, f"comms:{inquiry_id}")
            self.ctx.outbound.record(receipt, "主任答复回执", phase=phase, wake=False,
                                     outcome="failed" if error else "ok")
        request.status, request.last_error = receipt.status, receipt.last_error
        request.channel_message_id = receipt.channel_message_id
        if not error:
            self.ctx.outbound.wake_sent(request)
        if accepted:
            self.after_settle(inquiry_id)
        return request

    def stage_director_text(self, delivery, event):
        """在会话游标的事务内暂存本轮文字，跨轮询或重启也无需读取审计日志。"""
        key = "comms_text:" + delivery.id
        text = event.data.get("text")
        if event.type == "text" and isinstance(text, str) and text.strip():
            previous = self.store.read(key)
            self.store.write(key, "\n\n".join(filter(None, (previous, safe(text.strip())))))
        elif event.type in ("turn_end", "error"):
            self.store.delete(key)

    async def finish_director_text(self, delivery):
        place = delivery.reply_place
        text = self.store.read("comms_text:" + delivery.id)
        if not text or any(getattr(send.target, "place", None) == place
                           for send in self.ctx.store.sends.list(dlv_id=delivery.id, limit=None)):
            return
        # 纯文本也经过与显式发言相同的审查、回执和恢复路径。
        send = SendRequest(id="snd_comms_text_" + delivery.id, trace_id=delivery.trace_id,
                           from_node=delivery.node_id, dlv_id=delivery.id, kind="say",
                           target=PlaceTarget(place=place), content=[SendContent(type="text", text=text)],
                           content_hash=content_hash(text))
        await self.ctx.gate.submit(send)

    def _eligible(self, inquiry, event):
        # 部分适配器以整秒报告消息时间。
        if event is not None and event.occurred_at + timedelta(seconds=1) < inquiry.created_at:
            return False
        if inquiry.to == "owner":
            return event is None or owner_event(self.ctx, event)
        return event is None or not event.from_self

    def _candidates(self, place_key, quote, *, event=None, inquiry_id=None):
        matches = []
        for inquiry in self.store.waiting_at(place_key):
            if inquiry_id and inquiry.id != inquiry_id:
                continue
            if not self._eligible(inquiry, event):
                continue
            for notice in inquiry.notices:
                if notice.place_key == place_key and (not quote or matches_quote(notice, quote)):
                    matches.append((inquiry, notice))
                    break
        return matches

    def _choice(self, inquiry, text):
        if inquiry.mode != "choose":
            return None
        value = text.strip()
        if value in inquiry.options:
            return value
        return next((choice for index, choice in enumerate(inquiry.options, 1) if str(index) == value), None)

    async def match_inbound_reply(self, place_key, speaker_name, text, *, quoted_snd_id=None):
        candidates = self._candidates(place_key, quoted_snd_id)
        if len(candidates) != 1:
            return [inquiry for inquiry, _ in candidates]
        inquiry, notice = candidates[0]
        return await self.settle_answer(inquiry.id, answer_text=text, answer_choice=self._choice(inquiry, text),
                                        via=notice.channel_id, source_handle=notice)

    def observe_inbound(self, event):
        """由信箱在消息入库事务内调用，结算与消息落盘一起提交。"""
        if (event.kind != "message" or event.disposition == "ignored" or event.passive_system
                or not event.sender or not event.place):
            return None
        text = text_parts(part for part in event.content if part.type == "text").strip()
        if event.reply_to and text.startswith("[引用前文：") and "]\n" in text:
            _, text = text.split("]\n", 1)
        if not text:
            return None
        explicit = INQUIRY_REF.match(text)
        if not (explicit or event.reply_to or event.addressed_to_assistant) and event.place.kind == "group":
            return None
        candidates = self._candidates(event_place(event), None if explicit else event.reply_to,
                                      event=event, inquiry_id=explicit[1] if explicit else None)
        if len(candidates) != 1:
            return None
        inquiry, notice = candidates[0]
        answer = explicit[2].strip() if explicit else text
        if not answer:
            return None
        self._settle(inquiry, answer_text=answer, answer_choice=self._choice(inquiry, answer),
                     via=notice.channel_id, source_handle=notice)
        return inquiry.id

    async def expire_overdue(self):
        expired = []
        with self.store.transaction():
            items, _ = self.store.list(status="waiting_reply")
            now = self.ctx.now()
            for inquiry in items:
                if (now - inquiry.created_at).total_seconds() < inquiry.ttl_s:
                    continue
                self._close(inquiry, "timed_out", fallback=inquiry.on_timeout == "notify_owner")
                self._log(inquiry.id, "expire", "通信挂单已超时")
                expired.append(inquiry.id)
        for inquiry_id in expired:
            self.after_settle(inquiry_id)
        return expired

    def record_direct_send(self, notice):
        idem = self.store.idem_key(notice.idempotency_key, scope="direct") if notice.idempotency_key else None
        with self.store.transaction():
            if idem and (previous := self.store.read(idem)):
                return CommsDirectSendResponse(**previous, duplicate=True)
            routes, _ = resolve(self.ctx, notice.to, direct_notice=True)
            place = routes[0]
            snd_id = f"snd_comms_direct_{ULID()}"
            text = safe(notice.text)
            send = self._send_request(snd_id, snd_id, place, text)
            send.status = "sent"
            send.channel_message_id = safe(notice.message_id)
            self.ctx.store.set_send_route(snd_id, place)
            self.ctx.store.sends.put(send, self.ctx.entry(snd_id, "E4", "send",
                "外部 Agent 紧急直发已补记", refs={"snd_id": snd_id}, detail=safe({
                    "operation": "direct_send_notice", "caller": self._caller(notice),
                    "place_key": place, "to": notice.to,
                    "text": text, "reason": notice.reason,
                })))
            response = CommsDirectSendResponse(snd_id=snd_id, resolved_place_key=place)
            if idem:
                self.store.write(idem, response.model_dump(exclude={"duplicate"}))
            return response

    async def deliver_answer(self, inquiry_id):
        inquiry = self.get(inquiry_id)
        if inquiry.delivered_to_caller or inquiry.fallback_notified:
            self._work(inquiry_id, **{"return": None})
            return
        if inquiry.status == "answered" and not inquiry.delivery_error:
            target = inquiry.return_to
            if target.kind == "wait":
                age = (self.ctx.now() - inquiry.answered_at).total_seconds()
                await asyncio.sleep(max(0, self.wait_claim_grace_s - age))
                inquiry = self.get(inquiry_id)
                if inquiry.delivered_to_caller:
                    return
                inquiry.delivery_error = "wait_not_claimed"
            else:
                try:
                    await self._deliver(inquiry)
                except Exception as exc:
                    code = exc.error.code if isinstance(exc, AgentError) else type(exc).__name__
                    inquiry.delivery_error = f"{target.kind}: {code}"
                else:
                    with self.store.transaction():
                        inquiry = self.get(inquiry_id)
                        inquiry.delivered_to_caller = True
                        self._save(inquiry)
                        self._work(inquiry_id, **{"return": None})
                    return
            # 消单可能在回流 await 期间修改 notices，始终更新最新副本。
            with self.store.transaction():
                current = self.get(inquiry_id)
                current.delivery_error = inquiry.delivery_error
                self._save(current)
                self._log(inquiry_id, "return", "原会话未收到通信答复",
                          outcome="failed", detail={"error": current.delivery_error})
                inquiry = current
        await self._fallback(inquiry)

    async def _deliver(self, inquiry):
        target = inquiry.return_to
        if target.kind == "dsh_session":
            session_id = target.session_id or inquiry.caller.session_id
            if not session_id:
                raise AgentError("invalid_request", "缺少会话编号")
            text = self._answer_summary(inquiry)
            if len(text) > 8000:
                text = inquiry.answer_text or inquiry.answer_choice
            if len(text) > 8000:
                raise AgentError("invalid_request", "答复超过会话文字长度限制")
            if self.dsh_reply_fn is None:
                raise AgentError("unavailable", "会话回复传输未配置")
            accepted = await self.dsh_reply_fn(session_id, text)
            if accepted is False:
                raise AgentError("unavailable", "会话未确认收到答复")
        elif target.kind == "webhook":
            if self.webhook_client is not None:
                await post_webhook(self.webhook_client, inquiry)
            else:
                async with webhook_client() as client:
                    await post_webhook(client, inquiry)

    @staticmethod
    def _answer_body(inquiry):
        answer = inquiry.answer_text or inquiry.answer_choice or ""
        if inquiry.answer_choice and inquiry.answer_choice != answer:
            answer = f"{inquiry.answer_choice}\n{answer}"
        return answer

    @classmethod
    def _answer_summary(cls, inquiry):
        return f"挂单 {inquiry.id} 收到来自 {inquiry.answer_via} 的答复\n{cls._answer_body(inquiry)}"

    def _target_label(self, inquiry):
        if is_agent_target(inquiry.to):
            return "主任"
        place = self.ctx.store.places.get(inquiry.resolved_place_key)
        if place and place.title.strip() and place.title != inquiry.resolved_place_key:
            return place.title.strip()
        channel, sep, _ = inquiry.to.partition(":")
        if sep:
            return {"wechat": "微信会话", "qq": "QQ 会话", "tg": "Telegram 会话",
                    "console": "控制台"}.get(channel.removeprefix("sim_"), "外部联系人")
        return "你" if inquiry.to == "owner" else inquiry.to

    def _owner_fallback_text(self, inquiry):
        # 引用旧通知时，原文可能带回内部编号。仅清理微信预览。
        answer = re.sub(r"(?m)^(?:挂单 inq_\S+ 收到来自 .* 的答复|委托会话 \S+:\S*)$",
                        "", self._answer_body(inquiry)).strip()
        answer = answer.replace(f"目标 {inquiry.to}", "").strip()
        if inquiry.caller.session_id:
            answer = answer.replace(self._caller(inquiry), "原会话")
        answer = re.sub(r"\binq_[0-9A-Za-z_-]{10,}\b", "这次询问", answer)
        if len(answer) > 1200:
            answer = answer[:1200] + "…\n（内容较长，完整内容可在控制台通信记录中查看）"
        return safe(f"之前有后台会话托我联系「{self._target_label(inquiry)}」，对方已回复，"
                    f"但原会话暂未取回，先同步给你：\n{answer}")

    async def _notify_external_reply(self, inquiry):
        text = self._owner_fallback_text(inquiry)
        previous = [send for send in self.ctx.store.sends.list(trace_id=inquiry.id, limit=None)
                    if isinstance(send.target, OwnerTarget) and send.content_hash == content_hash(text)]
        outcome = next((status for status in ("sent", "dry_run") if any(send.status == status for send in previous)),
                       None)
        if outcome is None and not any(send.status in PENDING_SEND for send in previous):
            try:
                sent = await self.ctx.gate.notify_owner("important", text, trace_id=inquiry.id)
                outcome = sent.status
            except Exception as exc:
                self._log(inquiry.id, "fallback", "本人通知未确认",
                          outcome="failed", detail={"error_type": type(exc).__name__})
        return outcome

    async def _fallback(self, inquiry):
        outcome = None
        if (inquiry.status == "answered" and not is_agent_target(inquiry.to)
                and inquiry.to != "owner" and inquiry.answer_via != "director"):
            outcome = await self._notify_external_reply(inquiry)
        if outcome not in ("sent", "dry_run"):
            label = self._target_label(inquiry)
            if inquiry.status == "timed_out":
                text = f"向「{label}」发出的询问已超时：\n{inquiry.text}"
            else:
                text = f"原会话暂未取回关于「{label}」的答复：\n{self._answer_body(inquiry)}"
            sent = await self.ctx.gate.submit(self._send_request(
                inquiry.id, "snd_comms_fallback_" + inquiry.id, "console:owner", safe(text), owner=True))
            outcome = sent.status
        if outcome in ("sent", "dry_run"):
            with self.store.transaction():
                inquiry = self.get(inquiry.id)
                if outcome == "sent":
                    inquiry.fallback_notified = True
                    self._save(inquiry)
                    self._log(inquiry.id, "fallback", "已完成答复或超时提醒")
                self._work(inquiry.id, **{"return": None})

    def _source_notice(self, inquiry, notice, source):
        if source:
            for field in ("channel_id", "place_key", "snd_id", "message_id"):
                value = getattr(source, field)
                if value is not None and value != getattr(notice, field):
                    return False
            return True
        return inquiry.answer_via in (notice.channel_id, notice.place_key)

    async def _cleanup(self, inquiry_id):
        work = self._work(inquiry_id).get("cleanup")
        if not work:
            return
        inquiry = self.get(inquiry_id)
        source = NoticeHandle.model_validate(work["source"]) if work["source"] else None
        remaining = [notice for notice in inquiry.notices if not notice.cleaned
                     and not self._source_notice(inquiry, notice, source)]
        outcomes = await asyncio.gather(*(self._clean_one(inquiry, notice) for notice in remaining))
        with self.store.transaction():
            current = self.get(inquiry_id)
            cleaned = {notice.snd_id for notice, ok in zip(remaining, outcomes) if ok}
            for notice in current.notices:
                if notice.snd_id in cleaned:
                    notice.cleaned = True
            if cleaned:
                self._save(current)
            if "dispatch" not in self._work(inquiry_id) and all(
                    notice.cleaned or self._source_notice(current, notice, source)
                    for notice in current.notices):
                self._work(inquiry_id, cleanup=None)

    async def _clean_one(self, inquiry, notice):
        replay_id = "snd_comms_close_" + notice.snd_id.removeprefix("snd_comms_")
        if inquiry.status == "answered":
            answer = inquiry.answer_text or inquiry.answer_choice
            summary = f"✅ 已在 {inquiry.answer_via} 答复：{' '.join(answer.split())}"
        else:
            summary = "通信挂单已" + ("超时" if inquiry.status == "timed_out" else "取消")
        try:
            if self.notice_cleaner_fn is not None:
                return await self.notice_cleaner_fn(notice, summary) is not False
            if notice.channel_id in TELEGRAM:
                await edit_telegram(self.ctx, notice, summary, replay_id)
                return True
            result = await self.ctx.gate.submit(self._send_request(
                inquiry.id, replay_id, notice.place_key, summary, owner=True))
            return result.status in ("sent", "dry_run")
        except Exception as exc:
            self._log(inquiry.id, "cleanup", "通信通知暂未清理", outcome="failed",
                      detail={"channel_id": notice.channel_id, "error_type": type(exc).__name__})
            return False
