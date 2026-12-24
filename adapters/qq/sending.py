"""持久化每段的提交和回执。创建请求结果不明时，禁止重新提交。"""
import asyncio
from hashlib import sha256
from weakref import WeakValueDictionary

import httpx

from hypo_agent.schema import AdapterCapabilities, AgentError, SendStatus, now
from hypo_agent.shared.partial_send import PartialSend
from .plan import build_plan, matches_message
from .source import SourceError, path_id


PENDING = {"queued", "submitting"}
TERMINAL = {"accepted", "failed", "cancelled", "needs_review"}
REJECTED = {400, 401, 403, 404, 422}


class ConfirmedNotSent(AgentError):
    """首段在创建任务前就被拒绝。"""


class PartialSendError(AgentError):
    def __init__(self, parts, index):
        kind = parts[index]["payload"]["kind"]
        files = {"image", "file", "video", "voice"}
        file_index = sum(p["payload"]["kind"] in files for p in parts[:index]) if kind in files else None
        self.details = PartialSend(accepted_parts=index, failed_kind=kind, file_index=file_index,
                                   confirmed_not_sent=parts[index]["state"] == "cancelled"
                                   or parts[index].get("http_status") in REJECTED
                                   or parts[index]["state"] == "offline")
        super().__init__("duplicate", f"QQ 前 {index} 段已受理，第 {index+1} 段 {parts[index]['state']}，请勿重复发送")


class QQSender:
    def __init__(self, binding, client, state, files_root):
        self.binding = binding
        self.client = client
        self.state = state
        self.files_root = files_root
        self.channel = binding.channel_id
        self.locks = WeakValueDictionary()

    def capabilities(self):
        files = self.binding.allow_send_files
        return AdapterCapabilities(read_only=False, can_send=True, can_send_file=files,
                                   can_send_voice=files, can_send_sticker=files,
                                   adapter_kind="qq", supports_refetch=True, supports_contact_requests=False)

    def _load(self, snd_id):
        plan = self.state.load_plan(self.channel, snd_id)
        if plan and plan["account"] != self.binding.account:
            raise AgentError("forbidden", "QQ 发送记录属于其他账号")
        return plan

    def _save(self, plan):
        self.state.save_plan(self.channel, plan["snd_id"], plan)

    def _new(self, body, digest):
        parts = []
        for i, payload in enumerate(build_plan(self.binding, body, self.files_root)):
            key = f"{self.channel}:{body.snd_id}:{i}"
            parts.append(dict(key=key, payload={"targetId": body.place_id, **payload},
                              state="ready", task_id=None, message_id=None, sent_at=None, recalled_at=None))
        return dict(account=self.binding.account, snd_id=body.snd_id, digest=digest, parts=parts)

    def _observe(self, part, task):
        payload = part["payload"]
        tid = task["id"]
        path_id(tid)
        if (part["task_id"] not in (None, tid) or task["state"] not in PENDING | TERMINAL
                or task.get("accountId", self.binding.account) != self.binding.account
                or task.get("targetId", payload["targetId"]) != payload["targetId"]
                or task.get("kind", payload["kind"]) != payload["kind"]):
            raise ValueError("QQ 任务与发送计划不匹配")
        part["task_id"] = tid
        if task["state"] == "accepted":
            mid = (task.get("adapterReceipt") or {}).get("upstreamMessageId")
            if mid is not None and not matches_message(payload["targetId"], mid):
                raise ValueError("QQ 消息回执与发送会话不匹配")
            part.update(message_id=mid, sent_at=now().isoformat())
        failure = task.get("failure")
        if isinstance(failure, dict) and isinstance(failure.get("code"), str):
            part["failure_code"] = failure["code"]
        part["state"] = task["state"]

    async def _request(self, plan, part, *, create):
        if create:
            # 若进程恰好在外发后退出，下次只能报告待核实，不能把它当成未发送。
            part["state"] = "needs_review"
            self._save(plan)
        try:
            if create:
                response = await self.client.create(part["payload"], part["key"])
                if response.status_code in REJECTED | {409}:
                    try:
                        error = response.json()
                    except ValueError:
                        error = {}  # 非 JSON 的明确 HTTP 拒绝仍按状态码处理。
                    code = error.get("code") if isinstance(error, dict) else None
                    part.update(state="failed", http_status=response.status_code,
                                failure_code=code if isinstance(code, str) else None)
                    if response.status_code == 409 and code == "bot_offline":
                        part["state"] = "offline"
                else:
                    response.raise_for_status()
                    self._observe(part, response.json())
            else:
                response = await self.client.task(part["task_id"])
                response.raise_for_status()
                self._observe(part, response.json())
        except (httpx.HTTPError, TimeoutError, SourceError, ValueError, TypeError, KeyError, AttributeError) as exc:
            part.update(state="needs_review", reason=type(exc).__name__)
        self._save(plan)

    async def run(self, snd_id, body=None):
        async with self.locks.setdefault(snd_id, asyncio.Lock()):
            plan = self._load(snd_id)
            if body is not None:
                digest = sha256(body.model_dump_json().encode()).hexdigest()
                if plan and plan["digest"] != digest:
                    raise AgentError("duplicate", "同一 QQ 发送编号的内容不一致")
                if not plan:
                    plan = self._new(body, digest)
                    self._save(plan)
            if not plan:
                return SendStatus(state="not_seen")
            # 仅首段明确离线时允许原请求重试。查询本身不触发重发。
            if plan["parts"][0]["state"] == "offline":
                if body is None:
                    return SendStatus(state="not_seen")
                plan = self._new(body, digest)
            deadline = asyncio.get_running_loop().time() + (15 if body else 7)
            for i, part in enumerate(plan["parts"]):
                if part["state"] == "ready":
                    payload = part["payload"]
                    if (not self.binding.send_allow_all and payload["targetId"] not in self.binding.send_allowlist
                            or payload["kind"] not in ("text", "link") and not self.binding.allow_send_files):
                        raise AgentError("forbidden", "当前 QQ 发送范围不再允许此分段")
                    await self._request(plan, part, create=True)
                while part["state"] in PENDING:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise AgentError("unavailable", "QQ 任务仍在处理，请按原 snd_id 续查", True)
                    await self._request(plan, part, create=False)
                    if part["state"] in PENDING:
                        await asyncio.sleep(.25)
                if part["state"] == "needs_review":
                    raise AgentError("unavailable", f"needs_review: 第 {i+1} 段结果不明，已停止后续发送，请人工核对")
                if part["state"] != "accepted":
                    if i:
                        raise PartialSendError(plan["parts"], i)
                    if part["state"] == "offline":
                        raise ConfirmedNotSent("unavailable", "QQ 小号离线，未发送，可稍后重试", True)
                    status = part.get("http_status")
                    if body is not None and status in REJECTED:
                        code = {401: "unauthorized", 403: "forbidden"}.get(status, "invalid_request")
                        message = ("QQ 不支持此发送能力" if part.get("failure_code") == "unsupported_capability"
                                   else f"QQ 拒绝创建任务（HTTP {status}）")
                        raise ConfirmedNotSent(code, message)
                    conflict = status == 409 and part.get("failure_code") == "idempotency_conflict"
                    code = "duplicate" if body is None or conflict else "invalid_request"
                    raise AgentError(code, f"QQ 已接受 {i} 段，第 {i+1} 段 {part['state']}，已停止发送")
            last = plan["parts"][-1]
            return SendStatus(state="sent", channel_message_id=last["message_id"] or last["task_id"])

    async def recall(self, snd_id):
        async with self.locks.setdefault(snd_id, asyncio.Lock()):
            plan = self._load(snd_id)
            if not plan:
                raise AgentError("not_found", "找不到 QQ 发送记录")
            # 即使只撤回了一部分，后续查询也不能再提交剩余分段。
            for part in plan["parts"]:
                if part["state"] in ("ready", "offline"):
                    part["state"] = "cancelled"
            self._save(plan)
            results = []
            for i, part in enumerate(plan["parts"]):
                mid = part["message_id"]
                if part["recalled_at"]:
                    result = "recalled"
                elif part["state"] != "accepted":
                    result = part["state"]
                elif not mid:
                    result = "no_message_id"
                elif not matches_message(part["payload"]["targetId"], mid):
                    result = "needs_review"
                else:
                    try:
                        response = await self.client.recall(mid)
                        response.raise_for_status()
                        if response.json()["ok"] is not True:
                            raise ValueError("未确认撤回")
                    except httpx.HTTPStatusError as exc:
                        result = f"http_{exc.response.status_code}"
                    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError):
                        result = "needs_review"
                    else:
                        result = "recalled"
                        part["recalled_at"] = now().isoformat()
                        self._save(plan)
                results.append(dict(part=i, message_id=mid, ref_idx=None, sent_at=part["sent_at"],
                                    mentions_applied=bool(part["payload"].get("mentions")),
                                    recalled_at=part["recalled_at"], result=result))
            return {"snd_id": snd_id, "parts": results}
