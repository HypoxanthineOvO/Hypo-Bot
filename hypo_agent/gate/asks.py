"""请示的建立、通知、答复、过期和回告。"""
import asyncio
import difflib
import json
import re
from datetime import datetime, timedelta
from hypo_agent.schema import *
from .display import approval_explanation, approval_origin, clean_chat_text, parameter_lines, readable, send_part_text
from .ask_details import AskDetails
from .night_mode import evaluate_night_autonomous
from .secrets import redact_secrets


BINARY_OPTIONS = {("同意", "拒绝"), ("是", "否"), ("允许", "拒绝"), ("批准", "拒绝")}
DAILY_CODE_KEY = "gate:ask_code_daily"
SEND_QUESTION = "这条可以发出去吗？"
_SEND_REASON_PREFIXES = ("需要本人特别授权：", "拦下：", "留待晚间汇总：")
_OPTION_NUMBER = re.compile(r"^[（(]?(?:选(?:项)?\s*)?\d+\s*[.．、)）：:]\s*")
_APPROVAL_CHOICES = {"同意", "是", "允许", "批准", "allow", "approve", "yes"}
_SECRET_BLOCK_REASON = re.compile(
    r"block_external_secrets|密码|凭据|密钥|私钥|对外.*(?:秘密|泄[露漏])|\bcredentials?\b", re.I,
)
_URGENT_NIGHT_ASK = re.compile(
    r"安全(?:告警|警报|事件)|系统(?:故障|宕机|崩溃)|生产(?:故障|事故|宕机)|"
    r"(?:凭据|密钥|密码)(?:已|疑似)?泄[露漏]|(?:核心|生产)服务(?:中断|不可用)|"
    r"\b(?:(?:critical|urgent)\s+(?:security|system)\s+(?:alert|incident|failure)|"
    r"(?:system|production|service)\s+(?:outage|down)|(?:credential|secret)\s+leak)\b", re.I,
)
_HARD_REDLINE_ASK_ACTIONS = frozenset({
    "delete_data", "auth_secret_change", "spend_money",
    "external_secret_transfer", "vault_access", "core_code_deploy",
})
_SENSITIVE_CAP_LABELS = _HARD_REDLINE_ASK_ACTIONS | {
    "money", "auth", "secret", "secrets", "credential", "credentials", "private_key", "token",
}
_HARD_REDLINE_ASK_TEXT = re.compile(
    r"付款|支付|转账|花钱|付费|扣[费款]|续费|充值|购买|"
    r"删库|(?:删(?:除)?|清空|擦除).{0,12}(?:数据|数据库|表)|"
    r"私钥|密钥|鉴权|令牌|(?:改|重置|轮换|变更|修改|更新|泄[露漏]|外发).{0,8}(?:密码|口令)|"
    r"(?:读取|查看|取用|使用|注入|外发|发送|上传).{0,12}(?:凭据|密码库|密码)|对外泄密|"
    r"(?:核心|生产).{0,12}(?:部署|上线|发布)|(?:部署|上线|发布).{0,12}(?:核心|生产)|"
    r"(?<![a-z0-9_])(?:passbridge|hypo-vault|vault|tokens?|private[-_ ]key|api[-_ ]key|credentials?|"
    r"payment|pay|spend|transfer[-_ ]funds|charge|purchase|"
    r"(?:delete|drop|truncate)[-_ ](?:data|database|table)|"
    r"(?:reset|change|rotate)[-_ ]password|"
    r"(?:deploy|release)[-_ ](?:to[-_ ])?(?:core|production))(?![a-z0-9_])", re.I,
)
_REJECTED_CHOICE = re.compile(
    r"^(?:拒绝|否(?:$|[，,。；;\s])|不同意|不批准|不允许|不放行|不执行|不处理|不改|暂缓|取消|"
    r"有误|错误|跳过|先不|驳回|没同意|(?:保持|先|暂时?|继续)?(?:静默|沉默|不发言|不放行|(?:仅|只)?旁听)|"
    r"只看不说|(?:no|reject|deny|decline|cancel|error|skip|quiet|silent|mute)\b)"
)


def _normalize_choice(choice):
    return _OPTION_NUMBER.sub("", choice.strip()).strip("。.!！ ").casefold()


def _is_owner_approval(ask, *, selected_option=False):
    if (not ask or ask.status != "answered" or not ask.answer or ask.answer.via not in ("chat", "console")
            or ask.answer.choice not in ask.options):
        return False
    choice = _normalize_choice(ask.answer.choice)
    return choice in _APPROVAL_CHOICES or bool(selected_option and choice and not _REJECTED_CHOICE.match(choice))


def is_bound_ask(ctx, ask: Ask) -> bool:
    if ask.blocks is not None:
        return True
    if ctx.store.db.execute("SELECT 1 FROM meta WHERE key IN (?, ?, ?, ?, ?)", (
            "gate:ask_bound:" + ask.id, "proposal:" + ask.id, "guide_proposal:" + ask.id,
            "guide_request:" + ask.id, "inbox:members:" + ask.id)).fetchone():
        return True
    # Older permission proposals discarded their binding after recording the resolution.
    return ctx.store.db.execute(
        "SELECT 1 FROM journal WHERE json_extract(data,'$.trace_id')=? "
        "AND json_extract(data,'$.refs.ask_id')=? AND json_extract(data,'$.module')='F1' "
        "AND json_extract(data,'$.action')='archive_write' AND json_extract(data,'$.summary') IN (?, ?) LIMIT 1",
        (ask.trace_id, ask.id, "已按你的答复应用权限提议", "权限提议已丢弃，未改变权限"),
    ).fetchone() is not None


def owner_approved_ask_note(ctx, delivery) -> Ask | None:
    if not delivery or delivery.expect != "note":
        return None
    ask_id = (delivery.facts or {}).get("ask_id")
    if not isinstance(ask_id, str) or delivery.id != f"dlv_note_{ask_id}":
        return None
    saved = ctx.store.deliveries.get(delivery.id)
    if not (saved and saved.expect == "note" and (saved.facts or {}).get("ask_id") == ask_id
            and saved.trace_id == delivery.trace_id and saved.node_id == delivery.node_id):
        return None
    ask = ctx.store.asks.get(ask_id)
    if (ask and ask.trace_id == delivery.trace_id and ask.from_node == delivery.node_id
            and _is_owner_approval(ask, selected_option=True) and not is_bound_ask(ctx, ask)):
        return ask
    return None


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def _short_question(text: str) -> str:
    """请示标题完整保留，只合并多余空白；手机上能否读完由渠道分片负责。"""
    return _one_line(text)


def _send_reason(reason: str) -> str:
    text = reason.strip()
    for prefix in _SEND_REASON_PREFIXES:
        text = text.removeprefix(prefix)
    return text.strip("。 ")


def _compact_change_block(lines: list[str], *, label: str) -> str:
    kept = [line.rstrip() for line in lines if line.strip()]
    return f"{label}：\n" + "\n".join(kept) if kept else ""


def _compact_change_lines(before: str, after: str) -> list[str]:
    b = before.strip()
    a = after.strip()
    if not b and not a:
        return []
    if len(b) <= 120 and len(a) <= 120 and b.count("\n") <= 3 and a.count("\n") <= 3:
        out: list[str] = []
        if b:
            out.append(f"改动前：\n{b}")
        if a:
            out.append(f"改动后：\n{a}")
        return out
    old_lines = b.splitlines()
    new_lines = a.splitlines()
    removed: list[str] = []
    added: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines).get_opcodes():
        if tag in ("replace", "delete"):
            removed.extend(old_lines[i1:i2])
        if tag in ("replace", "insert"):
            added.extend(new_lines[j1:j2])
    if not removed and b:
        removed = old_lines
    if not added and a:
        added = new_lines
    out = []
    if b_block := _compact_change_block(removed, label="改动前"):
        out.append(b_block)
    if a_block := _compact_change_block(added, label="改动后"):
        out.append(a_block)
    out.append("（只列出改动的行，上下文见控制台）")
    return out


class Asks(AskDetails):
    def meta_get(self, name):
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def meta_put(self, name, value):
        self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                                  (name, json.dumps(value, ensure_ascii=False)))

    def ask_done(self, ask_id):
        try:
            return self.meta_get("gate:ask_done:" + ask_id) is True
        except (ValueError, TypeError):
            return False

    def blocking_ask(self, field, object_id):
        row = self.ctx.store.db.execute("SELECT data FROM asks WHERE json_extract(data,?)=? "
            "ORDER BY rowid LIMIT 1", ("$.blocks." + field, object_id)).fetchone()
        return Ask.model_validate_json(row[0]) if row else None

    async def ask(self, trace_id, from_node, args, *, ask_id=None, notify=True, bound_kind=None):
        return await self.new_ask(trace_id, from_node, args, ask_id=ask_id, notify=notify, bound_kind=bound_kind)

    async def new_ask(self, trace_id, from_node, args, blocks=None, *, ask_id=None, notify=True, bound_kind=None):
        ctx = self.ctx
        with ctx.store.transaction():
            if ask_id and (existing := ctx.store.asks.get(ask_id)):
                return existing
            if not args.options or (args.default_option is not None and args.default_option not in args.options):
                raise AgentError("invalid_request", "请示必须有可选项，默认选项也必须在其中")
            now = ctx.now()
            gate = ctx.config.current.gate
            ttl = timedelta(seconds=gate.ask_ttl_s) if gate.ask_expire_enabled else timedelta(days=3650)
            ask = Ask(id=ask_id or new_id("ask"), code=self._next_code(now),
                trace_id=trace_id, from_node=from_node, **args.model_dump(), blocks=blocks, expires_at=now + ttl)
            if bound_kind:
                self.meta_put("gate:ask_bound:" + ask.id, {"kind": bound_kind})
            if isinstance(blocks, SendBlock):
                request = ctx.store.sends.require(blocks.snd_id)
                request.status, request.verdict.ask_id = "waiting_ask", ask.id
                ctx.store.sends.put(request)
            if isinstance(blocks, CapBlock):
                call = ctx.store.cap_calls.require(blocks.cap_id)
                call.status = "waiting_ask"
                ctx.store.cap_calls.put(call)
            ctx.store.asks.put(ask, ctx.entry(trace_id, "E2", "ask", "请示已建立",
                refs={"ask_id": ask.id, "node_id": from_node}, detail=self.ask_detail(ask, phase="created")))
            self.meta_put("gate:ask_notice:" + ask.id, {"snd_id": "snd_notice_" + ask.id,
                "pending": True, "last_attempt": None})
        if notify:
            await self.send_ask_notice(ask.id)
        return ctx.store.asks.require(ask.id)

    def _next_code(self, now):
        ctx = self.ctx
        if not ctx.config.current.gate.ask_code_reset_daily:
            return ctx.store.db.execute(
                "SELECT COALESCE(MAX(json_extract(data,'$.code')),0)+1 FROM asks").fetchone()[0]
        today = now.astimezone(self.ctx.timezone()).date().isoformat()
        counter = self.meta_get(DAILY_CODE_KEY) or {}
        candidate = int(counter["last"]) + 1 if counter.get("day") == today else 1
        active_codes = {ask.code for ask in ctx.store.asks.list(status="open", limit=None)}
        while candidate in active_codes:
            candidate += 1
        self.meta_put(DAILY_CODE_KEY, {"day": today, "last": candidate})
        return candidate

    def resolve_ask_id(self, reference: str) -> str:
        code = reference.strip().removeprefix("#")
        if not re.fullmatch(r"[0-9]{1,19}", code) or int(code) > 2**63 - 1:
            return reference
        row = self.ctx.store.db.execute(
            "SELECT id FROM asks WHERE json_extract(data,'$.code')=? "
            "ORDER BY (json_extract(data,'$.status')='open') DESC, rowid DESC LIMIT 1",
            (int(code),)).fetchone()
        return row[0] if row else reference

    async def ask_for_send(self, request):
        person = self.delivery_person(request)
        if isinstance(request.target, PersonTarget):
            person = self.ctx.store.persons.get(request.target.person_id)
        place = self.ctx.store.places.get(getattr(request.target, "place", ""))
        if place and place.kind == "direct" and place.peer_person_id:
            person = self.ctx.store.persons.get(place.peer_person_id)
        delivery = self.source_delivery(request)
        quote = "\n".join(c.text or "" for e in (delivery.events if delivery else []) for c in e.content)
        outgoing = "；".join(send_part_text(self.ctx, part, empty_text="空白文字") for part in request.content)
        reason = _send_reason(readable(self.ctx, request.verdict.reason))
        args = AskOwnerArgs(question=SEND_QUESTION, context=AskContext(
            who=person.name if person else "身份未确认的人", where=place.title if place else "私聊",
            quote=readable(self.ctx, redact_secrets(quote)) or "没有可引用的原话",
            guess="准备发送：" + readable(self.ctx, outgoing) + (f"（{reason}）" if reason else "")),
            options=["同意", "拒绝"], urgency="nightly" if request.deferrable else "now")
        return await self.new_ask(request.trace_id, request.from_node, args, SendBlock(snd_id=request.id))

    def ask_text(self, ask):
        ctx = self.ctx
        context = ask.context
        if isinstance(ask.blocks, CapBlock):
            question, fields, explanation = self.capability_notice(ask)
            lines = [f"[#{ask.code}] {clean_chat_text(ctx, question)}", *fields]
            if explanation.strip():
                lines.append(explanation.strip())
        elif isinstance(ask.blocks, TaskBlock):
            lines = [f"[#{ask.code}] {clean_chat_text(ctx, ask.question)}"]
            where = clean_chat_text(ctx, context.where)
            subject = clean_chat_text(ctx, ask.change.subject) if ask.change else ""
            if subject and subject not in ask.question:
                lines.append(f"事项：{subject}" + (f"（{where}）" if where else ""))
            elif where:
                lines.append(where)
            guess = clean_chat_text(ctx, context.guess)
            after = ask.change.after if ask.change else ""
            command = after.casefold()
            if (len(after.splitlines()) > 1 or len(after) > 120
                    or "passbridge" in command or "hypo-vault" in command):
                guess += "（完整命令与报告留控制台）"
            if guess:
                lines.append(guess)
        else:
            question_text = _short_question(clean_chat_text(ctx, ask.question))
            lines = [f"[#{ask.code}] {question_text}"]
            internal_who = {"主任", "办公室主任", "主人指令", "core", "系统", "核心审批", "请示通知链路", "排查报告"}
            internal_where = {"组织与花名册维护", "能力调用", "核心审批", "请示通知链路", "排查报告", "内部链路"}
            internal_tokens = ("排查报告", "请示通知链路", "核心审批")
            raw_who = context.who.strip()
            raw_where = context.where.strip()
            who = ("" if raw_who in internal_who
                   or re.search(r"(?<![A-Za-z0-9])codex(?![A-Za-z0-9])", raw_who, re.IGNORECASE)
                   or any(tok in raw_who for tok in internal_tokens)
                   else context.who)
            where = ("" if raw_where in internal_where
                     or re.search(r"(?<![A-Za-z0-9])codex(?![A-Za-z0-9])", raw_where, re.IGNORECASE)
                     or any(tok in raw_where for tok in internal_tokens)
                     else context.where)
            who, where = clean_chat_text(ctx, who), clean_chat_text(ctx, where)
            if who and who in question_text:
                who = ""
            if who and where and who != where:
                lines.append(f"{who}（{where}）")
            elif who or where:
                lines.append(who or where)
            quote = clean_chat_text(ctx, context.quote)
            if quote and quote != "没有可引用的原话" and not quote.startswith("群内刚收到助手渠道消息"):
                lines.append(f"原话：{quote}")
            guess = clean_chat_text(ctx, context.guess)
            guess_s = guess.strip()
            q_s = question_text.strip()
            if (guess_s and not guess_s.startswith("这些字段只能在你确认后修改：")
                    and guess_s not in q_s and q_s not in guess_s):
                lines.append(guess)
            if ask.change and (ask.change.before.strip() or ask.change.after.strip()):
                if subject := clean_chat_text(ctx, ask.change.subject):
                    lines.append(f"改动：{subject}")
                before_clean = clean_chat_text(ctx, ask.change.before)
                after_clean = clean_chat_text(ctx, ask.change.after)
                lines.extend(_compact_change_lines(before_clean, after_clean))
        if len(ask.options) == 1:
            lines.append(f"回「{ask.code} {_one_line(ask.options[0])}」就行")
        elif tuple(ask.options) in BINARY_OPTIONS:
            lines.append(f"回「{ask.code} {'/'.join(ask.options)}」就行")
        else:
            lines.extend(f"{idx}. {_one_line(option)}" for idx, option in enumerate(ask.options, 1))
            positions = "1/2…" if len(ask.options) > 2 else "1/2"
            lines.append(f"回「{ask.code} 选{positions}」就行")
        return "\n".join(lines)

    def capability_notice(self, ask):
        context = ask.context
        question = ask.question
        if question.startswith("是否同意这次调用“") and question.endswith("”？"):
            question = "同意" + question.removeprefix("是否同意这次调用“").removesuffix("”？") + "吗？"
        if context.where != "能力调用":
            explanation = context.guess
            origin, marker, _ = explanation.partition("请你确认，同意后我会")
            if marker and (not origin or origin.startswith("这项操作来自")):
                explanation = approval_explanation([], origin.removeprefix("这项操作来自").removesuffix("。"))
            return question, context.quote.splitlines(), explanation
        # 仍待通知的旧请示已经保存了一份脱敏参数快照。
        try:
            values = json.loads(context.quote)
        except ValueError:
            values = None
        if not isinstance(values, dict):
            quote = clean_chat_text(self.ctx, context.quote)
            return question, [quote] if quote else [], "请在控制台核对操作详情后答复。"
        call = self.ctx.store.cap_calls.get(ask.blocks.cap_id)
        fields = parameter_lines(self.ctx, values, call.capability_id if call else None)
        return question, fields, approval_explanation(fields, approval_origin(self.ctx, self.ask_source(ask)))

    async def send_ask_notice(self, ask_id):
        async with self.notice_locks.setdefault(ask_id, asyncio.Lock()):
            ask = self.ctx.store.asks.require(ask_id)
            if ask.status != "open":
                return
            notice = self.meta_get("gate:ask_notice:" + ask_id)
            if notice and not notice.get("pending") and self.ctx.store.sends.get(notice["snd_id"]):
                return
            await self.deliver_ask(ask)

    def resolve_target(self, request):
        routes = super().resolve_target(request)
        if (len(routes) < 2 or request.trace_id == "system" or request.from_node != "core"
                or not isinstance(request.target, OwnerTarget) or not request.id.startswith("snd_notice_ask_")):
            return routes
        for previous in reversed(self.ctx.store.sends.list(trace_id=request.trace_id, status="sent", limit=None)):
            if (previous.id == request.id or previous.from_node != "core"
                    or not previous.id.startswith("snd_notice_ask_")):
                continue
            if self._is_quiet_owner_notice(previous):
                # A quiet notice must not pin an important notice to the info fallback.
                continue
            route = self.ctx.store.get_send_route(previous.id)
            if route in routes:
                # Keep the other configured destinations available for a confirmed send failure.
                return [route, *(item for item in routes if item != route)]
        return routes

    async def deliver_ask(self, ask):
        lock_key = ("trace", ask.trace_id) if ask.trace_id != "system" else ("ask", ask.id)
        async with self.notice_locks.setdefault(lock_key, asyncio.Lock()):
            if self.ctx.store.asks.require(ask.id).status != "open":
                return
            if self.close_stale_reply_ask(ask):
                await self.ctx.runtime.settle_batch(ask.trace_id)
                return
            return await self._deliver_ask_notice(ask)

    def close_stale_reply_ask(self, ask):

        reply = self.stale_reply_ask(ask)
        if not reply:
            return False
        ctx = self.ctx
        with ctx.store.transaction():
            ask.status, ask.answer = "expired", None
            self.meta_put("gate:ask_closed:" + ask.id, {"reason": OWNER_ALREADY_REPLIED})
            self.meta_put("gate:ask_done:" + ask.id, True)
            ctx.store.asks.put(ask, ctx.entry(ask.trace_id, "E2", "ask", "本人已回复，代回请示关闭",
                outcome="skipped", refs={"ask_id": ask.id},
                detail=self.ask_detail(ask, phase="closed", close_reason=OWNER_ALREADY_REPLIED)))
            if isinstance(ask.blocks, SendBlock):
                self.cancel_stale_send(ctx.store.sends.require(ask.blocks.snd_id))
            self.retire_ask_notice(ask)
            ctx.inbox.log_owner_already_replied(ask.trace_id, reply, snd_id="snd_notice_" + ask.id)
        return True

    def _is_urgent_night_ask(self, ask: Ask) -> bool:
        if isinstance(ask.blocks, TaskBlock):
            proposal = self.meta_get("worker:proposal:" + ask.blocks.tsk_id) or {}
            if (proposal.get("hard_redline_risk") or proposal.get("action_kind") in _HARD_REDLINE_ASK_ACTIONS
                    or ask.blocks.action_kind in _HARD_REDLINE_ASK_ACTIONS):
                return True
        if isinstance(ask.blocks, CapBlock):
            call = self.ctx.store.cap_calls.get(ask.blocks.cap_id)
            if call and (any(label.info_class.casefold() in _SENSITIVE_CAP_LABELS or self.rule_for(label).never
                             for label in call.labels)
                         or any(cap.id == call.capability_id and cap.effect == "act"
                                for cap in self.ctx.capability.list())):
                return True
        if isinstance(ask.blocks, SendBlock):
            request = self.ctx.store.sends.get(ask.blocks.snd_id)
            if request and request.verdict and _SECRET_BLOCK_REASON.search(request.verdict.reason):
                return True
        text = "\n".join((
            ask.question,
            ask.context.guess,
            ask.change.subject if ask.change else "",
            ask.change.before if ask.change else "",
            ask.change.after if ask.change else "",
        ))
        return bool(_URGENT_NIGHT_ASK.search(text) or (ask.blocks is None and _HARD_REDLINE_ASK_TEXT.search(text)))

    def _downgrade_night_ask_notice(self, ask, request, detail):
        target = request.target
        if ask.urgency == "nightly" or not isinstance(target, OwnerTarget):
            return
        if target.owner_tier == "important" and request.status in ("received", "failed"):
            night = evaluate_night_autonomous(self.ctx)
            if (night["active"] and night["suppress_non_urgent_owner_interrupts"]
                    and not self._is_urgent_night_ask(ask)):
                request.target = target.model_copy(update={"owner_tier": "info"})
                if self.ctx.store.sends.get(request.id):
                    self.ctx.store.sends.put(request)
        if request.target.owner_tier == "info":
            detail.update(night_downgraded=True, original_tier="important")

    async def _deliver_ask_notice(self, ask):
        request_id = "snd_notice_" + ask.id
        request = self.ctx.store.sends.get(request_id)
        if request is None:
            request = self.owner_request("nightly" if ask.urgency == "nightly" else "important",
                self.ask_text(ask), topic="请示", trace_id=ask.trace_id, request_id=request_id)
        detail = self.ask_detail(ask, phase="notice")
        self._downgrade_night_ask_notice(ask, request, detail)
        result = await self._submit(request)
        detail["notice_status"] = result.status
        detail["error"] = result.last_error.model_dump(mode="json") if result.last_error else None
        self.ctx.log(ask.trace_id, "E2", "ask", "请示通知", refs={"ask_id": ask.id, "snd_id": result.id},
            detail=detail, outcome="failed" if result.status in ("failed", "unknown") else "ok")
        self.meta_put("gate:ask_notice:" + ask.id,
            {"snd_id": result.id, "last_attempt": self.ctx.now().isoformat()})
        return result

    def ask_source(self, ask):
        if isinstance(ask.blocks, SendBlock):
            item = self.ctx.store.sends.get(ask.blocks.snd_id)
        elif isinstance(ask.blocks, CapBlock):
            item = self.ctx.store.cap_calls.get(ask.blocks.cap_id)
        elif isinstance(ask.blocks, TaskBlock):
            proposal = self.meta_get("worker:proposal:" + ask.blocks.tsk_id)
            if not proposal or proposal.get("ask_id") != ask.id:
                return None
            dlv_id = proposal.get("origin_dlv_id")
            return self.ctx.store.deliveries.get(dlv_id) if dlv_id else None
        else:
            return None
        return self.ctx.store.deliveries.get(item.dlv_id) if item and item.dlv_id else None

    def mark_delivery_closed(self, ask, source, reason):
        with self.ctx.store.transaction():
            ask.status, ask.answer = "expired", None
            self.meta_put("gate:ask_closed:" + ask.id, {"dlv_id": source.id, "reason": reason})
            self.ctx.store.asks.put(ask, self.ctx.entry(ask.trace_id, "E2", "ask",
                f"请示 #{ask.code} 随之关闭",
                refs={"ask_id": ask.id, "dlv_id": source.id},
                detail=self.ask_detail(ask, phase="closed", close_reason=reason)))
            self.retire_ask_notice(ask)

    def retire_ask_notice(self, ask):
        notice = self.meta_get("gate:ask_notice:" + ask.id)
        notice_id = notice["snd_id"] if notice else "snd_notice_" + ask.id
        notification = self.ctx.store.sends.get(notice_id)
        if notification and notification.status == "deferred":
            notification.status = "blocked"
            self.save_send(notification, "E2", "请示已经结束，不再发送待汇总的提醒")

    async def close_delivery_asks(self, dlv_id, reason):
        source = self.ctx.store.deliveries.get(dlv_id)
        if not source or source.status not in ("failed", "cancelled"):
            return
        for candidate in self.ctx.store.asks.list(status="open", limit=None):
            origin = self.ask_source(candidate)
            if not origin or origin.id != dlv_id:
                continue
            async with self.ask_locks.setdefault(candidate.id, asyncio.Lock()):
                ask = self.ctx.store.asks.require(candidate.id)
                if ask.status != "open":
                    continue
                self.mark_delivery_closed(ask, source, reason)
                await self.finish_ask(ask, expired=True)

    async def answer(self, ask_id, choice, note, via):
        return await self.answer_id(self.resolve_ask_id(ask_id), choice, note, via)

    async def answer_id(self, ask_id, choice, note, via):
        if via not in ("chat", "console"):
            raise AgentError("invalid_request", "请示答复来源无效")
        async with self.ask_locks.setdefault(ask_id, asyncio.Lock()):
            ask = self.ctx.store.asks.require(ask_id)
            if ask.status == "open" and self.close_stale_reply_ask(ask):
                await self.ctx.runtime.settle_batch(ask.trace_id)
            if self.meta_get("gate:ask_closed:" + ask.id):
                raise AgentError("forbidden", f"请示 #{ask.code} 已随这次处理关闭，不能再同意或执行")
            if ask.status != "open":
                if not self.ask_done(ask.id):
                    return await self.finish_ask(ask, expired=ask.status == "expired")
                return ask
            if self.ctx.config.current.gate.ask_expire_enabled and self.ctx.now() >= ask.expires_at:
                return await self.finish_ask(ask, expired=True)
            if choice not in ask.options:
                raise AgentError("invalid_request", "答复不在可选项中")
            ask.answer = Answer(choice=choice, note=note, via=via)
            return await self.finish_ask(ask)

    async def expire(self, ask_id):
        async with self.ask_locks.setdefault(ask_id, asyncio.Lock()):
            ask = self.ctx.store.asks.require(ask_id)
            if ask.status != "open":
                if not self.ask_done(ask.id):
                    return await self.finish_ask(ask, expired=ask.status == "expired")
                return ask
            if not self.ctx.config.current.gate.ask_expire_enabled or self.ctx.now() < ask.expires_at:
                return ask
            return await self.finish_ask(ask, expired=True)

    async def finish_ask(self, ask, expired=False):
        ctx = self.ctx
        source = self.ask_source(ask)
        closed = self.meta_get("gate:ask_closed:" + ask.id)
        if not closed and ask.status == "open" and source and source.status in ("failed", "cancelled"):
            self.mark_delivery_closed(ask, source, "发起这条请示的处理已结束，未完成的操作不再继续")
            closed = self.meta_get("gate:ask_closed:" + ask.id)
        if closed:
            expired, ask.answer = True, None
        ask.status = "expired" if expired else "answered"
        if expired and ask.default_option and not closed:
            ask.answer = Answer(choice=ask.default_option, via="console")
        approved = bool(not expired and ask.answer and ask.answer.choice in ("同意", "allow", "approve"))
        with ctx.store.transaction():
            if not closed:
                ctx.store.asks.put(ask, ctx.entry(ask.trace_id, "E2", "ask",
                    "请示已过期" if expired else "请示已答复", refs={"ask_id": ask.id},
                    detail=self.ask_detail(ask, phase="expired" if expired else "answered")))
            self.retire_ask_notice(ask)
        result = None
        if isinstance(ask.blocks, SendBlock):
            request = ctx.store.sends.require(ask.blocks.snd_id)
            secret_block = (self.external_secret_review(request, approved=True)
                            if approved and request.status in ("waiting_ask", "approved") else None)
            notice = None
            if request.status == "waiting_ask" or secret_block:
                request.verdict = secret_block or GateVerdict(decision="allow" if approved else "block",
                    reason="本人同意这次发送" if approved else "未获本人同意，不发送",
                    decided_by="owner" if not expired else "rules")
                request.verdict.ask_id = ask.id
                request.status = "approved" if request.verdict.decision == "allow" else "blocked"
                with ctx.store.transaction():
                    self.save_send(request, "E2", request.verdict.reason,
                                   outcome="ok" if request.status == "approved" else "blocked")
                    if secret_block:
                        notice = self.blocked_send_notice(request)
                        if notice:
                            ctx.store.sends.put(notice)
            if notice:
                await self.submit(notice)
            result = await self.dispatch(request) if request.status == "approved" else request
            if request.status == "blocked":
                reason = request.verdict.reason if request.verdict else "未获本人同意，不发送"
                self.save_send(request, "E4", "已记录发送结果：" + reason, outcome="blocked")
        elif isinstance(ask.blocks, CapBlock):
            call = ctx.store.cap_calls.require(ask.blocks.cap_id)
            capability = next((c for c in ctx.capability.list() if c.id == call.capability_id), None)
            self.record_capability_answer(call, approved, ask)
            if approved and call.status == "waiting_ask" and capability:
                self.capability_dry_run(call, capability)
            result = await ctx.capability.resume(ask.blocks.cap_id, approved)
        for hook in ctx.ask_hooks:
            await hook(ask)
        # 失败派送的请示不再给同一会话补 note；运行接口已有失败回告，避免递归。
        if ask.from_node != "core" and not closed:
            note = Delivery(id="dlv_note_" + ask.id, trace_id=ask.trace_id,
                node_id=ask.from_node, events=[], expect="note",
                origin_dlv_id=source.id if source else None,
                person=source.person if source else None, reply_place=source.reply_place if source else None, facts={
                    "ask_id": ask.id, "code": ask.code, "status": ask.status,
                    "answer": ask.answer.model_dump() if ask.answer else None,
                    "result": result.model_dump(mode="json") if result else None})
            with ctx.store.transaction():
                # 固定编号的回告一旦落盘就复用；后续查询可能已改变被卡对象的状态。
                note = ctx.store.deliveries.get(note.id) or note
                if isinstance(result, CapCall) and result.status == "ok" and ctx.config.current.gate.enforce_label_levels:
                    labels = result.labels or [Label(info_class="unclassified")]
                    ctx.store.append_delivery_labels(note.id, labels)
                    node = ctx.store.nodes.require(note.node_id)
                    node.seen_labels = list({(label.info_class, label.node_id): label
                        for label in [*node.seen_labels, *labels]}.values())
                    ctx.store.nodes.put(node)
                if not ctx.store.deliveries.get(note.id):
                    ctx.store.deliveries.put(note)
                    if not source:
                        ctx.log(ask.trace_id, "E2", "ask", "回告来源缺失",
                            refs={"ask_id": ask.id, "dlv_id": note.id},
                            detail=self.ask_detail(ask, phase="expired" if expired else "answered",
                                error=Error(code="not_found", message="未找到原派送，回告未指定答复对象和场所")))
            await ctx.runtime.deliver(note)
        self.meta_put("gate:ask_done:" + ask.id, True)
        await ctx.runtime.settle_batch(ask.trace_id)
        return ask

    async def on_expire(self, event):
        return await self.expire(event.payload["ask_id"])

    async def retry_notices(self):
        ctx = self.ctx
        self.reconcile_digest()
        for ask in ctx.store.asks.list(status="open", limit=None):
            if self.close_stale_reply_ask(ask):
                await ctx.runtime.settle_batch(ask.trace_id)
                continue
            if ctx.config.current.gate.ask_expire_enabled and ctx.now() >= ask.expires_at:
                continue
            name = "gate:ask_notice:" + ask.id
            notice = self.meta_get(name)
            if not notice or notice.get("pending") or not ctx.store.sends.get(notice["snd_id"]):
                await self.send_ask_notice(ask.id)
                continue
            if (ctx.now() - datetime.fromisoformat(notice["last_attempt"])).total_seconds() < 300:
                continue
            request = ctx.store.sends.require(notice.get("delivery_snd_id", notice["snd_id"]))
            if request.status != "failed":
                continue
            notice["last_attempt"] = ctx.now().isoformat()
            # 未知发送结果由 outbound 查询，不能盲目重发。
            detail = self.ask_detail(ask, phase="notice")
            with ctx.store.transaction():
                self.meta_put(name, notice)
                self._downgrade_night_ask_notice(ask, request, detail)
            result = await self.flush_digest(ask.trace_id) if ask.urgency == "nightly" else await self.dispatch(request)
            if result:
                detail["notice_status"] = result.status
                detail["error"] = result.last_error.model_dump(mode="json") if result.last_error else None
                ctx.log(ask.trace_id, "E2", "ask", "请示通知重试", detail=detail,
                    refs={"ask_id": ask.id, "snd_id": result.id},
                    outcome="failed" if result.status in ("failed", "unknown") else "ok")

    async def resume_requests(self):
        requests = self.ctx.store.sends.list(status_in=("received", "waiting_ask"), limit=None)
        for request in requests:
            if request.status == "received" or not self.blocking_ask("snd_id", request.id):
                await self.submit(request)

    async def resume_decisions(self):
        for ask in self.ctx.store.asks.list(status_in=("answered", "expired"), limit=None):
            if self.ask_done(ask.id):
                continue
            async with self.ask_locks.setdefault(ask.id, asyncio.Lock()):
                if not self.ask_done(ask.id):
                    await self.finish_ask(ask, expired=ask.status == "expired")

    async def start(self):
        self.retry_task = asyncio.create_task(self.retry_loop())

    async def retry_loop(self):
        while not self.ctx.stopping.is_set():
            try:
                await self.resume_requests()
                await self.resume_decisions()
                await self.retry_notices()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ctx.log("system", "E2", "ask", "请示通知重试尚未完成，稍后再试",
                             outcome="failed", detail={"type": type(exc).__name__})
            try:
                await asyncio.wait_for(self.ctx.stopping.wait(), timeout=30)
            except TimeoutError:
                pass

    async def stop(self):
        if self.retry_task:
            self.retry_task.cancel()
            try:
                await self.retry_task
            except asyncio.CancelledError:
                pass
            self.retry_task = None
        # 先收在飞发送（它们完成时可能再派生语音播报），再收语音任务。
        for group in (self.send_tasks, self.voice_tasks):
            pending = [task for task in group if not task.done()]
            if pending:
                _, late = await asyncio.wait(pending, timeout=5)
                for task in late:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
